"""Card, community, raw transcript, sibling, trajectory, and history queries."""
from __future__ import annotations

import sqlite3
from collections.abc import Collection, Sequence
from typing import Any

import config
import history
import policy
from policy import Field, View

from .access import _require_view
from .types import (
    _SQLITE_IN_CHUNK,
    CardDetail,
    CardHit,
    Community,
    RawTurn,
    Trajectory,
    TrajectoryNode,
    _until_bound,
)


def _subtree_ids(conn: sqlite3.Connection, cluster_id: str) -> list[str]:
    rows = conn.execute(
        """
        WITH RECURSIVE sub(cluster_id) AS (
            SELECT cluster_id FROM clusters WHERE cluster_id = ?
            UNION ALL
            SELECT c.cluster_id FROM clusters c JOIN sub ON c.parent_cluster_id = sub.cluster_id
        )
        SELECT cluster_id FROM sub
        """,
        (cluster_id,),
    ).fetchall()
    return [r["cluster_id"] for r in rows]


def _community_agg(
    conn: sqlite3.Connection, view: View, cluster_id: str
) -> tuple[int, str | None, str | None]:
    ids = _subtree_ids(conn, cluster_id)
    if not ids:
        return 0, None, None
    ph = ",".join("?" for _ in ids)
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    row = conn.execute(
        f"""
        SELECT COUNT(DISTINCT c.card_id) AS n,
               MIN(c.timestamp) AS t0,
               MAX(c.timestamp) AS t1
        FROM cluster_members cm
        JOIN cards c ON c.card_id = cm.card_id
        WHERE cm.role = 'primary'
          AND cm.cluster_id IN ({ph})
          AND {vis_sql}
        """,
        [*ids, *vis_params],
    ).fetchone()
    return int(row["n"] or 0), row["t0"], row["t1"]


def communities(
    conn: sqlite3.Connection, view: View, *, parent: str | None = None
) -> list[Community]:
    """List visible communities (top level when ``parent=None``, else direct children)."""
    _require_view(view)
    if parent is None:
        rows = conn.execute(
            "SELECT cluster_id, summary, level FROM clusters WHERE level = 1"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT cluster_id, summary, level FROM clusters WHERE parent_cluster_id = ?",
            (parent,),
        ).fetchall()

    out: list[Community] = []
    for row in rows:
        n, t0, t1 = _community_agg(conn, view, row["cluster_id"])
        if n == 0:
            continue
        is_leaf = (
            conn.execute(
                "SELECT 1 FROM clusters WHERE parent_cluster_id = ? LIMIT 1",
                (row["cluster_id"],),
            ).fetchone()
            is None
        )
        out.append(
            Community(
                cluster_id=row["cluster_id"],
                summary=row["summary"],
                level=row["level"],
                is_leaf=is_leaf,
                size=n,
                t_start=t0,
                t_end=t1,
            )
        )
    out.sort(key=lambda c: c.size, reverse=True)
    return out


def timeline(
    conn: sqlite3.Connection,
    view: View,
    cluster_id: str,
    *,
    limit: int | None = None,
    since: str | None = None,
    until: str | None = None,
    rooms: Collection[str] | None = None,
) -> list[CardHit]:
    """Reverse-chronological visible cards belonging to ``cluster_id`` subtree."""
    _require_view(view)
    ids = _subtree_ids(conn, cluster_id)
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(rooms, "c")
    clauses = ["cm.role = 'primary'", f"cm.cluster_id IN ({ph})", vis_sql, rm_sql]
    params: list[Any] = [*ids, *vis_params, *rm_params]
    if since:
        clauses.append("c.timestamp >= ?")
        params.append(since)
    if until:
        clauses.append("c.timestamp <= ?")
        params.append(_until_bound(until))
    limit_sql = ""
    if limit is not None:
        limit_sql = " LIMIT ?"
        params.append(limit)
    rows = conn.execute(
        f"""
        SELECT DISTINCT c.card_id, c.timestamp, c.headline, c.room
        FROM cluster_members cm
        JOIN cards c ON c.card_id = cm.card_id
        WHERE {' AND '.join(clauses)}
        ORDER BY c.timestamp DESC
        {limit_sql}
        """,
        params,
    ).fetchall()
    return [CardHit(r["card_id"], r["timestamp"], r["headline"], r["room"]) for r in rows]


def _speaker_labels() -> tuple[str, str]:
    try:
        settings = config.load_settings()
    except OSError:
        settings = {}
    return config.user_name(settings), config.agent_name(settings)


def _node_speaker(role: str, user_label: str, agent_label: str) -> str:
    if role == "user":
        return user_label
    if role == "assistant":
        return agent_label
    return role or "unknown"


def _load_raw_from_tree(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
    *,
    raw_context_turns: int,
    user_label: str,
    agent_label: str,
) -> list[RawTurn]:
    prefix: list[sqlite3.Row] = []
    if raw_context_turns > 0:
        cur_parent = rows[0]["parent_node_id"]
        seen = {r["node_id"] for r in rows}
        while cur_parent and len(prefix) < raw_context_turns and cur_parent not in seen:
            seen.add(cur_parent)
            p = conn.execute(
                """
                SELECT node_id, parent_node_id, role, text, occurred_at, kind
                FROM conversation_nodes WHERE node_id = ?
                """,
                (cur_parent,),
            ).fetchone()
            if p is None:
                break
            if p["kind"] == "message":
                prefix.append(p)
            cur_parent = p["parent_node_id"]
        prefix.reverse()

    suffix: list[sqlite3.Row] = []
    if raw_context_turns > 0:
        cur_id = rows[-1]["node_id"]
        seen = {r["node_id"] for r in rows} | {r["node_id"] for r in prefix}
        steps = 0
        while len(suffix) < raw_context_turns and steps < raw_context_turns * 3:
            steps += 1
            ch = conn.execute(
                """
                SELECT node_id, parent_node_id, role, text, occurred_at, kind
                FROM conversation_nodes
                WHERE parent_node_id = ?
                ORDER BY COALESCE(occurred_at, ''), node_id
                LIMIT 1
                """,
                (cur_id,),
            ).fetchone()
            if ch is None or ch["node_id"] in seen:
                break
            seen.add(ch["node_id"])
            if ch["kind"] == "message":
                suffix.append(ch)
            cur_id = ch["node_id"]

    ordered = [*prefix, *rows, *suffix]
    start_idx = 1 - len(prefix)
    return [
        RawTurn(
            round=idx,
            speaker=_node_speaker(r["role"] or "", user_label, agent_label),
            timestamp=r["occurred_at"],
            text=r["text"] or "",
            node_id=r["node_id"],
        )
        for idx, r in enumerate(ordered, start=start_idx)
    ]


def _load_raw_from_turns_fallback(
    conn: sqlite3.Connection,
    card_row: sqlite3.Row,
    *,
    raw_context_turns: int,
) -> list[RawTurn]:
    """Transitional fallback strictly for the rare ancient legacy cards with 0 card_nodes rows."""
    clauses = ["t.session_id = ?"]
    params: list[Any] = [card_row["session_id"]]
    if card_row["turn_start"] is not None:
        lo = max(1, int(card_row["turn_start"]) - max(0, raw_context_turns))
        clauses.append("t.round >= ?")
        params.append(lo)
    if card_row["turn_end"] is not None:
        hi = int(card_row["turn_end"]) + max(0, raw_context_turns)
        clauses.append("t.round <= ?")
        params.append(hi)
    turn_rows = conn.execute(
        f"""
        SELECT t.round, m.speaker, m.timestamp, m.text, t.source_uuid
        FROM turns t
        JOIN messages m ON m.source_uuid = t.source_uuid
        WHERE {' AND '.join(clauses)}
        ORDER BY t.round, t.message_seq, t.line_no
        """,
        params,
    ).fetchall()
    return [
        RawTurn(
            round=r["round"],
            speaker=r["speaker"],
            timestamp=r["timestamp"],
            text=r["text"],
            node_id=r["source_uuid"],
        )
        for r in turn_rows
    ]


def _load_raw_nodes(
    conn: sqlite3.Connection,
    card_row: sqlite3.Row,
    *,
    raw_context_turns: int = 0,
) -> list[RawTurn]:
    user_label, agent_label = _speaker_labels()
    rows = conn.execute(
        """
        SELECT cn.position, n.node_id, n.parent_node_id, n.role, n.text, n.occurred_at
        FROM card_nodes cn
        JOIN conversation_nodes n ON n.node_id = cn.node_id
        WHERE cn.card_id = ?
        ORDER BY cn.position
        """,
        (card_row["card_id"],),
    ).fetchall()
    if rows:
        return _load_raw_from_tree(
            conn,
            rows,
            raw_context_turns=raw_context_turns,
            user_label=user_label,
            agent_label=agent_label,
        )
    return _load_raw_from_turns_fallback(
        conn, card_row, raw_context_turns=raw_context_turns
    )


def _build_card_detail(
    view: View,
    row: sqlite3.Row,
    tags: list[str],
    *,
    raw: list[RawTurn] | None = None,
    raw_unavailable: str | None = None,
) -> CardDetail:
    private = (
        (row["private"] or "") if policy.allows(view, Field.PRIVATE, row) else ""
    )
    return CardDetail(
        card_id=row["card_id"],
        session_id=row["session_id"],
        timestamp=row["timestamp"],
        room=row["room"],
        headline=row["headline"] or "",
        share=row["share"] or "",
        private=private,
        tags=tags,
        turn_start=row["turn_start"],
        turn_end=row["turn_end"],
        source=row["source"] or "legacy",
        raw=raw,
        raw_unavailable=raw_unavailable,
    )


def _resolve_raw_for_row(
    conn: sqlite3.Connection,
    view: View,
    row: sqlite3.Row,
    *,
    raw_context_turns: int = 0,
) -> tuple[list[RawTurn] | None, str | None]:
    if policy.allows(view, Field.RAW_NODES, row):
        return (
            _load_raw_nodes(conn, row, raw_context_turns=max(0, raw_context_turns)),
            None,
        )
    cid = row["card_id"]
    return (
        None,
        f"card {cid!r} belongs to room {row['room']!r}; "
        f"switch viewer to {row['room']!r} or '*' to inspect raw turns",
    )


def _load_card_details(
    conn: sqlite3.Connection,
    view: View,
    card_ids: Sequence[str],
    *,
    include_raw: bool = False,
) -> dict[str, CardDetail]:
    """Batch-load visible CardDetail summaries (with optional R2 raw turns), honoring R1/R2."""
    _require_view(view)
    unique_ids = list(dict.fromkeys(cid for cid in card_ids if cid))
    if not unique_ids:
        return {}

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    out: dict[str, CardDetail] = {}
    for offset in range(0, len(unique_ids), _SQLITE_IN_CHUNK):
        batch = unique_ids[offset : offset + _SQLITE_IN_CHUNK]
        ph = ",".join("?" for _ in batch)
        batch_rows = conn.execute(
            f"""
            SELECT c.card_id, c.session_id, c.timestamp, c.room, c.headline,
                   c.share, c.private, c.turn_start, c.turn_end, c.source
            FROM cards c
            WHERE c.card_id IN ({ph}) AND {vis_sql}
            """,
            [*batch, *vis_params],
        ).fetchall()
        if not batch_rows:
            continue
        vis_batch_ids = [r["card_id"] for r in batch_rows]
        vph = ",".join("?" for _ in vis_batch_ids)
        batch_tags: dict[str, list[str]] = {}
        for tag_row in conn.execute(
            f"SELECT card_id, tag FROM card_tags WHERE card_id IN ({vph}) ORDER BY card_id, tag",
            vis_batch_ids,
        ).fetchall():
            batch_tags.setdefault(tag_row["card_id"], []).append(tag_row["tag"])
        for row in batch_rows:
            cid = row["card_id"]
            raw_turns: list[RawTurn] | None = None
            raw_unavailable: str | None = None
            if include_raw:
                raw_turns, raw_unavailable = _resolve_raw_for_row(conn, view, row)
            out[cid] = _build_card_detail(
                view,
                row,
                batch_tags.get(cid, []),
                raw=raw_turns,
                raw_unavailable=raw_unavailable,
            )
    return out


def card(
    conn: sqlite3.Connection,
    view: View,
    card_id: str,
    *,
    include_raw: bool = False,
    raw_context_turns: int = 0,
) -> CardDetail | None:
    """Return one visible card, enforcing R1 visibility and R2 private/raw policy."""
    _require_view(view)
    row = conn.execute(
        """
        SELECT card_id, session_id, timestamp, room, headline, share, private,
               turn_start, turn_end, source
        FROM cards
        WHERE card_id = ?
        """,
        (card_id,),
    ).fetchone()
    if row is None or not policy.allows(view, Field.CARD_ROW, row):
        return None
    tags = [
        r["tag"]
        for r in conn.execute(
            "SELECT tag FROM card_tags WHERE card_id = ? ORDER BY tag",
            (card_id,),
        ).fetchall()
    ]
    raw_turns: list[RawTurn] | None = None
    raw_unavailable: str | None = None
    if include_raw:
        raw_turns, raw_unavailable = _resolve_raw_for_row(
            conn, view, row, raw_context_turns=raw_context_turns
        )
    return _build_card_detail(
        view, row, tags, raw=raw_turns, raw_unavailable=raw_unavailable
    )


def _tree_card_ids_for_anchor(
    conn: sqlite3.Connection, card_id: str
) -> list[str]:
    """Find card_ids connected to ``card_id`` through a shared canonical tree root."""
    rows = conn.execute(
        """
        WITH RECURSIVE anchors(node_id) AS (
            SELECT node_id FROM card_nodes WHERE card_id = ?
        ),
        up(node_id, parent_node_id) AS (
            SELECT n.node_id, n.parent_node_id
            FROM conversation_nodes n
            JOIN anchors a ON a.node_id = n.node_id
            UNION
            SELECT p.node_id, p.parent_node_id
            FROM conversation_nodes p
            JOIN up ON p.node_id = up.parent_node_id
        ),
        roots(node_id) AS (
            SELECT DISTINCT node_id FROM up WHERE parent_node_id IS NULL
        ),
        down(node_id) AS (
            SELECT node_id FROM roots
            UNION
            SELECT ch.node_id
            FROM conversation_nodes ch
            JOIN down d ON ch.parent_node_id = d.node_id
        )
        SELECT DISTINCT cn.card_id
        FROM card_nodes cn
        JOIN down d ON d.node_id = cn.node_id
        """,
        (card_id,),
    ).fetchall()
    return [r["card_id"] for r in rows]


def card_siblings(
    conn: sqlite3.Connection,
    view: View,
    card_id: str,
    *,
    direction: str = "around",
    limit: int | None = 12,
) -> list[CardDetail] | None:
    """Return R1-visible sibling cards in chronological order (session + tree root)."""
    _require_view(view)
    if direction not in {"around", "before"}:
        raise ValueError("direction must be 'around' or 'before'")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1 or None")

    base = card(conn, view, card_id)
    if base is None:
        return None

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    tree_ids = _tree_card_ids_for_anchor(conn, card_id)
    id_clause = ""
    extra_params: list[Any] = [base.session_id]
    if tree_ids:
        ph = ",".join("?" for _ in tree_ids)
        id_clause = f" OR c.card_id IN ({ph})"
        extra_params.extend(tree_ids)

    rows = conn.execute(
        f"""
        SELECT c.card_id
        FROM cards c
        WHERE (c.session_id = ?{id_clause})
          AND {vis_sql}
        ORDER BY COALESCE(c.turn_start, 0), c.timestamp, c.card_id
        """,
        [*extra_params, *vis_params],
    ).fetchall()

    details = _load_card_details(conn, view, [r["card_id"] for r in rows])
    ordered = [details[r["card_id"]] for r in rows if r["card_id"] in details]
    anchor_idx = next(
        (idx for idx, item in enumerate(ordered) if item.card_id == card_id),
        None,
    )
    if anchor_idx is None:
        return ordered[:limit] if limit is not None else ordered

    if direction == "before":
        preceding = ordered[:anchor_idx]
        return preceding[-limit:] if limit is not None else preceding

    if limit is None or len(ordered) <= limit:
        return ordered
    start = max(0, anchor_idx - limit // 2)
    end = min(len(ordered), start + limit)
    start = max(0, end - limit)
    return ordered[start:end]


def _resolve_trajectory_root(
    conn: sqlite3.Connection,
    ordered_hits: list[str],
    vis_sql: str,
    vis_params: list[Any],
) -> tuple[str, dict[str, set[str]], dict[str, set[str]]] | None:
    hit_rank = {cid: idx for idx, cid in enumerate(ordered_hits)}
    ph = ",".join("?" for _ in ordered_hits)
    hit_rows = conn.execute(
        f"""
        WITH RECURSIVE anc(origin_card_id, origin_node_id, node_id, parent_node_id) AS (
            SELECT c.card_id, cn.node_id, n.node_id, n.parent_node_id
            FROM cards c
            JOIN card_nodes cn ON cn.card_id = c.card_id
            JOIN conversation_nodes n ON n.node_id = cn.node_id
            WHERE c.card_id IN ({ph}) AND {vis_sql}
            UNION
            SELECT a.origin_card_id, a.origin_node_id, p.node_id, p.parent_node_id
            FROM conversation_nodes p
            JOIN anc a ON p.node_id = a.parent_node_id
        )
        SELECT origin_card_id, origin_node_id, MIN(node_id) AS root_id
        FROM anc
        WHERE parent_node_id IS NULL
        GROUP BY origin_card_id, origin_node_id
        """,
        [*ordered_hits, *vis_params],
    ).fetchall()
    if not hit_rows:
        return None

    hits_by_root: dict[str, set[str]] = {}
    nodes_by_root: dict[str, set[str]] = {}
    for r in hit_rows:
        root_id = r["root_id"]
        hits_by_root.setdefault(root_id, set()).add(r["origin_card_id"])
        nodes_by_root.setdefault(root_id, set()).add(r["origin_node_id"])

    chosen_root = min(
        hits_by_root,
        key=lambda rid: (
            -len(hits_by_root[rid]),
            min(hit_rank[cid] for cid in hits_by_root[rid]),
            rid,
        ),
    )
    return chosen_root, hits_by_root, nodes_by_root


def trajectory(
    conn: sqlite3.Connection, view: View, card_ids: Sequence[str]
) -> Trajectory | None:
    """Resolve hit ``card_ids`` via ``card_nodes`` into one minimal root-to-hit subtree."""
    _require_view(view)
    ordered_hits = list(dict.fromkeys(cid for cid in card_ids if cid))
    if not ordered_hits:
        return None
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    resolved = _resolve_trajectory_root(conn, ordered_hits, vis_sql, list(vis_params))
    if resolved is None:
        return None
    chosen_root, hits_by_root, nodes_by_root = resolved

    seed_nodes = sorted(nodes_by_root[chosen_root])
    seed_ph = ",".join("?" for _ in seed_nodes)
    subtree_nodes = conn.execute(
        f"""
        WITH RECURSIVE path(node_id, parent_node_id) AS (
            SELECT node_id, parent_node_id
            FROM conversation_nodes
            WHERE node_id IN ({seed_ph})
            UNION
            SELECT p.node_id, p.parent_node_id
            FROM conversation_nodes p
            JOIN path ON p.node_id = path.parent_node_id
        )
        SELECT n.node_id, n.parent_node_id, n.room, n.occurred_at, n.role, n.text
        FROM conversation_nodes n
        JOIN (SELECT DISTINCT node_id FROM path) sub ON sub.node_id = n.node_id
        ORDER BY COALESCE(n.occurred_at, ''), n.node_id
        """,
        seed_nodes,
    ).fetchall()
    if not subtree_nodes:
        return None

    sub_ids = [r["node_id"] for r in subtree_nodes]
    sub_ph = ",".join("?" for _ in sub_ids)
    cov_rows = conn.execute(
        f"""
        SELECT cn.node_id, c.card_id, c.turn_start, c.timestamp
        FROM card_nodes cn
        JOIN cards c ON c.card_id = cn.card_id
        WHERE cn.node_id IN ({sub_ph}) AND {vis_sql}
        ORDER BY COALESCE(c.turn_start, 0), c.timestamp, c.card_id
        """,
        [*sub_ids, *vis_params],
    ).fetchall()

    card_cache = _load_card_details(conn, view, [r["card_id"] for r in cov_rows])
    node_card_ids: dict[str, list[str]] = {}
    seen_cards_order: list[str] = []
    seen_cards_set: set[str] = set()
    for r in cov_rows:
        cid = r["card_id"]
        if cid not in card_cache:
            continue
        node_cards = node_card_ids.setdefault(r["node_id"], [])
        if cid not in node_cards:
            node_cards.append(cid)
        if cid not in seen_cards_set:
            seen_cards_set.add(cid)
            seen_cards_order.append(cid)

    traj_nodes = [
        TrajectoryNode(
            node_id=r["node_id"],
            parent_node_id=r["parent_node_id"],
            room=r["room"],
            occurred_at=r["occurred_at"],
            role=r["role"] or "",
            text=(r["text"] or "") if policy.allows(view, Field.RAW_NODES, r) else "",
            cards=[card_cache[cid] for cid in node_card_ids.get(r["node_id"], [])],
        )
        for r in subtree_nodes
    ]
    traj_cards = [card_cache[cid] for cid in seen_cards_order]
    matched_hits = [cid for cid in ordered_hits if cid in hits_by_root[chosen_root]]
    return Trajectory(
        root_node_id=chosen_root,
        hit_card_ids=matched_hits,
        tree_hit_count=len(matched_hits),
        cards=traj_cards,
        nodes=traj_nodes,
    )


def history_search(
    conn: sqlite3.Connection,
    view: View,
    query: str,
    *,
    limit: int = 10,
    rooms: Collection[str] | None = None,
) -> dict[str, Any]:
    """View-scoped full-history search delegated to ``history.search_history_contexts``."""
    _require_view(view)
    return history.search_history_contexts(
        conn, view, query=query, rooms=rooms, limit=limit
    )


def _load_salience(
    conn: sqlite3.Connection, card_ids: Sequence[str]
) -> dict[str, tuple[float, bool, int | None, str]]:
    """Batch-load (salience, is_key, pick_round, key_scope) per card_id."""
    unique_ids = list(dict.fromkeys(cid for cid in card_ids if cid))
    if not unique_ids:
        return {}
    out: dict[str, tuple[float, bool, int | None, str]] = {}
    for offset in range(0, len(unique_ids), _SQLITE_IN_CHUNK):
        batch = unique_ids[offset : offset + _SQLITE_IN_CHUNK]
        ph = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"SELECT card_id, salience, is_key, pick_round, key_scope FROM card_salience WHERE card_id IN ({ph})",
            batch,
        ).fetchall()
        for r in rows:
            out[r["card_id"]] = (
                float(r["salience"]),
                bool(r["is_key"]),
                r["pick_round"],
                r["key_scope"] or "share",
            )
    return out


def _effective_is_key(
    view: View,
    room: str | None,
    sal_info: tuple[float, bool, int | None, str] | None,
) -> bool:
    if sal_info is None or not sal_info[1]:
        return False
    if sal_info[3] == "private":
        return view.includes(room)
    return True


def _is_hidden_private_key(
    view: View,
    room: str | None,
    sal_info: tuple[float, bool, int | None, str] | None,
) -> bool:
    return bool(
        sal_info is not None
        and sal_info[1]
        and sal_info[3] == "private"
        and not view.includes(room)
    )


def _cluster_lineage(conn: sqlite3.Connection, cluster_id: str) -> list[dict[str, Any]]:
    """Return root-to-node path of {'cluster_id', 'level', 'summary'} for one cluster."""
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur: str | None = cluster_id
    while cur and cur not in seen:
        seen.add(cur)
        row = conn.execute(
            "SELECT cluster_id, level, parent_cluster_id, summary FROM clusters WHERE cluster_id = ?",
            (cur,),
        ).fetchone()
        if row is None:
            break
        chain.append(
            {
                "cluster_id": row["cluster_id"],
                "level": int(row["level"]),
                "summary": row["summary"] or "",
            }
        )
        cur = row["parent_cluster_id"]
    chain.reverse()
    return chain


def _primary_clusters_for_cards(
    conn: sqlite3.Connection, card_ids: Sequence[str]
) -> dict[str, str]:
    unique_ids = list(dict.fromkeys(cid for cid in card_ids if cid))
    if not unique_ids:
        return {}
    out: dict[str, str] = {}
    for offset in range(0, len(unique_ids), _SQLITE_IN_CHUNK):
        batch = unique_ids[offset : offset + _SQLITE_IN_CHUNK]
        ph = ",".join("?" for _ in batch)
        rows = conn.execute(
            f"""
            SELECT card_id, cluster_id
            FROM cluster_members
            WHERE role = 'primary' AND card_id IN ({ph})
            """,
            batch,
        ).fetchall()
        for r in rows:
            out[r["card_id"]] = r["cluster_id"]
    return out


def _cluster_summaries(
    conn: sqlite3.Connection, cluster_ids: Sequence[str]
) -> dict[str, str]:
    unique_ids = list(dict.fromkeys(cid for cid in cluster_ids if cid))
    if not unique_ids:
        return {}
    out: dict[str, str] = {}
    for offset in range(0, len(unique_ids), _SQLITE_IN_CHUNK):
        batch = unique_ids[offset : offset + _SQLITE_IN_CHUNK]
        ph = ",".join("?" for _ in batch)
        for r in conn.execute(
            f"SELECT cluster_id, summary FROM clusters WHERE cluster_id IN ({ph})",
            batch,
        ).fetchall():
            out[r["cluster_id"]] = r["summary"] or ""
    return out


def card_metadata(
    conn: sqlite3.Connection, view: View, card_id: str
) -> dict[str, Any]:
    """Return primary cluster lineage and salience info for one visible card."""
    _require_view(view)
    row = conn.execute(
        "SELECT room, share FROM cards WHERE card_id = ?",
        (card_id,),
    ).fetchone()
    if row is None or not policy.allows(view, Field.CARD_ROW, row):
        return {"cluster": None, "salience": None}
    cl_map = _primary_clusters_for_cards(conn, [card_id])
    cl_id = cl_map.get(card_id)
    cl_info = None
    if cl_id:
        sums = _cluster_summaries(conn, [cl_id])
        cl_info = {
            "cluster_id": cl_id,
            "summary": sums.get(cl_id, ""),
            "path": _cluster_lineage(conn, cl_id),
        }
    sal_map = _load_salience(conn, [card_id])
    sal_info = None
    if card_id in sal_map:
        sal, _raw_is_key, pick_round, _key_scope = sal_map[card_id]
        eff_key = _effective_is_key(view, row["room"], sal_map[card_id])
        sal_info = {
            "salience": round(sal, 2),
            "is_key": eff_key,
            "pick_round": pick_round if eff_key else None,
        }
    return {"cluster": cl_info, "salience": sal_info}
