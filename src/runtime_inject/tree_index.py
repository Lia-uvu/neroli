"""In-memory, view-isolated leaf-cluster inverted index for runtime_inject.

Replaces single-card tag co-occurrence expansion with direct leaf-cluster
matching using BM25-saturated TF, ``idf ** 1.5``, multi-term resonance, and
distribution-driven sibling-cluster expansion strictly within ``level >= 2``.
"""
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
    "LeafClusterCache",
    "LeafClusterIndex",
    "LeafClusterInfo",
    "build_leaf_cluster_index",
    "load_leaf_cluster_index",
    "score_leaf_clusters",
]


@dataclass(frozen=True)
class LeafClusterInfo:
    cluster_id: str
    parent_cluster_id: str | None
    level: int
    parent_level: int
    l2_ancestor_id: str | None
    card_count: int
    total_tag_hits: int


@dataclass(frozen=True)
class LeafClusterIndex:
    alias_to_canonical: Mapping[str, str]
    leaves: Mapping[str, LeafClusterInfo]
    postings: Mapping[str, tuple[tuple[str, int, float], ...]]
    idf: Mapping[str, float]
    parent_children: Mapping[str, tuple[str, ...]]
    avg_dl: float


def _resolve_l2_ancestor(
    cluster_id: str,
    meta: Mapping[str, tuple[str | None, int]],
) -> str | None:
    """Walk parent pointers upward stopping at ``level == 2`` (never returning ``level <= 1``)."""
    info = meta.get(cluster_id)
    if info is None:
        return None
    cur_parent, cur_level = info
    if cur_level <= 2:
        return None
    visited: set[str] = {cluster_id}
    anc = cur_parent
    while anc and anc not in visited:
        visited.add(anc)
        anc_info = meta.get(anc)
        if anc_info is None:
            return None
        next_parent, anc_level = anc_info
        if anc_level == 2:
            return anc
        if anc_level < 2:
            return None
        anc = next_parent
    return None


def build_leaf_cluster_index(
    cluster_card_rows: Sequence[tuple[str, str]],
    cluster_card_term_rows: Sequence[tuple[str, str, str]],
    cluster_meta_rows: Sequence[tuple[str, str | None, int]],
    alias_rows: Sequence[tuple[str, str]] = (),
    *,
    stop_terms: Collection[str] = (),
    min_term_count: int = 2,
    min_term_ratio: float = 0.25,
    generic_frac: float = 0.25,
    bm25_k1: float = 1.2,
    bm25_b: float = 0.75,
) -> LeafClusterIndex:
    """Build a normalized leaf-cluster inverted index from visible rows."""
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

    meta: dict[str, tuple[str | None, int]] = {}
    for raw_cid, raw_parent, raw_level in cluster_meta_rows:
        cid = (raw_cid or "").strip()
        if not cid:
            continue
        parent = (raw_parent or "").strip() or None
        meta[cid] = (parent, int(raw_level or 0))

    cards_by_leaf: dict[str, set[str]] = defaultdict(set)
    for raw_cl, raw_card in cluster_card_rows:
        cl = (raw_cl or "").strip()
        card = (raw_card or "").strip()
        if cl and card:
            cards_by_leaf[cl].add(card)

    if not cards_by_leaf:
        return LeafClusterIndex(
            alias_to_canonical=alias_map,
            leaves={},
            postings={},
            idf={},
            parent_children={},
            avg_dl=0.0,
        )

    # Deduplicate (cluster_id, card_id, canonical_term) so cnt <= card_count.
    seen_card_terms: set[tuple[str, str, str]] = set()
    term_counts_by_leaf: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for raw_cl, raw_card, raw_term in cluster_card_term_rows:
        cl = (raw_cl or "").strip()
        card = (raw_card or "").strip()
        term = (raw_term or "").strip().lower()
        if not cl or not card or not term or cl not in cards_by_leaf:
            continue
        if term in stop_norm:
            continue
        term = alias_map.get(term, term)
        if term in stop_norm:
            continue
        triple = (cl, card, term)
        if triple in seen_card_terms:
            continue
        seen_card_terms.add(triple)
        term_counts_by_leaf[cl][term] += 1

    # Apply per-leaf feature-term gate: cnt >= min_term_count OR cnt/card_count >= min_term_ratio.
    kept_by_leaf: dict[str, dict[str, int]] = {}
    df: dict[str, int] = defaultdict(int)
    for cl, cards in cards_by_leaf.items():
        card_count = len(cards)
        raw_terms = term_counts_by_leaf.get(cl)
        if not raw_terms or card_count <= 0:
            continue
        kept: dict[str, int] = {}
        for term, cnt in raw_terms.items():
            ratio = cnt / card_count
            if cnt >= min_term_count or ratio >= min_term_ratio:
                kept[term] = cnt
                df[term] += 1
        if kept:
            kept_by_leaf[cl] = kept

    n_leaves = len(kept_by_leaf)
    df_cap = max(20, int(generic_frac * n_leaves)) if (generic_frac > 0 and n_leaves > 0) else 0

    idf_map: dict[str, float] = {}
    for term, term_df in df.items():
        if term_df <= 0 or (df_cap > 0 and term_df > df_cap):
            continue
        idf_map[term] = round(math.log((n_leaves - term_df + 0.5) / (term_df + 0.5) + 1.0), 6)

    dl_by_leaf: dict[str, int] = {}
    filtered_by_leaf: dict[str, dict[str, int]] = {}
    for cl, kept in kept_by_leaf.items():
        filtered = {t: c for t, c in kept.items() if t in idf_map}
        if not filtered:
            continue
        filtered_by_leaf[cl] = filtered
        dl_by_leaf[cl] = sum(filtered.values())

    avg_dl = (sum(dl_by_leaf.values()) / len(dl_by_leaf)) if dl_by_leaf else 1.0
    if avg_dl <= 0:
        avg_dl = 1.0

    # Build leaf metadata and eligible (level >= 2) parent_children map.
    leaves: dict[str, LeafClusterInfo] = {}
    parent_buckets: dict[str, list[str]] = defaultdict(list)
    for cl in sorted(cards_by_leaf):
        parent_id, lvl = meta.get(cl, (None, 0))
        parent_level = meta[parent_id][1] if (parent_id and parent_id in meta) else 0
        l2_anc = _resolve_l2_ancestor(cl, meta)
        leaves[cl] = LeafClusterInfo(
            cluster_id=cl,
            parent_cluster_id=parent_id,
            level=lvl,
            parent_level=parent_level,
            l2_ancestor_id=l2_anc,
            card_count=len(cards_by_leaf[cl]),
            total_tag_hits=dl_by_leaf.get(cl, 0),
        )
        if parent_id and parent_level >= 2:
            parent_buckets[parent_id].append(cl)
        if l2_anc and l2_anc != parent_id:
            parent_buckets[l2_anc].append(cl)

    parent_children: dict[str, tuple[str, ...]] = {
        anc: tuple(sorted(set(children))) for anc, children in parent_buckets.items()
    }

    postings_lists: dict[str, list[tuple[str, int, float]]] = defaultdict(list)
    for cl, filtered in filtered_by_leaf.items():
        dl = dl_by_leaf[cl]
        denom_base = bm25_k1 * (1.0 - bm25_b + bm25_b * dl / avg_dl)
        for term, cnt in filtered.items():
            tf_bm25 = (cnt * (bm25_k1 + 1.0)) / (cnt + denom_base)
            postings_lists[term].append((cl, cnt, round(tf_bm25, 6)))

    postings: dict[str, tuple[tuple[str, int, float], ...]] = {
        term: tuple(sorted(entries, key=lambda item: (-item[2], -item[1], item[0])))
        for term, entries in postings_lists.items()
    }

    return LeafClusterIndex(
        alias_to_canonical=alias_map,
        leaves=leaves,
        postings=postings,
        idf=idf_map,
        parent_children=parent_children,
        avg_dl=round(avg_dl, 6),
    )


def score_leaf_clusters(
    index: LeafClusterIndex,
    weighted_token_lists: Sequence[tuple[Sequence[str], float]],
    *,
    muted_cluster_ids: Collection[str] = (),
    min_score: float = 1.5,
    top_clusters: int = 4,
    sibling_decay: float = 0.5,
    resonance_bonus: float = 0.35,
    max_siblings_per_branch: int = 2,
) -> list[tuple[str, float]]:
    """Score visible non-muted leaf clusters and expand siblings within ``level >= 2``."""
    if top_clusters <= 0 or not index.postings or not weighted_token_lists:
        return []

    term_weight: dict[str, float] = {}
    for tokens, msg_weight in weighted_token_lists:
        if msg_weight <= 0:
            continue
        norm_tokens = [t.strip().lower() for t in tokens if isinstance(t, str) and t.strip()]
        keys: list[str] = []
        seen_keys: set[str] = set()
        for t in norm_tokens:
            if len(t) >= 2 and t not in seen_keys:
                keys.append(t)
                seen_keys.add(t)
        for i in range(len(norm_tokens) - 1):
            bigram = norm_tokens[i] + norm_tokens[i + 1]
            if len(bigram) >= 2 and bigram not in seen_keys:
                keys.append(bigram)
                seen_keys.add(bigram)
        for key in keys:
            canonical = index.alias_to_canonical.get(key, key)
            if canonical in index.postings:
                if msg_weight > term_weight.get(canonical, 0.0):
                    term_weight[canonical] = msg_weight

    if not term_weight:
        return []

    muted_set = {cid for cid in muted_cluster_ids if cid}
    raw_scores: dict[str, float] = defaultdict(float)
    matched_terms: dict[str, set[str]] = defaultdict(set)
    term_hit_leaves: dict[str, set[str]] = defaultdict(set)

    for term, w_q in term_weight.items():
        idf_val = index.idf.get(term, 0.0)
        if idf_val <= 0:
            continue
        idf_factor = idf_val ** 1.5
        for cl_id, _cnt, tf_bm25 in index.postings[term]:
            if cl_id in muted_set:
                continue
            raw_scores[cl_id] += w_q * tf_bm25 * idf_factor
            matched_terms[cl_id].add(term)
            term_hit_leaves[term].add(cl_id)

    if not raw_scores:
        return []

    direct_scores: dict[str, float] = {
        cl_id: raw * (1.0 + resonance_bonus * (len(matched_terms[cl_id]) - 1))
        for cl_id, raw in raw_scores.items()
    }

    # Distribution-driven sibling-cluster expansion (strictly level >= 2 ancestors).
    sib_scores: dict[str, float] = {}
    if sibling_decay > 0 and max_siblings_per_branch > 0:
        for _term, hit_leaves in term_hit_leaves.items():
            if len(hit_leaves) < 2:
                continue
            distinct_l2 = {
                index.leaves[c].l2_ancestor_id
                for c in hit_leaves
                if c in index.leaves and index.leaves[c].l2_ancestor_id
            }
            if len(distinct_l2) > 3:
                continue
            anc_groups: dict[str, list[str]] = defaultdict(list)
            for cl_id in hit_leaves:
                leaf = index.leaves.get(cl_id)
                if leaf is None:
                    continue
                if leaf.parent_cluster_id and leaf.parent_level >= 2:
                    anc_groups[leaf.parent_cluster_id].append(cl_id)
                if leaf.l2_ancestor_id and leaf.l2_ancestor_id != leaf.parent_cluster_id:
                    anc_groups[leaf.l2_ancestor_id].append(cl_id)
            for anc in sorted(anc_groups):
                hits_in_anc = anc_groups[anc]
                if len(hits_in_anc) < 2:
                    continue
                best_sib = max(direct_scores[c] for c in hits_in_anc)
                cand_score = best_sib * sibling_decay
                unhit_sibs = [
                    sib
                    for sib in index.parent_children.get(anc, ())
                    if sib not in hit_leaves
                    and sib not in direct_scores
                    and sib not in muted_set
                    and sib in index.leaves
                ]
                unhit_sibs.sort(key=lambda s: (-index.leaves[s].card_count, s))
                for sib in unhit_sibs[:max_siblings_per_branch]:
                    if cand_score > sib_scores.get(sib, 0.0):
                        sib_scores[sib] = cand_score

    combined: dict[str, float] = dict(direct_scores)
    for sib, score in sib_scores.items():
        if score > combined.get(sib, 0.0):
            combined[sib] = score

    qualified = [
        (cl_id, round(score, 6))
        for cl_id, score in combined.items()
        if score >= min_score
    ]
    qualified.sort(key=lambda item: (-round(item[1], 9), item[0]))
    return qualified[:top_clusters]


def load_leaf_cluster_index(
    conn: sqlite3.Connection,
    view: policy.View,
    *,
    min_term_count: int = 2,
    min_term_ratio: float = 0.25,
    generic_frac: float = 0.25,
) -> LeafClusterIndex:
    """Load a visibility-isolated leaf-cluster inverted index from SQLite."""
    vis_sql, vis_params = policy.where(view, policy.Field.CARD_ROW, "c")
    cluster_card_rows = conn.execute(
        f"""
        SELECT cm.cluster_id, cm.card_id
        FROM cluster_members cm
        JOIN cards c ON c.card_id = cm.card_id
        WHERE cm.role = 'primary' AND {vis_sql}
        """,
        vis_params,
    ).fetchall()
    if not cluster_card_rows:
        return LeafClusterIndex(
            alias_to_canonical={},
            leaves={},
            postings={},
            idf={},
            parent_children={},
            avg_dl=0.0,
        )

    cluster_card_term_rows = conn.execute(
        f"""
        SELECT cm.cluster_id, ct.card_id, COALESCE(e.canonical_name, ct.tag) AS term
        FROM cluster_members cm
        JOIN cards c ON c.card_id = cm.card_id
        JOIN card_tags ct ON ct.card_id = cm.card_id
        LEFT JOIN tag_entity_map m ON m.tag = ct.tag
        LEFT JOIN entities e ON e.entity_id = m.entity_id
        WHERE cm.role = 'primary' AND {vis_sql}
        """,
        vis_params,
    ).fetchall()

    cluster_meta_rows = conn.execute(
        "SELECT cluster_id, parent_cluster_id, level FROM clusters"
    ).fetchall()

    alias_rows = conn.execute(
        """
        SELECT m.tag, e.canonical_name
        FROM tag_entity_map m
        JOIN entities e ON e.entity_id = m.entity_id
        """
    ).fetchall()

    return build_leaf_cluster_index(
        [(str(r[0]), str(r[1])) for r in cluster_card_rows if r[0] is not None and r[1] is not None],
        [
            (str(r[0]), str(r[1]), str(r[2]))
            for r in cluster_card_term_rows
            if r[0] is not None and r[1] is not None and r[2] is not None
        ],
        [
            (str(r[0]), str(r[1]) if r[1] is not None else None, int(r[2] or 0))
            for r in cluster_meta_rows
            if r[0] is not None
        ],
        [(str(r[0]), str(r[1])) for r in alias_rows if r[0] is not None and r[1] is not None],
        stop_terms=config.stop_tags(),
        min_term_count=min_term_count,
        min_term_ratio=min_term_ratio,
        generic_frac=generic_frac,
    )


class LeafClusterCache:
    """Thread-safe DB-stat-keyed cache of visibility-isolated ``LeafClusterIndex`` objects."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[
            tuple[str, str],
            tuple[tuple[int, int, int, int, int, float, float], LeafClusterIndex],
        ] = {}

    @staticmethod
    def _viewer_key(view: policy.View) -> str:
        return "*" if view.all_rooms else ",".join(sorted(view.rooms))

    @staticmethod
    def _db_sig(
        db_path: Path,
        *,
        min_term_count: int,
        min_term_ratio: float,
        generic_frac: float,
    ) -> tuple[int, int, int, int, int, float, float]:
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
        return (db_mtime, db_size, wal_mtime, wal_size, min_term_count, min_term_ratio, generic_frac)

    def get(
        self,
        conn: sqlite3.Connection,
        db_path: Path,
        view: policy.View,
        *,
        min_term_count: int = 2,
        min_term_ratio: float = 0.25,
        generic_frac: float = 0.25,
    ) -> LeafClusterIndex:
        resolved = db_path.resolve()
        key = (str(resolved), self._viewer_key(view))
        sig = self._db_sig(
            resolved,
            min_term_count=min_term_count,
            min_term_ratio=min_term_ratio,
            generic_frac=generic_frac,
        )
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] == sig:
                return cached[1]
        index = load_leaf_cluster_index(
            conn,
            view,
            min_term_count=min_term_count,
            min_term_ratio=min_term_ratio,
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
        min_term_count: int = 2,
        min_term_ratio: float = 0.25,
        generic_frac: float = 0.25,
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
                        min_term_count=min_term_count,
                        min_term_ratio=min_term_ratio,
                        generic_frac=generic_frac,
                    )
                except (sqlite3.Error, OSError):
                    continue
        finally:
            conn.close()
