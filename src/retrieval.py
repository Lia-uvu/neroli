"""Unified view-first retrieval facade for Neroli.

Every library function in this module takes ``view: policy.View`` explicitly as
its second argument (right after ``conn``), enforces all visibility rules via
``policy``, and treats all Card sources as a single canonical pool linked to
``conversation_nodes`` via ``card_nodes``.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import sqlite3
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import config
import history
import policy
from db import DB, _jieba_query_exprs, _quote_fts, connect
from policy import Field, View, parse_view
from timefmt import format_local_timestamp

_NONASCII_GAP = re.compile(r"(?<=[^\x00-\x7f])\s+(?=[^\x00-\x7f])")


def _require_view(view: Any) -> View:
    if not isinstance(view, View):
        raise TypeError(f"view must be policy.View, got {type(view).__name__}")
    return view


def _until_bound(until: str | None) -> str | None:
    """Extend date-only bounds to end-of-day so single-day ranges stay inclusive."""
    if until and len(until) <= 10:
        return until + "T23:59:59Z"
    return until


def _clean_snip(snip: str) -> str:
    """Strip jieba token whitespace between adjacent CJK characters."""
    return _NONASCII_GAP.sub("", snip).strip()


# ── Domain types ─────────────────────────────────────────────────────────────

@dataclass
class Community:
    cluster_id: str
    summary: str
    level: int
    is_leaf: bool
    size: int
    t_start: str | None
    t_end: str | None


@dataclass
class RawTurn:
    round: int | None
    speaker: str
    timestamp: str | None
    text: str
    node_id: str | None = None

    @property
    def local_time(self) -> str:
        return format_local_timestamp(self.timestamp)


TurnRow = RawTurn


@dataclass
class CardHit:
    card_id: str
    timestamp: str | None
    headline: str
    room: str
    why: str = ""
    score: float = 0.0
    matched_via: str = ""

    @property
    def local_time(self) -> str:
        return format_local_timestamp(self.timestamp)


CardRef = CardHit


@dataclass
class SearchDiagnostics:
    """Observable route counts for one keyword/hybrid search."""

    query_terms: list[str] | None = None
    exact_and_count: int = 0
    or_fallback_count: int = 0
    tag_fallback_count: int = 0


@dataclass
class CardDetail:
    card_id: str
    session_id: str
    timestamp: str | None
    room: str
    headline: str
    share: str
    private: str
    tags: list[str]
    turn_start: int | None = None
    turn_end: int | None = None
    source: str = "legacy"
    raw: list[RawTurn] | None = None
    raw_unavailable: str | None = None

    @property
    def local_time(self) -> str:
        return format_local_timestamp(self.timestamp)


@dataclass
class TrajectoryNode:
    node_id: str
    parent_node_id: str | None
    room: str
    occurred_at: str | None
    role: str
    text: str
    cards: list[CardDetail] = field(default_factory=list)


@dataclass
class Trajectory:
    """Minimal root-to-hit subtree unified across all canonical Card sources."""

    root_node_id: str
    hit_card_ids: list[str]
    tree_hit_count: int
    cards: list[CardDetail]
    nodes: list[TrajectoryNode] = field(default_factory=list)


@dataclass(frozen=True)
class SearchOpts:
    limit: int = 15
    since: str | None = None
    until: str | None = None
    rooms: Collection[str] | None = None
    diagnostics: SearchDiagnostics | None = None


# ── Communities & timeline ───────────────────────────────────────────────────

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


# ── Single card & raw transcript nodes ───────────────────────────────────────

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

    # Transitional fallback strictly for the rare ancient legacy cards with 0 card_nodes rows.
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


_SQLITE_IN_CHUNK = 500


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


def _load_card_details(
    conn: sqlite3.Connection,
    view: View,
    card_ids: Sequence[str],
) -> dict[str, CardDetail]:
    """Batch-load visible CardDetail summaries (without raw turns), honoring R1/R2."""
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
            out[cid] = _build_card_detail(view, row, batch_tags.get(cid, []))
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
        if policy.allows(view, Field.RAW_NODES, row):
            raw_turns = _load_raw_nodes(
                conn, row, raw_context_turns=max(0, raw_context_turns)
            )
        else:
            raw_unavailable = (
                f"card {card_id!r} belongs to room {row['room']!r}; "
                f"switch viewer to {row['room']!r} or '*' to inspect raw turns"
            )
    return _build_card_detail(
        view, row, tags, raw=raw_turns, raw_unavailable=raw_unavailable
    )


# ── Retrievers & ranking ─────────────────────────────────────────────────────

def _time_filters(
    since: str | None, until: str | None, alias: str = "c"
) -> tuple[list[str], list[Any]]:
    pfx = f"{alias}." if alias else ""
    clauses: list[str] = []
    params: list[Any] = []
    if since:
        clauses.append(f"{pfx}timestamp >= ?")
        params.append(since)
    if until:
        clauses.append(f"{pfx}timestamp <= ?")
        params.append(_until_bound(until))
    return clauses, params


def _fts_retriever(
    conn: sqlite3.Connection, view: View, query: str, opts: SearchOpts
) -> list[CardHit]:
    exprs, flat_tokens = _jieba_query_exprs(query)
    if opts.diagnostics is not None:
        opts.diagnostics.query_terms = list(dict.fromkeys(flat_tokens))
    if not exprs:
        return []
    and_expr = " AND ".join(exprs)
    or_expr = " OR ".join(f"{_quote_fts(t)}*" for t in flat_tokens)

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    priv_sql, priv_params = policy.where(view, Field.PRIVATE, "c")
    rm_sql, rm_params = policy.room_filter_sql(opts.rooms, "c")
    t_clauses, t_params = _time_filters(opts.since, opts.until, "c")

    def _run_fts(match_expr: str, scope_sql: str, scope_params: list[Any]) -> list[sqlite3.Row]:
        clauses = ["cards_fts MATCH ?", scope_sql, rm_sql, *t_clauses]
        params = [match_expr, *scope_params, *rm_params, *t_params, opts.limit]
        return conn.execute(
            f"""
            SELECT c.card_id, c.timestamp, c.headline, c.room, bm25(cards_fts) AS rank,
                   snippet(cards_fts, -1, '【', '】', '…', 8) AS snip
            FROM cards_fts f
            JOIN cards c ON c.card_id = f.card_id
            WHERE {' AND '.join(clauses)}
            ORDER BY rank
            LIMIT ?
            """,
            params,
        ).fetchall()

    def _both_routes(expr: str) -> list[sqlite3.Row]:
        rows = _run_fts(f"{{headline share}} : ({expr})", vis_sql, list(vis_params))
        rows += _run_fts(f"{{private}} : ({expr})", priv_sql, list(priv_params))
        return rows

    def _dedupe_rows(rows: list[sqlite3.Row], seen: set[str]) -> list[sqlite3.Row]:
        best: dict[str, tuple[float, sqlite3.Row]] = {}
        for r in rows:
            cid = r["card_id"]
            if cid in seen:
                continue
            prev = best.get(cid)
            if prev is None or r["rank"] < prev[0]:
                best[cid] = (r["rank"], r)
        return [r for _, r in sorted(best.values(), key=lambda t: t[0])]

    exact_rows = _dedupe_rows(_both_routes(and_expr), set())[: opts.limit]
    if opts.diagnostics is not None:
        opts.diagnostics.exact_and_count = len(exact_rows)

    seen_ids = {r["card_id"] for r in exact_rows}
    or_rows: list[sqlite3.Row] = []
    if len(exact_rows) < opts.limit and flat_tokens:
        or_rows = _dedupe_rows(_both_routes(or_expr), seen_ids)[
            : opts.limit - len(exact_rows)
        ]
        if opts.diagnostics is not None:
            opts.diagnostics.or_fallback_count = len(or_rows)

    out: list[CardHit] = []
    for base_score, batch in ((200.0, exact_rows), (100.0, or_rows)):
        for idx, r in enumerate(batch):
            snip = _clean_snip(r["snip"] or "")
            if snip.replace("【", "").replace("】", "").strip("…") in (r["headline"] or ""):
                snip = ""
            out.append(
                CardHit(
                    card_id=r["card_id"],
                    timestamp=r["timestamp"],
                    headline=r["headline"],
                    room=r["room"],
                    why=snip,
                    score=base_score - idx * 0.01,
                    matched_via="fts",
                )
            )
    return out


def _tag_retriever(
    conn: sqlite3.Connection, view: View, query: str, opts: SearchOpts
) -> list[CardHit]:
    _, flat_tokens = _jieba_query_exprs(query)
    terms = {query.strip()} | {t for t in flat_tokens if len(t) >= 2}
    terms.discard("")
    if not terms:
        return []
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(opts.rooms, "c")
    t_clauses, t_params = _time_filters(opts.since, opts.until, "c")
    tag_like = " OR ".join("t.tag LIKE ?" for _ in terms)
    clauses = [f"({tag_like})", vis_sql, rm_sql, *t_clauses]
    params = [*[f"%{t}%" for t in sorted(terms)], *vis_params, *rm_params, *t_params, opts.limit * 2]
    rows = conn.execute(
        f"""
        SELECT c.card_id, c.timestamp, c.headline, c.room,
               group_concat(t.tag, '、') AS hit_tags
        FROM card_tags t
        JOIN cards c ON c.card_id = t.card_id
        WHERE {' AND '.join(clauses)}
        GROUP BY c.card_id
        ORDER BY c.timestamp DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [
        CardHit(
            card_id=r["card_id"],
            timestamp=r["timestamp"],
            headline=r["headline"],
            room=r["room"],
            why=f"tag: {r['hit_tags']}",
            score=10.0 - idx * 0.01,
            matched_via="tag",
        )
        for idx, r in enumerate(rows)
    ]


def _semantic_retriever(
    conn: sqlite3.Connection, view: View, query: str, opts: SearchOpts
) -> list[CardHit]:
    from embedding import _cache_key, card_text, cosine, get_embedding

    emb = config.load_settings().get("embedding", {})
    backend = emb.get("backend", "api")
    model = emb.get("model") or ("nomic-embed-text" if backend == "ollama" else "BAAI/bge-m3")
    qvec = get_embedding(query.strip(), backend=backend, model=model)

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(opts.rooms, "c")
    t_clauses, t_params = _time_filters(opts.since, opts.until, "c")
    clauses = [vis_sql, rm_sql, *t_clauses]
    params = [*vis_params, *rm_params, *t_params]
    rows = conn.execute(
        f"""
        SELECT c.card_id, c.timestamp, c.headline, c.share, c.private, c.room
        FROM cards c
        WHERE {' AND '.join(clauses)}
        """,
        params,
    ).fetchall()

    scored: list[tuple[float, sqlite3.Row]] = []
    for c in rows:
        if policy.allows(view, Field.FULL_VECTOR, c):
            text = card_text(c)
        else:
            text = "\n".join(p for p in (c["headline"] or "", c["share"] or "") if p).strip()
        if not text:
            continue
        ck = _cache_key(backend, model, text)
        if not ck.exists():
            continue
        sim = cosine(qvec, json.loads(ck.read_text(encoding="utf-8")))
        scored.append((sim, c))
    scored.sort(key=lambda item: -item[0])
    return [
        CardHit(
            card_id=c["card_id"],
            timestamp=c["timestamp"],
            headline=c["headline"],
            room=c["room"],
            why=f"语义相似 {sim:.2f}",
            score=float(sim),
            matched_via="semantic",
        )
        for sim, c in scored[: opts.limit]
    ]


RETRIEVERS: dict[str, Callable[[sqlite3.Connection, View, str, SearchOpts], list[CardHit]]] = {
    "fts": _fts_retriever,
    "tag": _tag_retriever,
    "semantic": _semantic_retriever,
}


def _merge_and_rank(
    batches: Sequence[list[CardHit]],
    limit: int,
    *,
    diagnostics: SearchDiagnostics | None = None,
) -> list[CardHit]:
    seen: set[str] = set()
    merged: list[CardHit] = []
    tag_added = 0
    for batch in batches:
        for hit in batch:
            if hit.card_id in seen:
                continue
            seen.add(hit.card_id)
            merged.append(hit)
            if hit.matched_via == "tag":
                tag_added += 1
            if len(merged) >= limit:
                break
        if len(merged) >= limit:
            break
    if diagnostics is not None:
        diagnostics.tag_fallback_count = tag_added
    return merged[:limit]


def search(
    conn: sqlite3.Connection,
    view: View,
    query: str,
    *,
    mode: str = "keyword",
    limit: int = 15,
    since: str | None = None,
    until: str | None = None,
    rooms: Collection[str] | None = None,
    diagnostics: SearchDiagnostics | None = None,
) -> list[CardHit]:
    """Search visible cards across the unified canonical pool using ``mode``."""
    _require_view(view)
    if mode not in {"keyword", "semantic", "auto"}:
        raise ValueError(f"unknown search mode: {mode!r}")
    opts = SearchOpts(
        limit=limit,
        since=since,
        until=until,
        rooms=rooms,
        diagnostics=diagnostics,
    )
    if mode == "semantic":
        return RETRIEVERS["semantic"](conn, view, query, opts)

    batches = [RETRIEVERS["fts"](conn, view, query, opts)]
    if len(batches[0]) < limit:
        batches.append(RETRIEVERS["tag"](conn, view, query, opts))
    merged = _merge_and_rank(batches, limit, diagnostics=diagnostics)
    if mode == "auto" and len(merged) < limit:
        try:
            sem_hits = RETRIEVERS["semantic"](conn, view, query, opts)
        except Exception:  # noqa: BLE001 -- auto mode degrades gracefully without embeddings
            sem_hits = []
        if sem_hits:
            merged = _merge_and_rank([merged, sem_hits], limit, diagnostics=diagnostics)
    return merged


# ── Siblings, trajectory, browse, history ────────────────────────────────────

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


def trajectory(
    conn: sqlite3.Connection, view: View, card_ids: Sequence[str]
) -> Trajectory | None:
    """Resolve hit ``card_ids`` via ``card_nodes`` into one minimal root-to-hit subtree."""
    _require_view(view)
    ordered_hits = list(dict.fromkeys(cid for cid in card_ids if cid))
    if not ordered_hits:
        return None
    hit_rank = {cid: idx for idx, cid in enumerate(ordered_hits)}
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    ph = ",".join("?" for _ in ordered_hits)

    # Map hit cards -> their canonical tree nodes & roots via one recursive CTE.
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


def wander(
    conn: sqlite3.Connection,
    view: View,
    *,
    limit: int = 3,
    seed: int | None = None,
) -> list[CardHit]:
    """Sample older (>7d) visible cards biased toward least-accessed items."""
    _require_view(view)
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    if seed is None:
        rows = conn.execute(
            f"""
            SELECT c.card_id, c.timestamp, c.headline, c.room,
                   COALESCE(a.n, 0) AS n_access
            FROM cards c
            LEFT JOIN (
                SELECT card_id, COUNT(*) AS n FROM card_access GROUP BY card_id
            ) a ON a.card_id = c.card_id
            WHERE {vis_sql} AND c.timestamp < datetime('now', '-7 days')
            ORDER BY n_access ASC, RANDOM()
            LIMIT ?
            """,
            [*vis_params, limit],
        ).fetchall()
    else:
        candidates = conn.execute(
            f"""
            SELECT c.card_id, c.timestamp, c.headline, c.room,
                   COALESCE(a.n, 0) AS n_access
            FROM cards c
            LEFT JOIN (
                SELECT card_id, COUNT(*) AS n FROM card_access GROUP BY card_id
            ) a ON a.card_id = c.card_id
            WHERE {vis_sql} AND c.timestamp < datetime('now', '-7 days')
            ORDER BY n_access ASC, c.card_id ASC
            """,
            vis_params,
        ).fetchall()
        rng = random.Random(seed)
        by_access: dict[int, list[sqlite3.Row]] = {}
        for row in candidates:
            by_access.setdefault(int(row["n_access"]), []).append(row)
        rows = []
        for access_count in sorted(by_access):
            bucket = by_access[access_count]
            rng.shuffle(bucket)
            rows.extend(bucket)
            if len(rows) >= limit:
                break
        rows = rows[:limit]

    return [
        CardHit(
            card_id=r["card_id"],
            timestamp=r["timestamp"],
            headline=r["headline"],
            room=r["room"],
            why="还没翻过" if r["n_access"] == 0 else f"翻过 {r['n_access']} 次",
        )
        for r in rows
    ]


def recent(
    conn: sqlite3.Connection,
    view: View,
    *,
    since: str | None = None,
    until: str | None = None,
    hours: float | None = None,
    limit: int = 40,
    rooms: Collection[str] | None = None,
) -> list[CardHit]:
    """List visible cards newest-first within an optional time window / room filter."""
    _require_view(view)
    if hours is not None and since is None:
        since = (
            dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)
        ).isoformat().replace("+00:00", "Z")
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "cards")
    rm_sql, rm_params = policy.room_filter_sql(rooms, "cards")
    t_clauses, t_params = _time_filters(since, until, alias="")
    clauses = [vis_sql, rm_sql, *t_clauses]
    params = [*vis_params, *rm_params, *t_params, limit]
    rows = conn.execute(
        f"""
        SELECT card_id, timestamp, headline, room
        FROM cards
        WHERE {' AND '.join(clauses)}
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [CardHit(r["card_id"], r["timestamp"], r["headline"], r["room"]) for r in rows]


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


# ── CLI formatting & entrypoint ──────────────────────────────────────────────

def _print_communities(rows: Sequence[Community]) -> None:
    for c in rows:
        rng = f"{format_local_timestamp(c.t_start)[:10]}~{format_local_timestamp(c.t_end)[:10]}"
        kind = "叶" if c.is_leaf else "社区"
        print(f"📁 [{c.cluster_id}] {c.size:>3}卡 {rng} ({kind})  {c.summary[:44]}")


def _print_cards(rows: Sequence[CardHit | CardDetail]) -> None:
    for r in rows:
        print(f"📄 {r.card_id}  {r.local_time}  [{r.room}] {r.headline}")
        if why := getattr(r, "why", ""):
            print(f"    ⌙ {why}")


def _log_access(
    conn: sqlite3.Connection, card_id: str, viewer_label: str, *, readonly: bool
) -> None:
    if readonly or os.environ.get("RECALL_NO_LOG") == "1":
        return
    conn.execute(
        "INSERT INTO card_access (card_id, viewer, source, ts) VALUES (?, ?, 'search', ?)",
        (card_id, viewer_label, dt.datetime.now(dt.UTC).isoformat()),
    )
    conn.commit()


def _print_card_detail(d: CardDetail, *, show_raw: bool) -> None:
    print(f"== {d.card_id} ==  {d.local_time}  [{d.room}]")
    print(f"headline: {d.headline}")
    if d.share:
        print(f"\nshare: {d.share}")
    if d.private:
        print(f"\nprivate: {d.private}")
    print(f"\ntags: {' / '.join(d.tags) or '—'}")
    if show_raw:
        if d.raw is None:
            print(f"\n（原文仅同房间可见：{d.raw_unavailable or '请切换视角'}）")
        elif not d.raw:
            print("\n（原文未入库）")
        else:
            print(f"\n── 原文（{len(d.raw)} 条）──")
            for t in d.raw:
                print(f"\n[{t.speaker}] {t.local_time}")
                print(t.text)
    elif d.turn_start is not None:
        print(f"原文: 加 --raw 展开（R{d.turn_start}–R{d.turn_end}）")


def _expand_and_print(
    conn: sqlite3.Connection,
    view: View,
    items: Sequence[CardHit | CardDetail],
    *,
    readonly: bool,
) -> None:
    """Batch-fetch missing card details, log access, and print each expanded card."""
    if not items:
        return
    missing_ids = [item.card_id for item in items if not isinstance(item, CardDetail)]
    fetched = _load_card_details(conn, view, missing_ids) if missing_ids else {}
    for item in items:
        detail = item if isinstance(item, CardDetail) else fetched.get(item.card_id)
        if detail is None:
            continue
        _log_access(conn, detail.card_id, view.label(), readonly=readonly)
        print()
        _print_card_detail(detail, show_raw=False)


def _open_cli_db(db_path: Path, *, readonly: bool) -> sqlite3.Connection:
    if readonly:
        resolved = db_path.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"database does not exist: {resolved}")
        uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    return connect(db_path)


def _parse_rooms_arg(raw_rooms: list[str] | None) -> list[str] | None:
    if not raw_rooms:
        return None
    out: list[str] = []
    for item in raw_rooms:
        for part in item.split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out or None


def _main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="recall 统一检索 CLI（view-first）")
    ap.add_argument("query", nargs="?", help="关键词或语义查询")
    ap.add_argument(
        "--viewer",
        default=os.environ.get("NEROLI_VIEWER"),
        help="必填房间视角（如 den、den,loft、*；也可设环境变量 NEROLI_VIEWER）",
    )
    ap.add_argument("--db", type=Path, default=DB, help="SQLite 数据库路径")
    ap.add_argument(
        "--readonly",
        action="store_true",
        help="只读连接主库（mode=ro + query_only=ON）且不写 card_access",
    )
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument(
        "--mode",
        choices=["keyword", "semantic", "auto"],
        default="keyword",
        help="检索模式（keyword | semantic | auto）",
    )
    ap.add_argument("--sem", action="store_true", help="等价于 --mode semantic")
    ap.add_argument(
        "--rooms",
        nargs="+",
        default=None,
        help="结果房间过滤（不扩展权限，只缩窄结果）",
    )
    ap.add_argument("--top", action="store_true", help="列可见顶层社区")
    ap.add_argument("--cluster", metavar="ID", help="展开社区（子社区 + 时间线）")
    ap.add_argument("--card", metavar="ID", help="展开单卡全文")
    ap.add_argument(
        "--raw", "--turns", dest="raw", action="store_true",
        help="配合 --card：附带原始对话节点（仅 R2 同房视角可见）",
    )
    ap.add_argument(
        "--raw-context", type=int, default=0, metavar="N",
        help="配合 --card --raw：向前/后各延伸 N 条上下文节点",
    )
    ap.add_argument("--around", action="store_true", help="配合 --card：列前后兄弟卡")
    ap.add_argument(
        "--before", nargs="?", const="all", metavar="N|all",
        help="配合 --card：列此前 N 张兄弟卡（或 all）",
    )
    ap.add_argument(
        "--branch", action="store_true",
        help="配合关键词查询：用 card_nodes 还原最小根到命中轨迹",
    )
    ap.add_argument(
        "--wander", nargs="?", const=3, type=int, metavar="N",
        help="随手翻 N 张冷卡（默认 3）",
    )
    ap.add_argument("--seed", type=int, default=None, help="配合 --wander 的随机种子")
    ap.add_argument("--expand", type=int, metavar="N", help="展开前 N 条命中卡全文")
    ap.add_argument("--time", nargs="+", metavar="DATE", help="时间范围 START [END]")
    ap.add_argument("--hours", type=float, default=None, help="最近 N 小时")
    ap.add_argument("--since")
    ap.add_argument("--until")
    args = ap.parse_args(argv)

    if not args.viewer or not str(args.viewer).strip():
        ap.error("--viewer is required (or set NEROLI_VIEWER)")
    try:
        view = parse_view(args.viewer)
    except ValueError as exc:
        ap.error(str(exc))

    mode = "semantic" if args.sem else args.mode
    rooms_filter = _parse_rooms_arg(args.rooms)

    before_limit = None
    if args.before is not None and args.before != "all":
        try:
            before_limit = int(args.before)
        except ValueError:
            ap.error("--before 需要正整数或 all")
        if before_limit < 1:
            ap.error("--before 需要正整数或 all")
    if args.before is not None and not args.card:
        ap.error("--before 需要配合 --card ID")
    if args.branch and not args.query:
        ap.error("--branch 需要配合查询词")

    conn = _open_cli_db(args.db, readonly=args.readonly)
    try:
        if args.top:
            _print_communities(communities(conn, view))
        elif args.cluster:
            subs = communities(conn, view, parent=args.cluster)
            if subs:
                print("── 子社区 ──")
                _print_communities(subs)
                print("\n── 全部卡片（时间倒序）──")
            _print_cards(
                timeline(
                    conn,
                    view,
                    args.cluster,
                    limit=args.limit,
                    since=args.since,
                    until=args.until,
                    rooms=rooms_filter,
                )
            )
        elif args.card:
            d = card(
                conn,
                view,
                args.card,
                include_raw=args.raw,
                raw_context_turns=args.raw_context,
            )
            if d is None:
                print(f"not found: {args.card}")
                return
            _log_access(conn, d.card_id, view.label(), readonly=args.readonly)
            _print_card_detail(d, show_raw=args.raw)
            if args.around:
                sibs = card_siblings(conn, view, args.card, direction="around", limit=None) or []
                print(f"\n── 同对话兄弟卡（{len(sibs)} 张）──")
                for s in sibs:
                    mark = "→" if s.card_id == d.card_id else " "
                    rng = f"R{s.turn_start}–R{s.turn_end}" if s.turn_start is not None else "R?"
                    print(f"{mark} 📄 {s.card_id}  {s.local_time}  {rng}  {s.headline}")
            if args.before is not None:
                previous = (
                    card_siblings(
                        conn, view, args.card, direction="before", limit=before_limit
                    )
                    or []
                )
                scope = "全部" if before_limit is None else f"最近 {before_limit} 张"
                print(f"\n── 此前卡片（{scope}，找到 {len(previous)} 张；远→近）──")
                for s in previous:
                    rng = f"R{s.turn_start}–R{s.turn_end}" if s.turn_start is not None else "R?"
                    print(f"📄 {s.card_id}  {s.local_time}  {rng}  {s.headline}")
                expand_count = args.expand or 0
                _expand_and_print(
                    conn,
                    view,
                    previous[-expand_count:] if expand_count else [],
                    readonly=args.readonly,
                )
        elif args.wander is not None:
            hits = wander(conn, view, limit=args.wander, seed=args.seed)
            _print_cards(hits)
            _expand_and_print(
                conn,
                view,
                hits[: args.expand or 0],
                readonly=args.readonly,
            )
        elif args.time or args.hours is not None:
            since = args.since or (args.time[0] if args.time else None)
            until = args.until or (
                args.time[1] if args.time and len(args.time) > 1 else None
            )
            _print_cards(
                recent(
                    conn,
                    view,
                    since=since,
                    until=until,
                    hours=args.hours,
                    limit=max(args.limit, 40) if args.time else args.limit,
                    rooms=rooms_filter,
                )
            )
        elif args.query:
            hits = search(
                conn,
                view,
                args.query,
                mode=mode,
                limit=args.limit,
                since=args.since,
                until=args.until,
                rooms=rooms_filter,
            )
            if not hits:
                hint = "" if mode == "semantic" else "；试试 --mode semantic 语义检索"
                print(f"（无命中）{hint}")
            traj = (
                trajectory(conn, view, [h.card_id for h in hits])
                if args.branch
                else None
            )
            if args.branch and traj is None and hits:
                print("（命中卡暂无 card_nodes 对话轨迹）")
            shown: Sequence[CardHit | CardDetail] = (
                traj.cards if traj is not None else ([] if args.branch else hits)
            )
            if traj is not None:
                print(
                    f"── 对话树命中 {traj.tree_hit_count} 张，"
                    f"最小轨迹 {len(traj.cards)} 张（nodes={len(traj.nodes)}）──"
                )
            _print_cards(shown)
            _expand_and_print(
                conn,
                view,
                shown[: args.expand or 0],
                readonly=args.readonly,
            )
        else:
            ap.print_help()
    finally:
        conn.close()


if __name__ == "__main__":
    _main()
