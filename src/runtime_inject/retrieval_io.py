"""Read-only SQLite retrieval and hydration helpers for runtime_inject."""
from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from urllib.parse import quote

import policy
from retrieval.search import search

from .core import (
    ContextMessage,
    RuntimeCandidate,
    filter_muted_candidates,
    filter_recent_candidates,
    fuse_window_candidates,
)
from .mute import fetch_cluster_members

__all__ = [
    "fetch_cluster_top_salience_cards",
    "fetch_leaf_cluster_candidates",
    "fetch_recent_context_cards",
    "fetch_session_siblings",
    "fetch_window_keyword_candidates",
    "open_readonly_db",
]


def open_readonly_db(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"database does not exist: {resolved}")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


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
        cluster_members = fetch_cluster_members(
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


def fetch_leaf_cluster_candidates(
    conn: sqlite3.Connection,
    view: policy.View,
    scored_clusters: Sequence[tuple[str, float]],
    *,
    per_cluster_limit: int = 2,
    exclude_recent_hours: float = 24.0,
    now_ts: datetime,
    muted_ids: Collection[str] = (),
    limit: int = 16,
) -> list[RuntimeCandidate]:
    """Fetch top-salience visible primary cards from scored leaf clusters."""
    if not scored_clusters or per_cluster_limit <= 0 or limit <= 0:
        return []
    ordered_clusters = [(cid, float(score)) for cid, score in scored_clusters if cid and score > 0]
    if not ordered_clusters:
        return []
    cluster_ids = list(dict.fromkeys(cid for cid, _ in ordered_clusters))
    c_placeholders = ", ".join("?" for _ in cluster_ids)
    visible_clause, visible_params = policy.where(view, policy.Field.CARD_ROW, "cards")
    try:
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
        return []

    muted_set = {m for m in muted_ids if m}
    by_cluster: dict[str, list[RuntimeCandidate]] = {}
    for r in rows:
        cid = str(r["card_id"])
        if cid in muted_set:
            continue
        cl_id = str(r["cluster_id"])
        by_cluster.setdefault(cl_id, []).append(
            RuntimeCandidate(
                card_id=cid,
                timestamp=str(r["timestamp"] or ""),
                headline=str(r["headline"] or ""),
                room=str(r["room"] or ""),
                cluster_id=cl_id,
            )
        )

    out: list[RuntimeCandidate] = []
    seen_cards: set[str] = set()
    for cl_id, cl_score in ordered_clusters:
        cands = by_cluster.get(cl_id, [])
        if exclude_recent_hours > 0 and cands:
            cands = filter_recent_candidates(cands, now_ts, exclude_recent_hours=exclude_recent_hours)
        picked = 0
        for cand in cands:
            if cand.card_id in seen_cards:
                continue
            seen_cards.add(cand.card_id)
            out.append(
                RuntimeCandidate(
                    card_id=cand.card_id,
                    timestamp=cand.timestamp,
                    headline=cand.headline,
                    room=cand.room,
                    cluster_id=cl_id,
                    score=round(cl_score * (0.95 ** picked), 6),
                )
            )
            picked += 1
            if picked >= per_cluster_limit or len(out) >= limit:
                break
        if len(out) >= limit:
            break
    out.sort(key=lambda c: (-round(c.score, 9), c.card_id))
    return out[:limit]


def fetch_window_keyword_candidates(
    conn: sqlite3.Connection,
    view: policy.View,
    weighted_messages: Sequence[tuple[ContextMessage, float]],
    *,
    per_msg_limit: int,
    final_limit: int,
    msg_max_chars: int,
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
    return fuse_window_candidates(per_msg_hits, limit=final_limit)


