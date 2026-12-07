"""Pure conversation-tree branch decomposition and Card material helpers (Phase 2).

Decomposes ``conversation_nodes`` directly into deterministic single-chain
Card branches without reading or writing legacy ``turns`` / ``messages`` /
``conversation_card_branches`` / ``conversation_node_branches`` tables.
"""
from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

import config
import policy
from config import Config, agent_name, user_name
from memory_types import Message


@dataclass(frozen=True)
class TreeRound:
    """One completed user-led logical round on a tree branch."""

    round_no: int
    nodes: tuple[dict[str, Any], ...]
    is_owned: bool
    occurred_at: str
    created_at: str


@dataclass(frozen=True)
class TreeBranch:
    """One deterministic linear Card branch derived from ``conversation_nodes``."""

    session_id: str
    source: str
    room: str
    anchor_node_id: str
    tip_node_id: str
    parent_session_id: str | None
    fork_node_id: str | None
    rounds: tuple[TreeRound, ...]
    owned_round_start: int | None
    owned_node_ids: frozenset[str] = frozenset()


def branch_id_for_anchor(anchor_node_id: str) -> str:
    """Return the deterministic Card branch ID for an anchor node."""
    return hashlib.sha256(f"card-branch|{anchor_node_id}".encode("utf-8")).hexdigest()[:32]


def _branch_owned_card_sessions(
    conn: sqlite3.Connection,
    source_rooms: list[tuple[str, str]],
) -> dict[str, set[str]]:
    if not source_rooms:
        return {}
    sources = sorted({src for src, _ in source_rooms})
    rooms = sorted({rm for _, rm in source_rooms})
    src_ph = ",".join("?" for _ in sources)
    room_sql, room_params = policy.room_filter_sql(rooms, "n")
    target_set = set(source_rooms)
    rows = conn.execute(
        f"""
        SELECT cn.node_id, c.session_id, n.source, n.room
        FROM card_nodes cn
        JOIN cards c ON c.card_id = cn.card_id
        JOIN conversation_nodes n ON n.node_id = cn.node_id
        WHERE n.source IN ({src_ph}) AND {room_sql}
        """,
        [*sources, *room_params],
    ).fetchall()
    out: dict[str, set[str]] = {}
    for row in rows:
        if (row["source"], row["room"]) in target_set:
            out.setdefault(row["node_id"], set()).add(row["session_id"])
    return out


def _subtree_has_card_session(
    start_id: str,
    branch_id: str,
    children: dict[str, list[str]],
    node_card_sessions: dict[str, set[str]],
) -> bool:
    stack = [start_id]
    seen: set[str] = set()
    while stack:
        nid = stack.pop()
        if nid in seen:
            continue
        seen.add(nid)
        if branch_id in node_card_sessions.get(nid, ()):
            return True
        stack.extend(children.get(nid, ()))
    return False


def _pair_rounds(
    path: list[dict[str, Any]],
    owner: dict[str, str],
    branch_id: str,
) -> tuple[tuple[TreeRound, ...], int | None]:
    """Pair completed (user -> 1+ assistant) rounds along root-to-tip path."""
    grouped: list[list[dict[str, Any]]] = []
    pending_user: dict[str, Any] | None = None
    for node in path:
        if node["kind"] != "message":
            continue
        if node["role"] == "user":
            pending_user = node
        elif node["role"] == "assistant" and pending_user is not None:
            if not grouped or grouped[-1][0]["node_id"] != pending_user["node_id"]:
                grouped.append([pending_user, node])
            else:
                grouped[-1].append(node)

    rounds: list[TreeRound] = []
    owned_round_start: int | None = None
    for round_no, group in enumerate(grouped, start=1):
        is_owned = any(owner.get(nd["node_id"]) == branch_id for nd in group)
        if is_owned and owned_round_start is None:
            owned_round_start = round_no
        occurred_at = max((nd["occurred_at"] or "") for nd in group)
        created_at = max((nd["created_at"] or "") for nd in group)
        rounds.append(
            TreeRound(
                round_no=round_no,
                nodes=tuple(group),
                is_owned=is_owned,
                occurred_at=occurred_at,
                created_at=created_at,
            )
        )
    return tuple(rounds), owned_round_start


def decompose_forest(
    conn: sqlite3.Connection,
    *,
    source_rooms: Collection[tuple[str, str]] | None = None,
) -> dict[str, TreeBranch]:
    """Decompose ``conversation_nodes`` into deterministic ``TreeBranch`` objects."""
    if source_rooms is None:
        pairs = [
            (r["source"], r["room"])
            for r in conn.execute(
                "SELECT DISTINCT source, room FROM conversation_nodes ORDER BY source, room"
            ).fetchall()
        ]
    else:
        pairs = sorted({(src, rm) for src, rm in source_rooms})
    if not pairs:
        return {}

    sources = sorted({src for src, _ in pairs})
    rooms = sorted({rm for _, rm in pairs})
    src_ph = ",".join("?" for _ in sources)
    room_sql, room_params = policy.room_filter_sql(rooms)
    target_set = set(pairs)
    rows = [
        row
        for row in conn.execute(
            f"""
            SELECT node_id, source, room, native_node_id, parent_node_id,
                   occurred_at, kind, role, text, model, created_at
            FROM conversation_nodes
            WHERE source IN ({src_ph}) AND {room_sql}
            """,
            [*sources, *room_params],
        ).fetchall()
        if (row["source"], row["room"]) in target_set
    ]
    if not rows:
        return {}

    node_card_sessions = _branch_owned_card_sessions(conn, pairs)
    anchor_overrides: dict[str, str] = {}
    has_legacy_branches = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_card_branches'"
    ).fetchone() is not None
    if has_legacy_branches:
        for row in conn.execute(
            "SELECT anchor_node_id, session_id FROM conversation_card_branches"
        ).fetchall():
            anchor_overrides[row["anchor_node_id"]] = row["session_id"]

    # Group strictly by (source, room) forest.
    by_forest: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for row in rows:
        key = (row["source"], row["room"])
        by_forest.setdefault(key, {})[row["node_id"]] = dict(row)

    branches: dict[str, TreeBranch] = {}
    for (source, room), by_id in by_forest.items():
        children: dict[str, list[str]] = {}
        roots: list[str] = []
        for nid, nd in by_id.items():
            parent_id = nd["parent_node_id"]
            if parent_id and parent_id in by_id:
                children.setdefault(parent_id, []).append(nid)
            else:
                roots.append(nid)

        roots.sort(key=lambda nid: (by_id[nid]["occurred_at"] or "", nid))
        owner: dict[str, str] = {}
        meta: dict[str, tuple[str, str | None, str | None]] = {}
        queue: list[str] = []
        for root_id in roots:
            bid = anchor_overrides.get(root_id) or branch_id_for_anchor(root_id)
            owner[root_id] = bid
            meta[bid] = (root_id, None, None)
            queue.append(root_id)

        idx = 0
        while idx < len(queue):
            nid = queue[idx]
            idx += 1
            bid = owner[nid]
            kids = sorted(
                children.get(nid, ()),
                key=lambda k: (by_id[k]["occurred_at"] or "", k),
            )
            if not kids:
                continue
            continuing_idx = 0
            if len(kids) > 1:
                for ki, kid in enumerate(kids):
                    if _subtree_has_card_session(kid, bid, children, node_card_sessions):
                        continuing_idx = ki
                        break
            for ki, kid in enumerate(kids):
                if ki == continuing_idx:
                    owner[kid] = bid
                else:
                    child_bid = anchor_overrides.get(kid) or branch_id_for_anchor(kid)
                    owner[kid] = child_bid
                    meta[child_bid] = (kid, bid, nid)
                queue.append(kid)

        owned_by_branch: dict[str, list[str]] = {}
        for nid, bid in owner.items():
            owned_by_branch.setdefault(bid, []).append(nid)

        for bid, owned_nids in owned_by_branch.items():
            owned_set = set(owned_nids)
            tips = [
                nid for nid in owned_nids
                if not any(ch in owned_set for ch in children.get(nid, ()))
            ]
            if not tips:
                continue
            tips.sort(key=lambda nid: (by_id[nid]["occurred_at"] or "", nid))
            tip_id = tips[-1]

            path: list[dict[str, Any]] = []
            cur: str | None = tip_id
            seen: set[str] = set()
            while cur and cur in by_id and cur not in seen:
                seen.add(cur)
                path.append(by_id[cur])
                cur = by_id[cur]["parent_node_id"]
            path.reverse()

            rounds, owned_round_start = _pair_rounds(path, owner, bid)
            anchor_id, parent_bid, fork_node_id = meta[bid]
            branches[bid] = TreeBranch(
                session_id=bid,
                source=source,
                room=room,
                anchor_node_id=anchor_id,
                tip_node_id=tip_id,
                parent_session_id=parent_bid,
                fork_node_id=fork_node_id,
                rounds=rounds,
                owned_round_start=owned_round_start,
                owned_node_ids=frozenset(owned_nids),
            )
    return branches


def resolve_tree_branch(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    source: str | None = None,
    room: str | None = None,
    branches_by_id: dict[str, TreeBranch] | None = None,
) -> tuple[TreeBranch | None, dict[str, TreeBranch]]:
    """Locate one ``TreeBranch`` by ``session_id`` with a scoped forest lookup when possible."""
    if branches_by_id is not None:
        return branches_by_id.get(session_id), branches_by_id

    scoped_pairs: set[tuple[str, str]] = set()
    if source and room:
        scoped_pairs.add((source, room))
    for row in conn.execute(
        "SELECT DISTINCT source, room FROM cards WHERE session_id = ? AND source IS NOT NULL",
        (session_id,),
    ).fetchall():
        scoped_pairs.add((row["source"], row["room"]))

    has_legacy_branches = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_card_branches'"
    ).fetchone() is not None
    if has_legacy_branches:
        row = conn.execute(
            "SELECT source, room FROM conversation_card_branches WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is not None:
            scoped_pairs.add((row["source"], row["room"]))

    branches: dict[str, TreeBranch] = {}
    if scoped_pairs:
        branches = decompose_forest(conn, source_rooms=scoped_pairs)
        if session_id in branches:
            return branches[session_id], branches

    if room:
        room_sql, room_params = policy.room_filter_sql([room])
        room_pairs = {
            (row["source"], row["room"])
            for row in conn.execute(
                f"SELECT DISTINCT source, room FROM conversation_nodes WHERE {room_sql}",
                room_params,
            ).fetchall()
        }
        remaining_pairs = room_pairs - scoped_pairs
        if remaining_pairs:
            room_branches = decompose_forest(conn, source_rooms=remaining_pairs)
            if session_id in room_branches:
                return room_branches[session_id], room_branches
            return None, room_branches
        return None, branches if scoped_pairs else {}

    all_branches = decompose_forest(conn)
    return all_branches.get(session_id), all_branches


def branch_node_owner_map(
    conn: sqlite3.Connection,
    *,
    source: str,
    room: str,
) -> dict[str, str]:
    """Return ``node_id -> branch_session_id`` for one ``(source, room)`` forest."""
    branches = decompose_forest(conn, source_rooms=[(source, room)])
    owner: dict[str, str] = {}
    for branch in branches.values():
        for nid in branch.owned_node_ids:
            owner[nid] = branch.session_id
    return owner


def branch_uncovered_rounds(
    conn: sqlite3.Connection, branch: TreeBranch
) -> list[TreeRound]:
    """Return owned rounds at or after the tail Card boundary lacking ``card_nodes`` coverage."""
    own_cards = conn.execute(
        "SELECT turn_start, turn_end FROM cards WHERE session_id = ?",
        (branch.session_id,),
    ).fetchall()
    max_covered_round = max(
        (c["turn_end"] or c["turn_start"] or 0 for c in own_cards),
        default=0,
    )
    covered_nodes = {
        row[0]
        for row in conn.execute(
            """
            SELECT DISTINCT cn.node_id
            FROM card_nodes cn
            JOIN cards c ON c.card_id = cn.card_id
            WHERE c.session_id = ?
            """,
            (branch.session_id,),
        ).fetchall()
    }
    return [
        rnd
        for rnd in branch.rounds
        if rnd.is_owned
        and rnd.round_no >= max_covered_round
        and any(nd["node_id"] not in covered_nodes for nd in rnd.nodes)
    ]


def effective_tree_cards(
    conn: sqlite3.Connection,
    branch: TreeBranch,
    own_cards: list[sqlite3.Row],
    branches_by_id: dict[str, TreeBranch],
) -> list[sqlite3.Row]:
    """Collect read-only ancestor context cards before this branch's first owned round."""
    if not branch.parent_session_id:
        return list(own_cards)

    ancestors: list[TreeBranch] = []
    cur_id: str | None = branch.parent_session_id
    seen: set[str] = {branch.session_id}
    while cur_id and cur_id not in seen:
        seen.add(cur_id)
        parent = branches_by_id.get(cur_id)
        if parent is None:
            break
        ancestors.append(parent)
        cur_id = parent.parent_session_id
    ancestors.reverse()

    fork_round = max(0, (branch.owned_round_start or 1) - 1)
    ancestor_cards: list[sqlite3.Row] = []
    seen_card_ids: set[str] = set()
    for anc in ancestors:
        rows = conn.execute(
            """
            SELECT * FROM cards
            WHERE session_id = ? AND (turn_start IS NULL OR turn_start <= ?)
            ORDER BY turn_start
            """,
            (anc.session_id, fork_round),
        ).fetchall()
        for row in rows:
            if row["card_id"] not in seen_card_ids:
                seen_card_ids.add(row["card_id"])
                ancestor_cards.append(row)

    if own_cards:
        first_own_start = own_cards[0]["turn_start"] or branch.owned_round_start or 1
        ancestor_cards = [
            row
            for row in ancestor_cards
            if (row["turn_end"] or 0) <= first_own_start
        ]

    return [*ancestor_cards, *own_cards]


def branch_messages_from_round(branch: TreeBranch, start_round: int) -> list[Message]:
    """Materialize ``Message`` objects on ``branch`` from ``start_round`` onward."""
    u_name, a_name = user_name(), agent_name()
    messages: list[Message] = []
    seq = 0
    line_no = 0
    for rnd in branch.rounds:
        if rnd.round_no < start_round:
            continue
        for msg_seq, nd in enumerate(rnd.nodes, start=1):
            seq += 1
            line_no += 1
            role = nd["role"] or "assistant"
            side = "L" if role == "user" else "C"
            messages.append(
                Message(
                    role=role,
                    speaker=u_name if role == "user" else a_name,
                    text=nd["text"] or "",
                    timestamp=nd["occurred_at"] or "",
                    session_id=branch.session_id,
                    seq=seq,
                    round=rnd.round_no,
                    label=f"{rnd.round_no:02d}{side}",
                    source_file="",
                    source=nd["source"] or branch.source,
                    source_uuid=nd["node_id"],
                    parent_uuid=nd["parent_node_id"] or "",
                    message_seq=msg_seq,
                    line_no=line_no,
                    has_image=0,
                    image_count=0,
                    model=nd["model"] or "",
                    room=branch.room,
                )
            )
    return messages


def branch_node_ids_for_range(
    branch: TreeBranch,
    start_round: int | None,
    end_round: int | None,
) -> list[str]:
    """Return ordered unique canonical node IDs within ``[start_round, end_round]``."""
    if start_round is None:
        return []
    hi = end_round if end_round is not None else start_round
    seen: set[str] = set()
    out: list[str] = []
    for rnd in branch.rounds:
        if start_round <= rnd.round_no <= hi:
            for nd in rnd.nodes:
                nid = nd["node_id"]
                if nid not in seen:
                    seen.add(nid)
                    out.append(nid)
    return out


def eligible_source_rooms(
    conn: sqlite3.Connection, *, cfg: Config | None = None
) -> list[tuple[str, str]]:
    """Return ``(source, room)`` pairs in ``conversation_nodes`` allowed to generate cards."""
    active_cfg = cfg or config.load()
    rows = conn.execute(
        "SELECT DISTINCT source, room FROM conversation_nodes ORDER BY source, room"
    ).fetchall()
    out: list[tuple[str, str]] = []
    for row in rows:
        src_cfg = active_cfg.source_for(row["source"], row["room"])
        if src_cfg is not None and not src_cfg.cards:
            continue
        out.append((row["source"], row["room"]))
    return out


def tree_session_ids(
    conn: sqlite3.Connection, *, cfg: Config | None = None
) -> list[str]:
    """Return native tree branch IDs eligible for card processing."""
    active_cfg = cfg or config.load()
    pairs = eligible_source_rooms(conn, cfg=active_cfg)
    branches = decompose_forest(conn, source_rooms=pairs)
    return sorted(
        sid
        for sid, branch in branches.items()
        if any(rnd.is_owned for rnd in branch.rounds)
    )
