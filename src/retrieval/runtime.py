"""Runtime pointer-injection orchestrator and CLI for Neroli.

Combines strictly read-only local keyword retrieval (FTS5 + tags), card-level
mute propagation, pure debounce/cooldown gating, and zero-retry hard-timeout
gate API scoring (Jev Yes/No log-odds or JSON list) to emit ultra-light
``<neroli_hint>`` card pointers for agent hooks.
"""
from __future__ import annotations

import argparse
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote

import config
from db import DB, _jieba_query_exprs
import policy

from .runtime_core import (
    ContextMessage,
    ConversationLedger,
    CooccurrenceIndex,
    RuntimeCandidate,
    RuntimeConfig,
    active_momentum_seeds,
    build_cooccurrence_index,
    build_gate_messages,
    compute_window_weights,
    evaluate_candidates,
    expand_cooccurrence_terms,
    extract_user_request_text,
    filter_muted_candidates,
    filter_recent_candidates,
    format_pointer_block,
    format_recent_context_block,
    format_room_context_block,
    fuse_window_candidates,
    merge_activated_candidates,
    merge_current_user_message,
    parse_gate_response,
    parse_runtime_config,
    prune_momentum_seeds,
    record_injected,
    record_rejected,
    select_by_log_odds,
    select_cache_window,
    should_skip_prompt,
    slice_recent_turns,
)
from .runtime_gate import call_gate_api, score_candidates_jev
from .search import search

__all__ = [
    "CooccurrenceCache",
    "RuntimeInjectResult",
    "call_gate_api",
    "default_muted_cards_path",
    "fetch_cluster_member_ids",
    "fetch_cluster_top_salience_cards",
    "fetch_recent_context_cards",
    "fetch_session_siblings",
    "load_cooccurrence_index",
    "load_ledger",
    "load_muted_card_ids",
    "load_structure_text",
    "main",
    "run_runtime_inject",
    "save_ledger",
    "save_muted_card_ids",
]

MAX_TRACKED_CONVERSATIONS = 50


@dataclass(frozen=True)
class RuntimeInjectResult:
    pointer_block: str
    selected_ids: list[str]
    reason: str
    candidate_count: int
    elapsed_ms: float
    llm_called: bool


def _open_readonly_db(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"database does not exist: {resolved}")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def default_muted_cards_path(rt_cfg: RuntimeConfig) -> Path:
    if rt_cfg.muted_cards_file:
        return Path(rt_cfg.muted_cards_file).expanduser()
    return config.MEMORY / "data" / "runtime_muted_cards.json"


def load_muted_card_ids(path: Path | None) -> set[str]:
    """Fail-open loader for card-level mute list JSON."""
    if path is None or not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if isinstance(data, dict):
        raw = data.get("muted_card_ids")
    elif isinstance(data, list):
        raw = data
    else:
        return set()
    if not isinstance(raw, list):
        return set()
    return {item.strip() for item in raw if isinstance(item, str) and item.strip()}


def save_muted_card_ids(path: Path, card_ids: Collection[str]) -> None:
    """Atomically write sorted unique card IDs to the mute list JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned = sorted({cid.strip() for cid in card_ids if isinstance(cid, str) and cid.strip()})
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"muted_card_ids": cleaned}, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def fetch_cluster_member_ids(
    conn: sqlite3.Connection,
    cluster_ids: Collection[str],
) -> dict[str, list[str]]:
    """Return primary member card_ids for each requested leaf cluster."""
    ids = sorted({cid for cid in cluster_ids if cid})
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    out: dict[str, list[str]] = {}
    try:
        rows = conn.execute(
            f"""
            SELECT cluster_id, card_id
            FROM cluster_members
            WHERE role = 'primary' AND cluster_id IN ({placeholders})
            """,
            ids,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    for r in rows:
        out.setdefault(str(r["cluster_id"]), []).append(str(r["card_id"]))
    return out


def fetch_session_siblings(
    conn: sqlite3.Connection,
    view: policy.View,
    seed_card_ids: Sequence[str],
    *,
    radius: int = 1,
) -> dict[str, list[RuntimeCandidate]]:
    """Return visible neighboring cards in the same session for each seed card."""
    if not seed_card_ids or radius <= 0:
        return {}
    seed_ids = list(dict.fromkeys(cid for cid in seed_card_ids if cid))
    if not seed_ids:
        return {}
    placeholders = ", ".join("?" for _ in seed_ids)
    try:
        seed_rows = conn.execute(
            f"""
            SELECT card_id, session_id
            FROM cards
            WHERE card_id IN ({placeholders})
            """,
            seed_ids,
        ).fetchall()
        session_by_seed = {
            str(r["card_id"]): str(r["session_id"])
            for r in seed_rows
            if r["session_id"]
        }
        session_ids = sorted(set(session_by_seed.values()))
        if not session_ids:
            return {}
        sess_placeholders = ", ".join("?" for _ in session_ids)
        visible_clause, visible_params = policy.where(view, policy.Field.CARD_ROW, "cards")
        rows = conn.execute(
            f"""
            SELECT card_id, session_id, timestamp, headline, room
            FROM cards
            WHERE session_id IN ({sess_placeholders}) AND {visible_clause}
            ORDER BY session_id, COALESCE(turn_start, 0), timestamp, card_id
            """,
            (*session_ids, *visible_params),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}

    cards_by_session: dict[str, list[RuntimeCandidate]] = {}
    for r in rows:
        sid = str(r["session_id"])
        cards_by_session.setdefault(sid, []).append(
            RuntimeCandidate(
                card_id=str(r["card_id"]),
                timestamp=str(r["timestamp"] or ""),
                headline=str(r["headline"] or ""),
                room=str(r["room"] or ""),
            )
        )

    out: dict[str, list[RuntimeCandidate]] = {}
    for seed_id in seed_ids:
        sid = session_by_seed.get(seed_id)
        if not sid:
            continue
        seq = cards_by_session.get(sid, [])
        idx = next((i for i, c in enumerate(seq) if c.card_id == seed_id), None)
        if idx is None:
            continue
        lo = max(0, idx - radius)
        hi = min(len(seq), idx + radius + 1)
        neighbors = [seq[i] for i in range(lo, hi) if i != idx]
        if neighbors:
            out[seed_id] = neighbors
    return out


def fetch_cluster_top_salience_cards(
    conn: sqlite3.Connection,
    view: policy.View,
    seed_card_ids: Sequence[str],
    *,
    per_cluster_limit: int = 2,
) -> dict[str, list[RuntimeCandidate]]:
    """Return top-salience visible anchor cards sharing a seed card's primary cluster."""
    if not seed_card_ids or per_cluster_limit <= 0:
        return {}
    seed_ids = list(dict.fromkeys(cid for cid in seed_card_ids if cid))
    if not seed_ids:
        return {}
    placeholders = ", ".join("?" for _ in seed_ids)
    try:
        cm_rows = conn.execute(
            f"""
            SELECT card_id, cluster_id
            FROM cluster_members
            WHERE role = 'primary' AND card_id IN ({placeholders})
            ORDER BY card_id, cluster_id
            """,
            seed_ids,
        ).fetchall()
        cluster_by_seed: dict[str, str] = {}
        for r in cm_rows:
            cid = str(r["card_id"])
            if cid not in cluster_by_seed and r["cluster_id"]:
                cluster_by_seed[cid] = str(r["cluster_id"])
        cluster_ids = sorted(set(cluster_by_seed.values()))
        if not cluster_ids:
            return {}
        c_placeholders = ", ".join("?" for _ in cluster_ids)
        visible_clause, visible_params = policy.where(view, policy.Field.CARD_ROW, "cards")
        rows = conn.execute(
            f"""
            SELECT cm.cluster_id, cards.card_id, cards.timestamp, cards.headline, cards.room
            FROM cluster_members cm
            JOIN cards ON cards.card_id = cm.card_id
            LEFT JOIN card_salience cs ON cs.card_id = cards.card_id
            WHERE cm.role = 'primary' AND cm.cluster_id IN ({c_placeholders}) AND {visible_clause}
            ORDER BY cm.cluster_id, COALESCE(cs.is_key, 0) DESC, COALESCE(cs.salience, -1e9) DESC, cards.timestamp DESC, cards.card_id ASC
            """,
            (*cluster_ids, *visible_params),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}

    cards_by_cluster: dict[str, list[RuntimeCandidate]] = {}
    for r in rows:
        cl_id = str(r["cluster_id"])
        cards_by_cluster.setdefault(cl_id, []).append(
            RuntimeCandidate(
                card_id=str(r["card_id"]),
                timestamp=str(r["timestamp"] or ""),
                headline=str(r["headline"] or ""),
                room=str(r["room"] or ""),
                cluster_id=cl_id,
            )
        )

    out: dict[str, list[RuntimeCandidate]] = {}
    for seed_id in seed_ids:
        cl_id = cluster_by_seed.get(seed_id)
        if not cl_id:
            continue
        anchors = [
            c for c in cards_by_cluster.get(cl_id, []) if c.card_id != seed_id
        ][:per_cluster_limit]
        if anchors:
            out[seed_id] = anchors
    return out


def _hydrate_clusters(
    conn: sqlite3.Connection,
    candidates: Sequence[RuntimeCandidate],
) -> list[RuntimeCandidate]:
    """Attach primary leaf cluster_id to each candidate in a single SQL query."""
    if not candidates:
        return []
    card_ids = [c.card_id for c in candidates]
    cluster_by_card: dict[str, str] = {}
    placeholders = ", ".join("?" for _ in card_ids)
    try:
        rows = conn.execute(
            f"""
            SELECT card_id, cluster_id, role
            FROM cluster_members
            WHERE card_id IN ({placeholders})
            ORDER BY CASE WHEN role = 'primary' THEN 0 ELSE 1 END, cluster_id
            """,
            card_ids,
        ).fetchall()
        for r in rows:
            cid = str(r["card_id"])
            if cid not in cluster_by_card:
                cluster_by_card[cid] = str(r["cluster_id"])
    except sqlite3.OperationalError:
        pass
    return [
        RuntimeCandidate(
            card_id=c.card_id,
            timestamp=c.timestamp,
            headline=c.headline,
            room=c.room,
            cluster_id=cluster_by_card.get(c.card_id, c.cluster_id),
            score=c.score,
            body=c.body,
            tags=c.tags,
        )
        for c in candidates
    ]


def fetch_recent_context_cards(
    conn: sqlite3.Connection,
    view: policy.View,
    now_ts: datetime,
    *,
    hours: float,
    max_cards: int,
    muted_ids: Collection[str] = (),
    cluster_mute_ratio: float = 0.5,
) -> list[RuntimeCandidate]:
    """Fetch recent visible card headlines for static disambiguation background."""
    if hours <= 0 or max_cards <= 0:
        return []
    now_dt = now_ts if now_ts.tzinfo is not None else now_ts.replace(tzinfo=timezone.utc)
    cutoff = (now_dt - timedelta(hours=hours)).isoformat()
    visible_clause, visible_params = policy.where(view, policy.Field.CARD_ROW, "cards")
    fetch_n = max_cards * 2 if muted_ids else max_cards
    try:
        rows = conn.execute(
            f"""
            SELECT card_id, timestamp, headline, room
            FROM cards
            WHERE timestamp >= ? AND {visible_clause}
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (cutoff, *visible_params, fetch_n),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    if not rows:
        return []
    cards = [
        RuntimeCandidate(
            card_id=str(r["card_id"]),
            timestamp=str(r["timestamp"] or ""),
            headline=str(r["headline"] or ""),
            room=str(r["room"] or ""),
        )
        for r in rows
    ]
    if muted_ids:
        cards = _hydrate_clusters(conn, cards)
        cluster_members = fetch_cluster_member_ids(
            conn,
            {c.cluster_id for c in cards if c.cluster_id},
        )
        cards = filter_muted_candidates(
            cards,
            muted_ids,
            cluster_members,
            cluster_mute_ratio=cluster_mute_ratio,
        )
    return cards[:max_cards]


def _hydrate_bodies_and_tags(
    conn: sqlite3.Connection,
    view: policy.View,
    candidates: Sequence[RuntimeCandidate],
) -> list[RuntimeCandidate]:
    """Attach policy-filtered body and tags ONLY for the final candidates sent to the gate."""
    if not candidates:
        return []
    card_ids = [c.card_id for c in candidates]
    body_by_card: dict[str, str] = {}
    tags_by_card: dict[str, list[str]] = {}
    placeholders = ", ".join("?" for _ in card_ids)
    try:
        card_rows = conn.execute(
            f"""
            SELECT card_id, room, share, private
            FROM cards
            WHERE card_id IN ({placeholders})
            """,
            card_ids,
        ).fetchall()
        for r in card_rows:
            cid = str(r["card_id"])
            if not policy.allows(view, policy.Field.CARD_ROW, r):
                continue
            parts: list[str] = []
            share_text = str(r["share"] or "").strip()
            if share_text:
                parts.append(share_text)
            if policy.allows(view, policy.Field.PRIVATE, r):
                priv_text = str(r["private"] or "").strip()
                if priv_text:
                    parts.append(priv_text)
            if parts:
                body_by_card[cid] = "\n".join(parts)
    except sqlite3.OperationalError:
        pass

    try:
        tag_rows = conn.execute(
            f"""
            SELECT card_id, tag
            FROM card_tags
            WHERE card_id IN ({placeholders})
            ORDER BY card_id, tag
            """,
            card_ids,
        ).fetchall()
        for r in tag_rows:
            tags_by_card.setdefault(str(r["card_id"]), []).append(str(r["tag"]))
    except sqlite3.OperationalError:
        pass

    return [
        RuntimeCandidate(
            card_id=c.card_id,
            timestamp=c.timestamp,
            headline=c.headline,
            room=c.room,
            cluster_id=c.cluster_id,
            score=c.score,
            body=body_by_card.get(c.card_id, c.body),
            tags=" / ".join(tags_by_card.get(c.card_id, [])) or c.tags,
        )
        for c in candidates
    ]


def load_structure_text(
    path_str: str,
    *,
    base_dir: Path | None = None,
    max_chars: int = 2000,
) -> str:
    """Read an optional room-topology markdown file (fail-open to '')."""
    raw = (path_str or "").strip()
    if not raw or max_chars <= 0:
        return ""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base_dir if base_dir is not None else config.MEMORY) / path
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8").strip()[:max_chars]
    except OSError:
        return ""


def _append_latency_log(
    *,
    via: str,
    viewer: str,
    reason: str,
    local_ms: float,
    llm_ms: float,
    total_ms: float,
    cands: int,
    eval_n: int,
    done_n: int,
    ids: Sequence[str],
    scores: Sequence[tuple[str, float]] = (),
    log_path: Path | None = None,
) -> None:
    """Best-effort single-line latency log (never raises)."""
    target = log_path if log_path is not None else (config.MEMORY / "logs" / "runtime-inject.log")
    ts = datetime.now().astimezone().isoformat(timespec="milliseconds")
    id_str = ",".join(ids) if ids else "-"
    score_str = ",".join(f"{cid}:{sc:+.2f}" for cid, sc in scores) if scores else "-"
    line = (
        f"{ts} via={via} viewer={viewer} reason={reason} "
        f"local_ms={local_ms:.1f} llm_ms={llm_ms:.1f} total_ms={total_ms:.1f} "
        f"cands={cands} eval={eval_n} done={done_n} ids={id_str} scores={score_str}\n"
    )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        return


def fetch_keyword_candidates(
    conn: sqlite3.Connection,
    view: policy.View,
    query: str,
    limit: int,
) -> list[RuntimeCandidate]:
    """Fetch local-only FTS5/tag hits annotated with cluster, tags, and visible body."""
    hits = search(conn, view, query, mode="keyword", limit=limit)
    if not hits:
        return []
    base = [
        RuntimeCandidate(
            card_id=h.card_id,
            timestamp=h.timestamp or "",
            headline=h.headline or "",
            room=h.room or "",
            score=h.score,
        )
        for h in hits
    ]
    return _hydrate_bodies_and_tags(conn, view, _hydrate_clusters(conn, base))


def read_recent_transcript_messages(
    transcript_path: Path,
    max_turns: int,
    *,
    max_bytes: int = 262144,
) -> list[ContextMessage]:
    """Read recent user/assistant text messages from an AGY transcript tail (fail-open)."""
    if max_turns <= 0:
        return []
    try:
        file_size = transcript_path.stat().st_size
        with transcript_path.open("rb") as fh:
            offset = max(0, file_size - max_bytes)
            fh.seek(offset)
            if offset > 0:
                fh.readline()
            raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []

    parsed: list[ContextMessage] = []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        entry_type = obj.get("type")
        raw_step = obj.get("step_index", -1)
        step_index = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else -1
        content = obj.get("content")
        if not isinstance(content, str):
            continue
        if entry_type == "USER_INPUT":
            text = extract_user_request_text(content)
            if text:
                parsed.append(ContextMessage(role="user", text=text, step_index=step_index))
        elif entry_type == "PLANNER_RESPONSE":
            text = content.strip()
            if text:
                parsed.append(ContextMessage(role="assistant", text=text, step_index=step_index))

    return slice_recent_turns(parsed, max_turns)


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
        min_count: int = 2,
        generic_frac: float = 0.15,
    ) -> None:
        if not views:
            return
        try:
            conn = _open_readonly_db(db_path)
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


def fetch_window_keyword_candidates(
    conn: sqlite3.Connection,
    view: policy.View,
    weighted_messages: Sequence[tuple[ContextMessage, float]],
    *,
    per_msg_limit: int,
    final_limit: int,
    msg_max_chars: int,
    extra_weighted_queries: Sequence[tuple[str, float]] = (),
) -> list[RuntimeCandidate]:
    """Run lightweight keyword retrieval per weighted message and fuse into one ranked list."""
    per_msg_hits: list[tuple[float, list[RuntimeCandidate]]] = []
    for msg, weight in weighted_messages:
        if weight <= 0:
            continue
        text = (msg.text or "").strip()[:msg_max_chars]
        if not text:
            continue
        hits = search(conn, view, text, mode="keyword", limit=per_msg_limit)
        if hits:
            per_msg_hits.append(
                (
                    weight,
                    [
                        RuntimeCandidate(
                            card_id=h.card_id,
                            timestamp=h.timestamp or "",
                            headline=h.headline or "",
                            room=h.room or "",
                            score=h.score,
                        )
                        for h in hits
                    ],
                )
            )
    extra_limit = min(per_msg_limit, 8)
    for term, weight in extra_weighted_queries:
        if weight <= 0:
            continue
        cleaned = (term or "").strip()
        if not cleaned:
            continue
        hits = search(conn, view, cleaned, mode="keyword", limit=extra_limit)
        if hits:
            per_msg_hits.append(
                (
                    weight,
                    [
                        RuntimeCandidate(
                            card_id=h.card_id,
                            timestamp=h.timestamp or "",
                            headline=h.headline or "",
                            room=h.room or "",
                            score=h.score,
                        )
                        for h in hits
                    ],
                )
            )
    return fuse_window_candidates(per_msg_hits, limit=final_limit)


def _read_state_map(state_file: Path | None) -> dict[str, Any]:
    if state_file is None or not state_file.is_file():
        return {}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_ledger(state_file: Path | None, conversation_id: str) -> ConversationLedger:
    if state_file is None or not conversation_id:
        return ConversationLedger()
    raw_map = _read_state_map(state_file)
    return ConversationLedger.from_dict(raw_map.get(conversation_id))


def save_ledger(
    state_file: Path | None,
    conversation_id: str,
    ledger: ConversationLedger,
) -> None:
    if state_file is None or not conversation_id:
        return
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        raw_map = _read_state_map(state_file)
        # Re-insert so dict order reflects recency; cap total entries.
        raw_map.pop(conversation_id, None)
        raw_map[conversation_id] = ledger.to_dict()
        if len(raw_map) > MAX_TRACKED_CONVERSATIONS:
            excess = len(raw_map) - MAX_TRACKED_CONVERSATIONS
            for old_key in list(raw_map.keys())[:excess]:
                raw_map.pop(old_key, None)

        fd, tmp_name = tempfile.mkstemp(
            dir=str(state_file.parent),
            prefix=f".{state_file.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(raw_map, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, state_file)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError:
        return


def _resolve_model_profile(cfg: config.Config | None, name: str) -> config.ModelProfile | None:
    if cfg is None:
        return None
    try:
        return cfg.model_profile(name)
    except ValueError:
        return None


def run_runtime_inject(
    query: str,
    viewer: str,
    *,
    db_path: Path = DB,
    state_file: Path | None = None,
    conversation_id: str = "default",
    step_count: int | None = None,
    context_messages: Sequence[ContextMessage] | None = None,
    transcript_path: Path | None = None,
    muted_cards_file: Path | None = None,
    no_llm: bool = False,
    dry_run: bool = False,
    now_ts: datetime | None = None,
    settings_override: dict[str, Any] | None = None,
    cfg_override: config.Config | None = None,
    cooc_cache: CooccurrenceCache | None = None,
    via: str = "direct",
    log_path: Path | None = None,
) -> RuntimeInjectResult:
    """Execute one runtime pointer-injection pass (strictly read-only DB)."""
    t0 = time.monotonic()
    should_log = (not dry_run) and (log_path is not None or db_path == DB)

    def _finish(
        selected: list[RuntimeCandidate],
        reason: str,
        cand_count: int,
        llm_called: bool,
        *,
        local_ms: float | None = None,
        llm_ms: float = 0.0,
        eval_n: int = 0,
        done_n: int = 0,
        scores: Sequence[tuple[str, float]] = (),
    ) -> RuntimeInjectResult:
        total_ms = round((time.monotonic() - t0) * 1000.0, 2)
        sel_ids = [c.card_id for c in selected]
        if should_log:
            _append_latency_log(
                via=via,
                viewer=viewer,
                reason=reason,
                local_ms=total_ms if local_ms is None else local_ms,
                llm_ms=llm_ms,
                total_ms=total_ms,
                cands=cand_count,
                eval_n=eval_n,
                done_n=done_n,
                ids=sel_ids,
                scores=scores,
                log_path=log_path,
            )
        return RuntimeInjectResult(
            pointer_block=format_pointer_block(selected),
            selected_ids=sel_ids,
            reason=reason,
            candidate_count=cand_count,
            elapsed_ms=total_ms,
            llm_called=llm_called,
        )

    cfg_obj = cfg_override
    if cfg_obj is None:
        try:
            cfg_obj = config.load()
        except (FileNotFoundError, ValueError, OSError):
            cfg_obj = None

    if settings_override is not None:
        settings = settings_override
    elif cfg_obj is not None:
        settings = cfg_obj.settings
    else:
        try:
            settings = config.load_settings()
        except (FileNotFoundError, ValueError, OSError):
            settings = {}

    rt_cfg: RuntimeConfig = parse_runtime_config(settings)
    if not rt_cfg.enabled:
        return _finish([], "disabled", 0, False)

    if should_skip_prompt(query, min_chars=rt_cfg.min_query_chars):
        return _finish([], "skipped_noise", 0, False)

    view = policy.parse_view(viewer)
    if cfg_obj is not None and not view.all_rooms:
        enabled_any = any(
            (room_cfg := cfg_obj.room(rname)) is not None and room_cfg.has_output("runtime_inject")
            for rname in view.rooms
        )
        if not enabled_any:
            return _finish([], "room_disabled", 0, False)
    now = now_ts if now_ts is not None else datetime.now(timezone.utc)

    if context_messages is not None:
        raw_history = list(context_messages)
    elif transcript_path is not None:
        read_turns = max(rt_cfg.window_turns, rt_cfg.cache_max_turns) + 2
        raw_history = read_recent_transcript_messages(transcript_path, max_turns=read_turns)
    else:
        raw_history = []

    all_messages = merge_current_user_message(raw_history, query)
    search_window = slice_recent_turns(all_messages, rt_cfg.window_turns)
    weighted = compute_window_weights(
        search_window,
        turn_decay=rt_cfg.turn_decay,
        assistant_weight=rt_cfg.assistant_weight,
    )

    muted_path = muted_cards_file if muted_cards_file is not None else default_muted_cards_path(rt_cfg)
    muted_ids = load_muted_card_ids(muted_path)

    # Fetch slightly wider than candidate_limit so recency/mute filtering doesn't starve results.
    fetch_limit = max(rt_cfg.candidate_limit * 2, 24)
    all_muted = False
    to_eval: list[RuntimeCandidate] = []
    momentum_neighbors_by_seed: dict[str, set[str]] = {}
    ledger = load_ledger(state_file, conversation_id)
    updated_ledger = ledger
    gate_context: list[ContextMessage] = []
    reason = "no_candidates"
    candidates: list[RuntimeCandidate] = []
    conn = _open_readonly_db(db_path)
    try:
        extra_weighted_queries: list[tuple[str, float]] = []
        if rt_cfg.cooc_expand_top_k > 0 and rt_cfg.cooc_weight_decay > 0:
            try:
                cooc_index = (
                    cooc_cache.get(
                        conn,
                        db_path,
                        view,
                        min_count=rt_cfg.cooc_min_count,
                        generic_frac=rt_cfg.cooc_generic_frac,
                    )
                    if cooc_cache is not None
                    else load_cooccurrence_index(
                        conn,
                        view,
                        min_count=rt_cfg.cooc_min_count,
                        generic_frac=rt_cfg.cooc_generic_frac,
                    )
                )
                _, query_tokens = _jieba_query_exprs(query)
                expanded_terms = expand_cooccurrence_terms(
                    cooc_index,
                    query_tokens,
                    raw_text=query,
                    max_terms=rt_cfg.cooc_expand_top_k,
                )
                for idx, (term, _score) in enumerate(expanded_terms):
                    term_weight = round(rt_cfg.cooc_weight_decay * (0.85 ** idx), 6)
                    if term_weight > 0:
                        extra_weighted_queries.append((term, term_weight))
            except (sqlite3.Error, OSError):
                extra_weighted_queries = []
        raw_candidates = fetch_window_keyword_candidates(
            conn,
            view,
            weighted,
            per_msg_limit=fetch_limit,
            final_limit=fetch_limit,
            msg_max_chars=rt_cfg.msg_max_chars,
            extra_weighted_queries=extra_weighted_queries,
        )
        candidates = filter_recent_candidates(
            raw_candidates, now, exclude_recent_hours=rt_cfg.exclude_recent_hours
        )
        extra_candidates: list[RuntimeCandidate] = []
        # Layer 1: same-session sibling expansion for top keyword seeds.
        if candidates and rt_cfg.sibling_expand_top_k > 0 and rt_cfg.sibling_weight_decay > 0:
            kw_seeds = candidates[: rt_cfg.sibling_expand_top_k]
            sib_map = fetch_session_siblings(
                conn,
                view,
                [c.card_id for c in kw_seeds],
                radius=1,
            )
            for seed in kw_seeds:
                sib_score = round(seed.score * rt_cfg.sibling_weight_decay, 6)
                for sib in sib_map.get(seed.card_id, ()):
                    extra_candidates.append(
                        RuntimeCandidate(
                            card_id=sib.card_id,
                            timestamp=sib.timestamp,
                            headline=sib.headline,
                            room=sib.room,
                            cluster_id=sib.cluster_id,
                            score=sib_score,
                        )
                    )
        # Layer 2: session momentum from recently injected cards.
        momentum_seeds = active_momentum_seeds(ledger, rt_cfg, step_count=step_count)
        if momentum_seeds:
            m_ids = [cid for cid, _ in momentum_seeds]
            m_sib_map = fetch_session_siblings(conn, view, m_ids, radius=1)
            m_cluster_map = (
                fetch_cluster_top_salience_cards(
                    conn,
                    view,
                    m_ids,
                    per_cluster_limit=rt_cfg.momentum_cluster_anchors,
                )
                if rt_cfg.momentum_cluster_anchors > 0
                else {}
            )
            for cid, weight in momentum_seeds:
                seed_nbrs = momentum_neighbors_by_seed.setdefault(cid, set())
                for sib in m_sib_map.get(cid, ()):
                    seed_nbrs.add(sib.card_id)
                    extra_candidates.append(
                        RuntimeCandidate(
                            card_id=sib.card_id,
                            timestamp=sib.timestamp,
                            headline=sib.headline,
                            room=sib.room,
                            cluster_id=sib.cluster_id,
                            score=round(weight, 6),
                        )
                    )
                anc_score = round(weight * 0.85, 6)
                for anc in m_cluster_map.get(cid, ()):
                    seed_nbrs.add(anc.card_id)
                    extra_candidates.append(
                        RuntimeCandidate(
                            card_id=anc.card_id,
                            timestamp=anc.timestamp,
                            headline=anc.headline,
                            room=anc.room,
                            cluster_id=anc.cluster_id,
                            score=anc_score,
                        )
                    )
        if extra_candidates:
            extra_candidates = filter_recent_candidates(
                extra_candidates, now, exclude_recent_hours=rt_cfg.exclude_recent_hours
            )
            candidates = merge_activated_candidates(
                candidates, extra_candidates, limit=fetch_limit
            )
        if candidates:
            candidates = _hydrate_clusters(conn, candidates)
        if muted_ids and candidates:
            cluster_members = fetch_cluster_member_ids(
                conn,
                {c.cluster_id for c in candidates if c.cluster_id},
            )
            candidates = filter_muted_candidates(
                candidates,
                muted_ids,
                cluster_members,
                cluster_mute_ratio=rt_cfg.cluster_mute_ratio,
            )
            all_muted = not candidates
        if candidates:
            to_eval, updated_ledger, reason = evaluate_candidates(
                candidates, ledger, rt_cfg, step_count=step_count
            )
            if reason == "trigger" and to_eval and not no_llm:
                to_eval = _hydrate_bodies_and_tags(conn, view, to_eval)
                prev_anchor = updated_ledger.context_anchor_step
                gate_context, new_anchor = select_cache_window(
                    all_messages,
                    prev_anchor,
                    rt_cfg.window_turns,
                    rt_cfg.cache_max_turns,
                )
                updated_ledger.context_anchor_step = new_anchor
                should_refresh_recent = (new_anchor != prev_anchor) or (prev_anchor == -1)
                if rt_cfg.recent_context_hours <= 0 or rt_cfg.recent_context_max_cards <= 0:
                    updated_ledger.recent_context_snapshot = ""
                elif should_refresh_recent:
                    recent_cards = fetch_recent_context_cards(
                        conn,
                        view,
                        now,
                        hours=rt_cfg.recent_context_hours,
                        max_cards=rt_cfg.recent_context_max_cards,
                        muted_ids=muted_ids,
                        cluster_mute_ratio=rt_cfg.cluster_mute_ratio,
                    )
                    updated_ledger.recent_context_snapshot = format_recent_context_block(
                        recent_cards,
                        hours=rt_cfg.recent_context_hours,
                    )
    finally:
        conn.close()

    if all_muted:
        return _finish([], "all_muted", 0, False)
    if not candidates:
        return _finish([], "no_candidates", 0, False)

    if reason != "trigger":
        if not dry_run:
            save_ledger(state_file, conversation_id, updated_ledger)
        return _finish([], reason, len(candidates), False)

    local_ms = round((time.monotonic() - t0) * 1000.0, 2)
    llm_ms = 0.0
    gate_stats: dict[str, Any] = {}
    scored_pairs: list[tuple[str, float]] = []
    llm_called = False
    if no_llm:
        selected = to_eval[: rt_cfg.max_inject]
    else:
        profile = _resolve_model_profile(cfg_obj, rt_cfg.model_profile)
        if profile is None or profile.provider != "api":
            if not dry_run:
                save_ledger(state_file, conversation_id, updated_ledger)
            return _finish([], "no_api_profile", len(to_eval), False, local_ms=local_ms, eval_n=len(to_eval))

        # Budget remaining time carefully so hook stays within its outer timeout.
        remaining = max(0.3, rt_cfg.timeout_seconds - (time.monotonic() - t0))
        structure_text = load_structure_text(
            rt_cfg.structure_file,
            base_dir=cfg_obj.base_dir if cfg_obj is not None else config.MEMORY,
        )
        room_context = format_room_context_block(
            viewer=viewer,
            structure_text=structure_text,
        )
        recent_context = updated_ledger.recent_context_snapshot
        llm_called = True
        t_llm = time.monotonic()
        if rt_cfg.gate_mode == "jev":
            scored = score_candidates_jev(
                gate_context,
                to_eval,
                profile,
                timeout_seconds=remaining,
                top_logprobs=rt_cfg.jev_top_logprobs,
                temperature=rt_cfg.jev_temperature,
                msg_max_chars=rt_cfg.msg_max_chars,
                room_context=room_context,
                recent_context=recent_context,
                tail_grace_seconds=rt_cfg.jev_tail_grace_seconds,
                min_done_for_grace=rt_cfg.jev_min_done_for_grace,
                stats=gate_stats,
            )
            llm_ms = round((time.monotonic() - t_llm) * 1000.0, 2)
            if not scored:
                if not dry_run:
                    save_ledger(state_file, conversation_id, updated_ledger)
                return _finish(
                    [],
                    "llm_empty_or_error",
                    len(to_eval),
                    True,
                    local_ms=local_ms,
                    llm_ms=llm_ms,
                    eval_n=len(to_eval),
                    done_n=int(gate_stats.get("done", 0)),
                )
            scored_pairs = sorted(
                ((c.card_id, float(s)) for c, s in scored),
                key=lambda item: (-item[1], item[0]),
            )
            selected = select_by_log_odds(
                scored,
                threshold=rt_cfg.jev_threshold,
                max_inject=rt_cfg.max_inject,
            )
            reason = "injected" if selected else "llm_rejected"
            selected_id_set = {c.card_id for c in selected}
            rejected_ids = [c.card_id for c, _ in scored if c.card_id not in selected_id_set]
            updated_ledger = record_rejected(updated_ledger, rejected_ids)
            evaluated_ids = {c.card_id for c, _ in scored}
            eval_neighbors_by_seed = {
                sid: (nbrs & evaluated_ids)
                for sid, nbrs in momentum_neighbors_by_seed.items()
                if (nbrs & evaluated_ids)
            }
            if eval_neighbors_by_seed:
                updated_ledger = prune_momentum_seeds(
                    updated_ledger, eval_neighbors_by_seed, selected_id_set
                )
        else:
            messages = build_gate_messages(
                gate_context,
                to_eval,
                rt_cfg.max_inject,
                msg_max_chars=rt_cfg.msg_max_chars,
                room_context=room_context,
                recent_context=recent_context,
            )
            raw_reply = call_gate_api(
                messages,
                profile,
                timeout_seconds=remaining,
                max_tokens=rt_cfg.max_tokens,
            )
            llm_ms = round((time.monotonic() - t_llm) * 1000.0, 2)
            gate_stats["done"] = 1 if raw_reply else 0
            if not raw_reply:
                if not dry_run:
                    save_ledger(state_file, conversation_id, updated_ledger)
                return _finish(
                    [],
                    "llm_empty_or_error",
                    len(to_eval),
                    True,
                    local_ms=local_ms,
                    llm_ms=llm_ms,
                    eval_n=len(to_eval),
                    done_n=0,
                )

            by_id = {c.card_id: c for c in to_eval}
            chosen_ids = parse_gate_response(raw_reply, set(by_id.keys()), rt_cfg.max_inject)
            selected = [by_id[cid] for cid in chosen_ids]
            reason = "injected" if selected else "llm_rejected"
            selected_id_set = set(chosen_ids)
            rejected_ids = [c.card_id for c in to_eval if c.card_id not in selected_id_set]
            updated_ledger = record_rejected(updated_ledger, rejected_ids)
            evaluated_ids = {c.card_id for c in to_eval}
            eval_neighbors_by_seed = {
                sid: (nbrs & evaluated_ids)
                for sid, nbrs in momentum_neighbors_by_seed.items()
                if (nbrs & evaluated_ids)
            }
            if eval_neighbors_by_seed:
                updated_ledger = prune_momentum_seeds(
                    updated_ledger, eval_neighbors_by_seed, selected_id_set
                )

    if selected:
        updated_ledger = record_injected(updated_ledger, [c.card_id for c in selected])
    if not dry_run:
        save_ledger(state_file, conversation_id, updated_ledger)
    return _finish(
        selected,
        reason,
        len(to_eval),
        llm_called,
        local_ms=local_ms,
        llm_ms=llm_ms,
        eval_n=len(to_eval),
        done_n=int(gate_stats.get("done", 0)),
        scores=scored_pairs,
    )


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Neroli runtime pointer-injection CLI / AGY hook")
    ap.add_argument("--stdin-agy", action="store_true", help="Read AGY PreInvocation payload from stdin")
    ap.add_argument("--query", default="", help="Direct query text (non-stdin mode)")
    ap.add_argument("--viewer", default=os.environ.get("NEROLI_VIEWER") or "", help="Room viewer name")
    ap.add_argument("--db", type=Path, default=DB, help="SQLite database path")
    ap.add_argument("--state-file", type=Path, default=None, help="JSON ledger path")
    ap.add_argument("--conversation-id", default="default", help="Conversation ID for ledger key")
    ap.add_argument("--no-llm", action="store_true", help="Bypass LLM gate and pick top keyword hits")
    ap.add_argument("--dry-run", action="store_true", help="Do not persist ledger updates")
    ap.add_argument("--mute-card", nargs="+", default=None, metavar="CARD_ID", help="Add card_id(s) to mute list and exit")
    ap.add_argument(
        "--mute-cluster",
        nargs="+",
        default=None,
        metavar="CLUSTER_ID",
        help="Add primary member card_id(s) from cluster_id(s) to mute list and exit",
    )
    ap.add_argument("--muted-file", type=Path, default=None, help="Override muted cards JSON path")
    ap.add_argument("--debug", action="store_true", help="Log diagnostic info to stderr")
    return ap


def _emit_agy_output(pointer_block: str) -> None:
    if pointer_block:
        print(
            json.dumps(
                {"injectSteps": [{"systemMessage": {"systemMessage": pointer_block}}]},
                ensure_ascii=False,
            )
        )
    else:
        print("{}")


def _handle_mute_command(args: argparse.Namespace) -> int:
    try:
        settings = config.load_settings()
    except (FileNotFoundError, ValueError, OSError):
        settings = {}
    rt_cfg = parse_runtime_config(settings)
    muted_path = args.muted_file if args.muted_file is not None else default_muted_cards_path(rt_cfg)
    existing = load_muted_card_ids(muted_path)
    to_add: set[str] = {cid.strip() for cid in (args.mute_card or []) if cid.strip()}
    if args.mute_cluster:
        conn = _open_readonly_db(args.db)
        try:
            members_by_cluster = fetch_cluster_member_ids(conn, args.mute_cluster)
        finally:
            conn.close()
        for members in members_by_cluster.values():
            to_add.update(members)
    merged = existing | to_add
    save_muted_card_ids(muted_path, merged)
    added = len(merged - existing)
    print(f"muted +{added} card(s) (total={len(merged)}) -> {muted_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)

    if args.mute_card or args.mute_cluster:
        return _handle_mute_command(args)

    if args.stdin_agy:
        try:
            raw_stdin = sys.stdin.read()
            if not raw_stdin.strip():
                print("{}")
                return 0
            payload = json.loads(raw_stdin)
            if not isinstance(payload, dict):
                print("{}")
                return 0
            # Critical fast-path: PreInvocation fires on every model call in a turn.
            if payload.get("invocationNum", 0) != 0:
                print("{}")
                return 0

            query = str(payload.get("lastUserInput") or "")
            conv_id = str(payload.get("conversationId") or args.conversation_id or "default")
            raw_steps = payload.get("initialNumSteps")
            step_count = raw_steps if isinstance(raw_steps, int) and not isinstance(raw_steps, bool) else None
            state_file = args.state_file
            transcript_path: Path | None = None
            art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
            if art_dir:
                if state_file is None:
                    state_file = Path(art_dir) / "scratch" / ".neroli_runtime_state.json"
                transcript_path = Path(art_dir) / ".system_generated" / "logs" / "transcript.jsonl"

            viewer = args.viewer or "share-only"
            if viewer == "share-only":
                print("{}")
                return 0

            res = run_runtime_inject(
                query,
                viewer,
                db_path=args.db,
                state_file=state_file,
                conversation_id=conv_id,
                step_count=step_count,
                transcript_path=transcript_path,
                muted_cards_file=args.muted_file,
                no_llm=args.no_llm,
                dry_run=args.dry_run,
            )
            if args.debug:
                print(
                    f"[runtime-inject] reason={res.reason} cands={res.candidate_count} "
                    f"llm={res.llm_called} ids={res.selected_ids} ms={res.elapsed_ms}",
                    file=sys.stderr,
                )
            _emit_agy_output(res.pointer_block)
            return 0
        except Exception as exc:  # noqa: BLE001 -- PreInvocation hook must fail open
            if args.debug:
                print(f"[runtime-inject] error={type(exc).__name__}: {exc}", file=sys.stderr)
            print("{}")
            return 0

    viewer = args.viewer or ""
    if not viewer:
        print("missing --viewer", file=sys.stderr)
        return 2
    res = run_runtime_inject(
        args.query,
        viewer,
        db_path=args.db,
        state_file=args.state_file,
        conversation_id=args.conversation_id,
        muted_cards_file=args.muted_file,
        no_llm=args.no_llm,
        dry_run=args.dry_run,
    )
    if args.debug:
        print(
            f"[runtime-inject] reason={res.reason} cands={res.candidate_count} "
            f"llm={res.llm_called} ids={res.selected_ids} ms={res.elapsed_ms}",
            file=sys.stderr,
        )
    if res.pointer_block:
        print(res.pointer_block)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
