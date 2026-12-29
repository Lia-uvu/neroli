"""Tag/entity co-occurrence graph construction, expansion, and cache for runtime_inject."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
import math
from pathlib import Path
import sqlite3
import threading

import config
import policy

__all__ = [
    "CooccurrenceCache",
    "CooccurrenceIndex",
    "build_cooccurrence_index",
    "expand_cooccurrence_terms",
    "load_cooccurrence_index",
]


@dataclass(frozen=True)
class CooccurrenceIndex:
    alias_to_canonical: Mapping[str, str]
    neighbors: Mapping[str, tuple[tuple[str, float], ...]]


def build_cooccurrence_index(
    card_term_rows: Sequence[tuple[str, str]],
    alias_rows: Sequence[tuple[str, str]] = (),
    *,
    n_cards: int,
    stop_terms: Collection[str] = (),
    min_count: int = 2,
    generic_frac: float = 0.15,
    max_neighbors_per_term: int = 8,
) -> CooccurrenceIndex:
    """Build a normalized tag/entity co-occurrence adjacency index from rows."""
    stop_norm = {
        t.strip().lower() for t in stop_terms if isinstance(t, str) and t.strip()
    }
    alias_map: dict[str, str] = {}
    for raw_alias, raw_canon in alias_rows:
        alias = (raw_alias or "").strip().lower()
        canon = (raw_canon or "").strip().lower()
        if not alias or not canon or alias in stop_norm or canon in stop_norm:
            continue
        alias_map[alias] = canon
        alias_map[canon] = canon

    by_card: dict[str, set[str]] = defaultdict(set)
    for raw_cid, raw_term in card_term_rows:
        cid = (raw_cid or "").strip()
        term = (raw_term or "").strip().lower()
        if not cid or not term or term in stop_norm:
            continue
        term = alias_map.get(term, term)
        if term in stop_norm:
            continue
        by_card[cid].add(term)

    df: dict[str, int] = defaultdict(int)
    for terms in by_card.values():
        for term in terms:
            df[term] += 1

    df_cap = max(20, int(generic_frac * n_cards)) if n_cards > 0 else 0
    cooc: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for terms in by_card.values():
        valid = [t for t in terms if df_cap <= 0 or df[t] <= df_cap]
        if len(valid) < 2:
            continue
        for i in range(len(valid)):
            a = valid[i]
            row_a = cooc[a]
            for j in range(i + 1, len(valid)):
                b = valid[j]
                row_a[b] += 1
                cooc[b][a] += 1

    min_c = max(1, min_count)
    neighbors: dict[str, tuple[tuple[str, float], ...]] = {}
    for term, nbr_counts in cooc.items():
        df_a = df[term]
        if df_a <= 0:
            continue
        scored: list[tuple[float, int, str]] = []
        for nb, cnt in nbr_counts.items():
            if cnt < min_c:
                continue
            df_b = df[nb]
            if df_b <= 0 or (df_cap > 0 and df_b > df_cap):
                continue
            score = (cnt / math.sqrt(df_a * df_b)) * math.log1p(cnt)
            scored.append((score, cnt, nb))
        if not scored:
            continue
        scored.sort(key=lambda item: (-round(item[0], 9), -item[1], item[2]))
        neighbors[term] = tuple(
            (nb, round(score, 6)) for score, _, nb in scored[:max_neighbors_per_term]
        )

    return CooccurrenceIndex(alias_to_canonical=alias_map, neighbors=neighbors)


def expand_cooccurrence_terms(
    index: CooccurrenceIndex,
    tokens: Sequence[str],
    *,
    raw_text: str = "",
    max_terms: int = 3,
) -> list[tuple[str, float]]:
    """Expand shallow tokens into top co-occurring terms using alias + neighbor graph."""
    if max_terms <= 0 or (not index.neighbors and not index.alias_to_canonical):
        return []

    lowered_raw = (raw_text or "").strip().lower()
    norm_tokens = [t.strip().lower() for t in tokens if isinstance(t, str) and t.strip()]

    lookup_keys: list[str] = []
    seen_keys: set[str] = set()
    for t in norm_tokens:
        if len(t) >= 2 and t not in seen_keys:
            lookup_keys.append(t)
            seen_keys.add(t)
    for i in range(len(norm_tokens) - 1):
        bigram = norm_tokens[i] + norm_tokens[i + 1]
        if len(bigram) >= 2 and bigram not in seen_keys:
            lookup_keys.append(bigram)
            seen_keys.add(bigram)

    seeds: list[str] = []
    seed_set: set[str] = set()
    alias_bonus: set[str] = set()
    for key in lookup_keys:
        in_alias = key in index.alias_to_canonical
        canonical = index.alias_to_canonical.get(key, key)
        if canonical in index.neighbors or in_alias:
            if canonical not in seed_set:
                seeds.append(canonical)
                seed_set.add(canonical)
            if in_alias and canonical != key and canonical not in lowered_raw:
                alias_bonus.add(canonical)

    if not seeds:
        return []

    scores: dict[str, float] = {}
    for seed in seeds:
        for nb, weight in index.neighbors.get(seed, ()):
            if nb in seed_set or (lowered_raw and nb in lowered_raw):
                continue
            scores[nb] = scores.get(nb, 0.0) + weight

    if alias_bonus:
        bonus_score = max(scores.values(), default=1.0) + 1.0
        for term in alias_bonus:
            scores[term] = max(scores.get(term, 0.0), bonus_score)

    if not scores:
        return []

    ranked = sorted(scores.items(), key=lambda item: (-round(item[1], 9), item[0]))
    return [(term, round(score, 6)) for term, score in ranked[:max_terms]]


def load_cooccurrence_index(
    conn: sqlite3.Connection,
    view: policy.View,
    *,
    min_count: int = 2,
    generic_frac: float = 0.15,
) -> CooccurrenceIndex:
    """Load a visibility-isolated tag/entity co-occurrence index from SQLite."""
    vis_sql, vis_params = policy.where(view, policy.Field.CARD_ROW, "c")
    count_row = conn.execute(
        f"SELECT COUNT(*) FROM cards c WHERE {vis_sql}",
        vis_params,
    ).fetchone()
    n_cards = int(count_row[0]) if count_row is not None else 0
    if n_cards <= 0:
        return CooccurrenceIndex(alias_to_canonical={}, neighbors={})

    card_term_rows = conn.execute(
        f"""
        SELECT ct.card_id, COALESCE(e.canonical_name, ct.tag) AS term
        FROM card_tags ct
        JOIN cards c ON c.card_id = ct.card_id
        LEFT JOIN tag_entity_map m ON m.tag = ct.tag
        LEFT JOIN entities e ON e.entity_id = m.entity_id
        WHERE {vis_sql}
        """,
        vis_params,
    ).fetchall()
    alias_rows = conn.execute(
        """
        SELECT m.tag, e.canonical_name
        FROM tag_entity_map m
        JOIN entities e ON e.entity_id = m.entity_id
        """
    ).fetchall()
    return build_cooccurrence_index(
        [(str(r[0]), str(r[1])) for r in card_term_rows if r[0] is not None and r[1] is not None],
        [(str(r[0]), str(r[1])) for r in alias_rows if r[0] is not None and r[1] is not None],
        n_cards=n_cards,
        stop_terms=config.stop_tags(),
        min_count=min_count,
        generic_frac=generic_frac,
    )


class CooccurrenceCache:
    """Thread-safe DB-stat-keyed cache of visibility-isolated ``CooccurrenceIndex`` objects."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[tuple[int, int, int, int, int, float], CooccurrenceIndex]] = {}

    @staticmethod
    def _viewer_key(view: policy.View) -> str:
        return "*" if view.all_rooms else ",".join(sorted(view.rooms))

    @staticmethod
    def _db_sig(
        db_path: Path,
        *,
        min_count: int,
        generic_frac: float,
    ) -> tuple[int, int, int, int, int, float]:
        try:
            st = db_path.stat()
            db_mtime, db_size = st.st_mtime_ns, st.st_size
        except OSError:
            db_mtime, db_size = -1, -1
        wal_path = db_path.with_name(db_path.name + "-wal")
        try:
            wst = wal_path.stat()
            if wst.st_size > 0:
                wal_mtime, wal_size = wst.st_mtime_ns, wst.st_size
            else:
                wal_mtime, wal_size = -1, 0
        except OSError:
            wal_mtime, wal_size = -1, 0
        return (db_mtime, db_size, wal_mtime, wal_size, min_count, generic_frac)

    def get(
        self,
        conn: sqlite3.Connection,
        db_path: Path,
        view: policy.View,
        *,
        min_count: int = 2,
        generic_frac: float = 0.15,
    ) -> CooccurrenceIndex:
        resolved = db_path.resolve()
        key = (str(resolved), self._viewer_key(view))
        sig = self._db_sig(resolved, min_count=min_count, generic_frac=generic_frac)
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] == sig:
                return cached[1]
        index = load_cooccurrence_index(
            conn,
            view,
            min_count=min_count,
            generic_frac=generic_frac,
        )
        with self._lock:
            self._entries[key] = (sig, index)
        return index

    def warm_up(
        self,
        db_path: Path,
        views: Sequence[policy.View],
        *,
        opener: Callable[[Path], sqlite3.Connection],
        min_count: int = 2,
        generic_frac: float = 0.15,
    ) -> None:
        if not views:
            return
        try:
            conn = opener(db_path)
        except (FileNotFoundError, sqlite3.Error, OSError):
            return
        try:
            for view in views:
                try:
                    self.get(
                        conn,
                        db_path,
                        view,
                        min_count=min_count,
                        generic_frac=generic_frac,
                    )
                except (sqlite3.Error, OSError):
                    continue
        finally:
            conn.close()


