"""Card material helpers for conversation-tree branches (Phase 2).

Pure tree decomposition and ownership queries now live in ``tree_topology``
(``INFRA_CORE``). This module re-exports them for backward compatibility and
provides card-generation material helpers (``effective_tree_cards``,
``branch_messages_from_round``, ``branch_node_ids_for_range``).
"""
from __future__ import annotations

import sqlite3

from config import agent_name, user_name
from memory_types import Message
from tree_topology import (  # noqa: F401
    TreeBranch,
    TreeRound,
    _branch_owned_card_sessions,
    _pair_rounds,
    _subtree_has_card_session,
    branch_id_for_anchor,
    branch_node_owner_map,
    branch_uncovered_rounds,
    decompose_forest,
    eligible_source_rooms,
    resolve_tree_branch,
    tree_session_ids,
)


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
