"""Source-neutral read projections for conversation-tree renderers."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection
from typing import Any

import policy
from policy import Field, View


def _require_view(view: Any) -> View:
    if not isinstance(view, View):
        raise TypeError(f"view must be policy.View, got {type(view).__name__}")
    return view


def _combine_filters(
    view: View,
    *,
    rooms: Collection[str] | None = None,
    source: str | None = None,
    native_context_id: str | None = None,
    kind: str | None = None,
    alias: str = "",
) -> tuple[list[str], list[Any]]:
    pfx = f"{alias}." if alias else ""
    view_sql, view_params = policy.where(view, Field.HISTORY, alias)
    rooms_sql, rooms_params = policy.room_filter_sql(rooms, alias)
    clauses: list[str] = [view_sql, rooms_sql]
    params: list[Any] = [*view_params, *rooms_params]
    if source:
        clauses.append(f"{pfx}source = ?")
        params.append(source)
    if native_context_id:
        clauses.append(f"{pfx}native_context_id = ?")
        params.append(native_context_id)
    if kind:
        clauses.append(f"{pfx}kind = ?")
        params.append(kind)
    return clauses, params


def _latest_observation_rows(
    conn: sqlite3.Connection,
    view: View,
    *,
    rooms: Collection[str] | None = None,
    source: str | None = None,
    native_context_id: str | None = None,
    kind: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    clauses, params = _combine_filters(
        view,
        rooms=rooms,
        source=source,
        native_context_id=native_context_id,
        kind=kind,
    )
    page = ""
    if limit is not None:
        page = " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    return conn.execute(
        f"""
        SELECT observation_id, source, room, native_context_id, kind,
               observed_at, node_id, native_node_id, payload_json
        FROM (
            SELECT observation_id, source, room, native_context_id, kind,
                   observed_at, node_id, native_node_id, payload_json,
                   ROW_NUMBER() OVER (
                       PARTITION BY room, source, native_context_id, kind,
                                    CASE WHEN kind = 'archive-root' THEN node_id ELSE '' END
                       ORDER BY observed_at DESC, observation_id DESC
                   ) AS recency
            FROM conversation_observations
            WHERE {' AND '.join(clauses)}
        )
        WHERE recency = 1
        ORDER BY observed_at DESC, observation_id DESC
        {page}
        """,
        params,
    ).fetchall()


def _latest_catalog_rows(
    conn: sqlite3.Connection,
    view: View,
    *,
    rooms: Collection[str] | None,
    source: str | None,
    limit: int,
    offset: int,
) -> list[sqlite3.Row]:
    """Return one representative row per cursor/archive context."""
    clauses, params = _combine_filters(view, rooms=rooms, source=source)
    clauses.append("kind IN ('cursor', 'archive-root')")
    params.extend([limit, offset])
    return conn.execute(
        f"""
        WITH latest_per_key AS (
            SELECT observation_id, source, room, native_context_id, kind,
                   observed_at, node_id, native_node_id, payload_json,
                   ROW_NUMBER() OVER (
                       PARTITION BY room, source, native_context_id, kind,
                                    CASE WHEN kind = 'archive-root' THEN node_id ELSE '' END
                       ORDER BY observed_at DESC, observation_id DESC
                   ) AS key_recency
            FROM conversation_observations
            WHERE {' AND '.join(clauses)}
        ), catalog AS (
            SELECT observation_id, source, room, native_context_id, kind,
                   observed_at, node_id, native_node_id, payload_json,
                   ROW_NUMBER() OVER (
                       PARTITION BY room, source, native_context_id
                       ORDER BY observed_at DESC,
                                CASE WHEN kind = 'cursor' THEN 0 ELSE 1 END,
                                observation_id DESC
                   ) AS context_recency
            FROM latest_per_key
            WHERE key_recency = 1
        )
        SELECT observation_id, source, room, native_context_id, kind,
               observed_at, node_id, native_node_id, payload_json
        FROM catalog
        WHERE context_recency = 1
        ORDER BY observed_at DESC, observation_id DESC
        LIMIT ? OFFSET ?
        """,
        params,
    ).fetchall()


def _observed_path_summary(
    conn: sqlite3.Connection, node_id: str
) -> tuple[str | None, int]:
    row = conn.execute(
        """
        WITH RECURSIVE path(node_id, parent_node_id, role, text, depth) AS (
            SELECT node_id, parent_node_id, role, text, 0
            FROM conversation_nodes
            WHERE node_id = ?
            UNION
            SELECT parent.node_id, parent.parent_node_id, parent.role,
                   parent.text, path.depth + 1
            FROM conversation_nodes parent
            JOIN path ON parent.node_id = path.parent_node_id
        )
        SELECT (
                   SELECT text
                   FROM path
                   WHERE role = 'user' AND TRIM(COALESCE(text, '')) != ''
                   ORDER BY depth DESC
                   LIMIT 1
               ) AS preview,
               COUNT(*) AS path_nodes
        FROM path
        """,
        (node_id,),
    ).fetchone()
    return row["preview"], row["path_nodes"]


def _context_summary_for_row(
    conn: sqlite3.Connection, view: View, row: sqlite3.Row
) -> tuple[str | None, int]:
    if row["kind"] == "archive-root":
        context_observations = _latest_observation_rows(
            conn,
            view,
            rooms=[row["room"]],
            source=row["source"],
            native_context_id=row["native_context_id"],
            kind="archive-root",
        )
        component = _component_nodes(conn, context_observations)
        user_rows = [
            node for node in component
            if node["role"] == "user" and (node["text"] or "").strip()
        ]
        user_rows.sort(key=lambda node: (node["occurred_at"] or "", node["node_id"]))
        preview = user_rows[0]["text"] if user_rows else None
        return preview, len(component)
    return _observed_path_summary(conn, row["node_id"])


def list_history_contexts(
    conn: sqlite3.Connection,
    view: View,
    *,
    rooms: Collection[str] | None = None,
    source: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Return one bounded page of latest runtime contexts within ``view``."""
    _require_view(view)
    if not 1 <= limit <= 100:
        raise ValueError("history context limit must be between 1 and 100")
    if offset < 0:
        raise ValueError("history context offset must be non-negative")

    room_list = sorted({r.strip() for r in rooms if isinstance(r, str) and r.strip()}) if rooms else None
    rows = _latest_catalog_rows(
        conn,
        view,
        rooms=room_list,
        source=source,
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(rows) > limit
    items = []
    for row in rows[:limit]:
        preview, path_nodes = _context_summary_for_row(conn, view, row)
        items.append({
            "source": row["source"],
            "room": row["room"],
            "native_context_id": row["native_context_id"],
            "kind": row["kind"],
            "observed_at": row["observed_at"],
            "node_id": row["node_id"],
            "native_node_id": row["native_node_id"],
            "preview": preview,
            "path_nodes": path_nodes,
            "payload": json.loads(row["payload_json"]),
        })
    return {
        "format": "neroli-history-context-list-v1",
        "view": view.label(),
        "rooms": room_list,
        "room": room_list[0] if room_list and len(room_list) == 1 else None,
        "source": source,
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
        "contexts": items,
    }


def _resolve_roots_cte(
    conn: sqlite3.Connection, node_ids: list[str]
) -> dict[str, str]:
    """Climb only matching nodes' ancestors via PK to map node_id -> root_id."""
    root_by_node: dict[str, str] = {}
    unique_ids = list(dict.fromkeys(node_ids))
    for i in range(0, len(unique_ids), 200):
        chunk = unique_ids[i : i + 200]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            WITH RECURSIVE climb(origin_id, node_id, parent_node_id) AS (
                SELECT node_id, node_id, parent_node_id
                FROM conversation_nodes
                WHERE node_id IN ({ph})
                UNION
                SELECT c.origin_id, p.node_id, p.parent_node_id
                FROM conversation_nodes p
                JOIN climb c ON p.node_id = c.parent_node_id
            )
            SELECT origin_id, MIN(node_id) AS root_id
            FROM climb
            WHERE parent_node_id IS NULL
            GROUP BY origin_id
            """,
            chunk,
        ).fetchall()
        for row in rows:
            root_by_node[row["origin_id"]] = row["root_id"]
    return root_by_node


def _contexts_for_roots_cte(
    conn: sqlite3.Connection,
    view: View,
    roots: list[str],
    *,
    rooms: Collection[str] | None,
    source: str | None,
) -> tuple[dict[str, set[tuple[str, str, str]]], dict[tuple[str, str, str], sqlite3.Row]]:
    """Map root_ids down via parent_node_id index to latest visible observations."""
    contexts_by_root: dict[str, set[tuple[str, str, str]]] = {}
    representative: dict[tuple[str, str, str], sqlite3.Row] = {}
    obs_clauses, obs_params = _combine_filters(
        view, rooms=rooms, source=source, alias="o"
    )
    obs_clauses.append("o.kind IN ('cursor', 'archive-root')")

    unique_roots = list(dict.fromkeys(roots))
    for i in range(0, len(unique_roots), 200):
        chunk = unique_roots[i : i + 200]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            WITH RECURSIVE sub(root_id, node_id) AS (
                SELECT node_id, node_id
                FROM conversation_nodes
                WHERE node_id IN ({ph})
                UNION
                SELECT s.root_id, ch.node_id
                FROM conversation_nodes ch
                JOIN sub s ON ch.parent_node_id = s.node_id
            ),
            latest_obs AS (
                SELECT o.observation_id, o.source, o.room, o.native_context_id,
                       o.kind, o.observed_at, o.node_id, o.native_node_id, o.payload_json,
                       ROW_NUMBER() OVER (
                           PARTITION BY o.room, o.source, o.native_context_id, o.kind,
                                        CASE WHEN o.kind = 'archive-root' THEN o.node_id ELSE '' END
                           ORDER BY o.observed_at DESC, o.observation_id DESC
                       ) AS recency
                FROM conversation_observations o
                WHERE {' AND '.join(obs_clauses)}
            )
            SELECT DISTINCT s.root_id,
                   l.observation_id, l.source, l.room, l.native_context_id,
                   l.kind, l.observed_at, l.node_id, l.native_node_id, l.payload_json
            FROM sub s
            JOIN latest_obs l ON l.node_id = s.node_id AND l.recency = 1
            """,
            [*chunk, *obs_params],
        ).fetchall()
        for obs in rows:
            key = (obs["room"], obs["source"], obs["native_context_id"])
            contexts_by_root.setdefault(obs["root_id"], set()).add(key)
            current = representative.get(key)
            candidate_order = (
                obs["observed_at"],
                obs["kind"] == "cursor",
                obs["observation_id"],
            )
            current_order = (
                current["observed_at"],
                current["kind"] == "cursor",
                current["observation_id"],
            ) if current is not None else None
            if current_order is None or candidate_order > current_order:
                representative[key] = obs
    return contexts_by_root, representative


def search_history_contexts(
    conn: sqlite3.Connection,
    view: View,
    *,
    query: str,
    rooms: Collection[str] | None = None,
    source: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Search canonical portable text within ``view`` using recursive tree CTEs.

    Filters source nodes and observation contexts via ``policy.where(view, Field.HISTORY)``
    and resolves root/observation relationships with ``conversation_nodes_parent_idx``
    and ``conversation_observations_node_idx`` instead of loading the tree into memory.
    """
    _require_view(view)
    if not 1 <= limit <= 100:
        raise ValueError("history search limit must be between 1 and 100")
    if offset < 0:
        raise ValueError("history search offset must be non-negative")
    terms = _history_search_terms(query)
    room_list = sorted({r.strip() for r in rooms if isinstance(r, str) and r.strip()}) if rooms else None

    clauses, params = _combine_filters(view, rooms=room_list, source=source, alias="n")
    clauses.extend([
        "n.role IN ('user', 'assistant')",
        "TRIM(COALESCE(n.text, '')) != ''",
    ])
    matching_nodes = _fetch_history_matching_nodes(conn, terms, clauses, params)

    matched_terms: dict[tuple[str, str, str], set[str]] = {}
    snippets: dict[tuple[str, str, str], tuple[int, str]] = {}
    representative: dict[tuple[str, str, str], sqlite3.Row] = {}
    if matching_nodes:
        root_by_node = _resolve_roots_cte(
            conn, [node["node_id"] for node in matching_nodes]
        )
        contexts_by_root, representative = _contexts_for_roots_cte(
            conn,
            view,
            list(root_by_node.values()),
            rooms=room_list,
            source=source,
        )
        for node in matching_nodes:
            text = node["text"] or ""
            folded = text.casefold()
            present = {term for term in terms if term.casefold() in folded}
            if not present:
                continue
            root = root_by_node.get(node["node_id"])
            if not root:
                continue
            for key in contexts_by_root.get(root, set()):
                matched_terms.setdefault(key, set()).update(present)
                snippet = _history_search_snippet(text, terms)
                current = snippets.get(key)
                score = len(present)
                if current is None or score > current[0]:
                    snippets[key] = (score, snippet)

    matches = [
        (key, representative[key])
        for key, found in matched_terms.items()
        if all(term in found for term in terms)
    ]
    if matches:
        matches.sort(
            key=lambda item: (item[1]["observed_at"], item[1]["observation_id"]),
            reverse=True,
        )
    elif len(terms) > 1:
        matches = [
            (key, representative[key])
            for key, found in matched_terms.items()
            if found
        ]
        matches.sort(
            key=lambda item: (
                len(matched_terms[item[0]]),
                item[1]["observed_at"],
                item[1]["observation_id"],
            ),
            reverse=True,
        )
    selected = matches[offset:offset + limit]
    items = []
    for key, row in selected:
        preview, path_nodes = _context_summary_for_row(conn, view, row)
        items.append({
            "source": row["source"],
            "room": row["room"],
            "native_context_id": row["native_context_id"],
            "kind": row["kind"],
            "observed_at": row["observed_at"],
            "node_id": row["node_id"],
            "native_node_id": row["native_node_id"],
            "preview": preview,
            "snippet": snippets[key][1],
            "path_nodes": path_nodes,
            "payload": json.loads(row["payload_json"]),
        })
    return {
        "format": "neroli-history-search-v1",
        "query": query.strip(),
        "view": view.label(),
        "rooms": room_list,
        "room": room_list[0] if room_list and len(room_list) == 1 else None,
        "source": source,
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < len(matches),
        "contexts": items,
    }


def _history_fts_expr(terms: list[str]) -> str:
    """Build an OR-union FTS5 MATCH expression across normalized query terms."""
    import db

    per_term: list[str] = []
    for term in terms:
        exprs, flat = db._jieba_query_exprs(term)
        if not exprs:
            return ""
        if len(exprs) == 1 and flat:
            tok = db._quote_fts(flat[0])
            per_term.append(f"({exprs[0]} OR {tok}*)")
        else:
            per_term.append("(" + " AND ".join(exprs) + ")")
    return " OR ".join(per_term)


def _fetch_history_matching_nodes(
    conn: sqlite3.Connection,
    terms: list[str],
    base_clauses: list[str],
    base_params: list[Any],
) -> list[sqlite3.Row]:
    """Use ``conversation_nodes_fts`` when available, falling back to substring scan."""
    fts_expr = _history_fts_expr(terms)
    if fts_expr:
        try:
            rows = conn.execute(
                f"""
                SELECT n.node_id, n.text, n.occurred_at
                FROM conversation_nodes_fts f
                JOIN conversation_nodes n ON n.node_id = f.node_id
                WHERE f.text MATCH ?
                  AND {' AND '.join(base_clauses)}
                ORDER BY COALESCE(n.occurred_at, '') DESC, n.node_id DESC
                """,
                [fts_expr, *base_params],
            ).fetchall()
            if rows:
                return rows
        except sqlite3.OperationalError:
            pass

    term_clauses = ["INSTR(LOWER(n.text), LOWER(?)) > 0" for _ in terms]
    clauses = [*base_clauses, f"({' OR '.join(term_clauses)})"]
    params = [*base_params, *terms]
    return conn.execute(
        f"""
        SELECT n.node_id, n.text, n.occurred_at
        FROM conversation_nodes n
        WHERE {' AND '.join(clauses)}
        ORDER BY COALESCE(n.occurred_at, '') DESC, n.node_id DESC
        """,
        params,
    ).fetchall()


def _history_search_terms(query: str) -> list[str]:
    normalized = query.strip()
    if not normalized:
        raise ValueError("history search query must not be empty")
    if len(normalized) > 200:
        raise ValueError("history search query must not exceed 200 characters")
    terms = list(dict.fromkeys(part.casefold() for part in normalized.split() if part))
    if len(terms) > 12:
        raise ValueError("history search query must not exceed 12 terms")
    return terms


def _history_search_snippet(text: str, terms: list[str], width: int = 400) -> str:
    normalized = " ".join(text.split())
    folded = normalized.casefold()
    positions = [folded.find(term.casefold()) for term in terms]
    hits = [position for position in positions if position >= 0]
    center = min(hits) if hits else 0
    start = max(0, center - width // 3)
    end = min(len(normalized), start + width)
    snippet = normalized[start:end]
    if start > 0:
        snippet = f"…{snippet}"
    if end < len(normalized):
        snippet = f"{snippet}…"
    return snippet


def _component_nodes(
    conn: sqlite3.Connection, observation_rows: list[sqlite3.Row]
) -> list[sqlite3.Row]:
    roots: set[str] = set()
    for observation in observation_rows:
        root = conn.execute(
            """
            WITH RECURSIVE ancestors(node_id, parent_node_id) AS (
                SELECT node_id, parent_node_id
                FROM conversation_nodes
                WHERE node_id = ?
                UNION
                SELECT parent.node_id, parent.parent_node_id
                FROM conversation_nodes parent
                JOIN ancestors ON parent.node_id = ancestors.parent_node_id
            )
            SELECT node_id
            FROM ancestors
            WHERE parent_node_id IS NULL
            ORDER BY node_id
            LIMIT 1
            """,
            (observation["node_id"],),
        ).fetchone()
        if root:
            roots.add(root["node_id"])

    nodes: dict[str, sqlite3.Row] = {}
    for root_id in roots:
        for row in conn.execute(
            """
            WITH RECURSIVE component AS (
                SELECT node_id, source, room, native_node_id, parent_node_id,
                       native_parent_node_id, occurred_at, kind, source_type,
                       role, text, message_json, provider, model
                FROM conversation_nodes
                WHERE node_id = ?
                UNION
                SELECT child.node_id, child.source, child.room,
                       child.native_node_id, child.parent_node_id,
                       child.native_parent_node_id, child.occurred_at,
                       child.kind, child.source_type, child.role, child.text,
                       child.message_json, child.provider, child.model
                FROM conversation_nodes child
                JOIN component parent ON child.parent_node_id = parent.node_id
            )
            SELECT * FROM component
            ORDER BY COALESCE(occurred_at, ''), node_id
            """,
            (root_id,),
        ).fetchall():
            nodes[row["node_id"]] = row
    return list(nodes.values())


def render_history(
    conn: sqlite3.Connection,
    view: View,
    *,
    room: str,
    source: str | None = None,
    native_context_id: str | None = None,
) -> dict[str, Any]:
    """Render conversation trees and latest observations for ``room`` allowed by ``view``."""
    _require_view(view)
    observations = _latest_observation_rows(
        conn,
        view,
        rooms=[room],
        source=source,
        native_context_id=native_context_id,
    )
    if native_context_id:
        nodes = _component_nodes(conn, observations)
    else:
        clauses, params = _combine_filters(view, rooms=[room], source=source)
        nodes = conn.execute(
            f"""
            SELECT node_id, source, room, native_node_id, parent_node_id,
                   native_parent_node_id, occurred_at, kind, source_type,
                   role, text, message_json, provider, model
            FROM conversation_nodes
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE(occurred_at, ''), node_id
            """,
            params,
        ).fetchall()
    node_ids = {row["node_id"] for row in nodes}
    parent_by_id = {row["node_id"]: row["parent_node_id"] for row in nodes}

    rendered_nodes = []
    for row in nodes:
        message = json.loads(row["message_json"]) if row["message_json"] else None
        if message is not None:
            if row["provider"]:
                message["provider"] = row["provider"]
            if row["model"]:
                message["model"] = row["model"]
        rendered_nodes.append({
            "node_id": row["node_id"],
            "native_node_id": row["native_node_id"],
            "parent_node_id": row["parent_node_id"],
            "native_parent_node_id": row["native_parent_node_id"],
            "source": row["source"],
            "room": row["room"],
            "occurred_at": row["occurred_at"],
            "kind": row["kind"],
            "source_type": row["source_type"],
            "message": message,
        })

    rendered_observations = []
    for row in observations:
        path: list[str] = []
        if row["kind"] == "cursor":
            current = row["node_id"]
            seen: set[str] = set()
            while current in node_ids and current not in seen:
                seen.add(current)
                path.append(current)
                current = parent_by_id.get(current)
            path.reverse()
        rendered_observations.append({
            "observation_id": row["observation_id"],
            "source": row["source"],
            "room": row["room"],
            "native_context_id": row["native_context_id"],
            "kind": row["kind"],
            "observed_at": row["observed_at"],
            "node_id": row["node_id"],
            "native_node_id": row["native_node_id"],
            "payload": json.loads(row["payload_json"]),
            "path": path,
        })
    rendered_observations.sort(
        key=lambda item: (
            item["source"], item["native_context_id"], item["kind"]
        )
    )
    roots = [row["node_id"] for row in nodes if row["parent_node_id"] is None]
    return {
        "format": "neroli-history-v1",
        "view": view.label(),
        "room": room,
        "source": source,
        "roots": roots,
        "nodes": rendered_nodes,
        "observations": rendered_observations,
    }
