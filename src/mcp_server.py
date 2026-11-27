"""Minimal read-only stdio MCP surface over Neroli retrieval.

Translates JSON-RPC / stdio requests, validates parameters, loads ``Config``
once on startup for switch-viewer hints, and delegates all memory operations to
``retrieval``. Contains zero business SQL.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote

import config
import db
import retrieval
from policy import View, parse_view

SERVER_INFO = {"name": "neroli", "version": "2.0.0"}
SUPPORTED_PROTOCOL_VERSIONS = {
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
    "2024-10-07",
}
DEFAULT_PROTOCOL_VERSION = "2025-11-25"
MAX_QUERY_CHARS = 500
MAX_CARD_FIELD_CHARS = 12_000
MAX_EXPANDED_CARDS = 6
MAX_RAW_CHARS = 48_000
MAX_RAW_CONTEXT_TURNS = 10
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_INPUT_DESCRIPTION = (
    "Valid YYYY-MM-DD date or RFC 3339 timestamp with timezone offset "
    "(for example 2026-10-31 or 2026-10-31T22:00:00+08:00; Z also accepted)."
)
VIEWER_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {"type": "string", "minLength": 1, "maxLength": 200},
        {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 200},
            "minItems": 1,
        },
    ],
    "description": "Room viewer name, list of rooms, comma-separated rooms, or '*' for all rooms.",
}
ROOMS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string", "minLength": 1, "maxLength": 100},
    "description": "Optional result filter by room names; never grants additional visibility.",
}

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_SAMPLE_ANNOTATIONS: dict[str, bool] = {**_READ_ONLY_ANNOTATIONS, "idempotentHint": False}

TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "neroli_recall",
        "title": "Recall Neroli event lines, time overviews, or samples",
        "description": (
            "Memory retrieval in ONE call across 3 orthogonal axes (returns compact text):\n"
            "1. Scope (combinable, equal priority; omit all = whole DB):\n"
            "   - query: topic, entity, or fuzzy clue (hybrid lexical + Z-calibrated semantic).\n"
            "   - since / until / hours: time slice (accepts YYYY-MM-DD or local-offset "
            "RFC 3339 like 2026-10-31T22:00:00+08:00; Z also accepted).\n"
            "   - cluster_id: drill into one tree branch.\n"
            "   - rooms: narrow results without expanding viewer access.\n"
            "   Routing & fallback: pass query when the clue is a specific topic/entity; "
            "omit query and browse by time when the clue is mainly temporal (e.g. 'last "
            "night', 'yesterday') OR when a query missed an event that likely exists "
            "(screenshots, colloquial references, or wording absent from card text). For "
            "query mode, Neroli dynamically picks 1..max_lines genuinely relevant branches "
            "instead of forcing 3. When locating a specific event by time, narrow "
            "since/until to a few hours or raise max_lines (up to 12) so default "
            "max_lines=6 does not hide lower-salience branches.\n"
            "2. Strategy (select):\n"
            "   - 'platter' (default): 3 salience tiers (expanded key/hit cards, "
            "headline context, folded low-salience filler; falls back cleanly when unscored).\n"
            "   - 'full': unfold every headline in scope without folding.\n"
            "   - 'sample': cross-branch cold-card sampling within scope (optional seed).\n"
            "3. Detail switches:\n"
            "   - expand (0..6, default 3): total full card payloads expanded across lines.\n"
            "   - include_raw / include_history (both default false): DO NOT enable "
            "include_raw by default because verbatim transcripts are very long—read card "
            "bodies first and only enable when exact original wording is needed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_QUERY_CHARS,
                    "description": (
                        "Optional topic, entity, or fuzzy clue for hybrid recall. "
                        "Omit for temporal browsing or when retrying a missed query by time."
                    ),
                },
                "since": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "until": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "hours": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 720,
                    "description": "Relative lookback window in hours when since is omitted.",
                },
                "cluster_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Restrict recall or sampling to one cluster subtree.",
                },
                "rooms": ROOMS_SCHEMA,
                "mode": {
                    "type": "string",
                    "enum": ["auto", "keyword", "semantic"],
                    "default": "auto",
                    "description": "Query mode: 'auto' (hybrid BM25+tag+semantic RRF), 'keyword', or 'semantic'.",
                },
                "select": {
                    "type": "string",
                    "enum": ["platter", "full", "sample"],
                    "default": "platter",
                    "description": (
                        "'platter': 3-tier salience layout (key/hit cards expanded, "
                        "context headlines, low-salience filler folded); "
                        "'full': unfold every headline without folding; "
                        "'sample': cross-branch cold-card sampling within scope."
                    ),
                },
                "max_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 12,
                    "description": (
                        "Max event lines (query picks 1..max_lines dynamically up to default 3; "
                        "browse defaults to 6; sample count when select='sample'). Raise up to 12 "
                        "for multi-hour/24h time windows so low-salience branches are not cut off."
                    ),
                },
                "expand": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_EXPANDED_CARDS,
                    "default": 3,
                    "description": "Total full card payloads to expand across returned lines (0..6).",
                },
                "seed": {
                    "type": "integer",
                    "description": "Optional deterministic sampling seed when select='sample'.",
                },
                "include_raw": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Optional (default false): attach R2 room-owned verbatim raw "
                        "transcript nodes to expanded_cards. Avoid enabling by default "
                        "because raw transcripts are very long; read card bodies first "
                        "and only enable when exact original wording is needed."
                    ),
                },
                "include_history": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Optional (default false): also search verbatim room-owned "
                        "conversation history when query is set. Only enable when "
                        "exact wording not captured in cards is needed."
                    ),
                },
                "history_limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 5,
                    "description": "Max history contexts when include_history=true.",
                },
            },
            "required": ["viewer"],
            "additionalProperties": False,
        },
        "annotations": dict(_SAMPLE_ANNOTATIONS),
    },
    {
        "name": "neroli_card",
        "title": "Read a Neroli card, raw transcript, and siblings",
        "description": (
            "Deep-read one visible event card along with its primary event cluster and "
            "salience metadata. Keep include_raw=false by default because verbatim "
            "transcripts are very long—read the card body first, and only set "
            "include_raw=true (with optional raw_context_turns) for room-owned verbatim "
            "transcript nodes when exact original wording is needed. Use context_window>0 "
            "to fetch chronological sibling cards from the same conversation/branch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "card_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "include_raw": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Optional (default false): include verbatim raw transcript nodes "
                        "for an owning viewer. Avoid enabling by default because raw "
                        "transcripts are very long; read the card body first."
                    ),
                },
                "raw_context_turns": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_RAW_CONTEXT_TURNS,
                    "default": 0,
                    "description": "Extend N context turns before and after the card when include_raw=true.",
                },
                "context_window": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 20,
                    "default": 0,
                    "description": "If >0, include up to N sibling cards from the same conversation tree.",
                },
                "context_direction": {
                    "type": "string",
                    "enum": ["around", "before"],
                    "default": "around",
                    "description": "Sibling card window direction when context_window > 0.",
                },
            },
            "required": ["viewer", "card_id"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "neroli_cluster",
        "title": "Browse Neroli topic tree and event-line clusters",
        "description": (
            "Navigate the hierarchical Leiden event tree. Omit cluster_id to list top-level "
            "topic directories; pass cluster_id to inspect its ancestor path, child branches, "
            "and chronological platter (or select='full' for all headlines)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "cluster_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 64,
                    "description": "Cluster to inspect; omit to list top-level directories.",
                },
                "select": {
                    "type": "string",
                    "enum": ["platter", "full"],
                    "default": "platter",
                    "description": "'platter' folds low-salience filler; 'full' shows every headline.",
                },
                "rooms": ROOMS_SCHEMA,
                "since": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "until": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "expand": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_EXPANDED_CARDS,
                    "default": 3,
                    "description": "Expand up to N key/latest cards inside the cluster.",
                },
            },
            "required": ["viewer"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
)
TOOL_NAMES = {tool["name"] for tool in TOOLS}


class ToolInputError(ValueError):
    pass


def connect_readonly(path: Path) -> sqlite3.Connection:
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Neroli database does not exist: {resolved}")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != db.SCHEMA_VERSION:
        conn.close()
        raise RuntimeError(
            f"database schema version {version} != expected {db.SCHEMA_VERSION}"
        )
    return conn


def _parse_viewer(arguments: dict[str, Any], default_viewer: Any) -> View:
    raw = arguments["viewer"] if "viewer" in arguments else default_viewer
    if raw is None:
        raise ToolInputError("viewer must be a non-empty string or list of strings")
    if isinstance(raw, str) and len(raw.strip()) > 200:
        raise ToolInputError("viewer exceeds 200 characters")
    if isinstance(raw, list) and any(
        isinstance(item, str) and len(item.strip()) > 200 for item in raw
    ):
        raise ToolInputError("viewer entry exceeds 200 characters")
    try:
        return parse_view(raw)
    except ValueError as exc:
        raise ToolInputError(str(exc)) from exc


def _required_text(arguments: dict[str, Any], key: str, *, maximum: int) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"{key} must be a non-empty string")
    value = value.strip()
    if len(value) > maximum:
        raise ToolInputError(f"{key} exceeds {maximum} characters")
    return value


def _optional_text(
    arguments: dict[str, Any], key: str, *, maximum: int = 64
) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolInputError(f"{key} must be a string")
    stripped = value.strip()
    if len(stripped) > maximum:
        raise ToolInputError(f"{key} exceeds {maximum} characters")
    return stripped or None


def _optional_time(arguments: dict[str, Any], key: str) -> str | None:
    value = _optional_text(arguments, key, maximum=64)
    if value is None:
        return None
    try:
        if DATE_ONLY_RE.fullmatch(value):
            dt.date.fromisoformat(value)
            return value
        if "T" not in value:
            raise ValueError
        parsed = dt.datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        )
        if parsed.tzinfo is None:
            raise ValueError
    except ValueError as exc:
        raise ToolInputError(
            f"{key} must be a valid YYYY-MM-DD date or RFC 3339 timestamp with timezone"
        ) from exc
    normalized = parsed.astimezone(dt.timezone.utc).isoformat()
    return normalized.replace("+00:00", "Z")


def _time_range(arguments: dict[str, Any]) -> tuple[str | None, str | None]:
    since = _optional_time(arguments, "since")
    until = _optional_time(arguments, "until")
    if since and until and since > retrieval._until_bound(until):
        raise ToolInputError("since must not be later than until")
    return since, until


def _optional_int(
    arguments: dict[str, Any],
    key: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    if key not in arguments or arguments[key] is None:
        return default
    value = arguments[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolInputError(f"{key} must be an integer")
    if minimum is not None and value < minimum:
        raise ToolInputError(f"{key} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ToolInputError(f"{key} must be <= {maximum}")
    return value


def _optional_bool(arguments: dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in arguments or arguments[key] is None:
        return default
    value = arguments[key]
    if not isinstance(value, bool):
        raise ToolInputError(f"{key} must be a boolean")
    return value


def _optional_rooms(arguments: dict[str, Any]) -> list[str] | None:
    if "rooms" not in arguments or arguments["rooms"] is None:
        return None
    raw = arguments["rooms"]
    if not isinstance(raw, list):
        raise ToolInputError("rooms must be an array of strings")
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip() or len(entry.strip()) > 100:
            raise ToolInputError("rooms entries must be non-empty strings (<= 100 chars)")
        out.append(entry.strip())
    return out or None


def _reject_unknown(arguments: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(arguments) - allowed
    if unknown:
        raise ToolInputError(f"unknown arguments: {', '.join(sorted(unknown))}")


def _viewer_notes(
    view: View,
    cfg: config.Config | None,
    *,
    partial_history: bool = False,
    raw_unavailable: str | None = None,
) -> list[str]:
    notes: list[str] = []
    if cfg is not None:
        unknown = view.unknown(cfg)
        if unknown:
            names = ", ".join(unknown)
            notes.append(f"{names} 不是已注册房间，已按只看 share 处理。")
        if partial_history and not view.covers_all_rooms(cfg):
            notes.append(
                '当前视角不含其他房间原文；如需检索或查看指定房间原文，请显式传对应房间 viewer（如指定房间名）或 "*"。'
            )
    if raw_unavailable:
        notes.append(
            '当前视角不含该房间原文；如需检索或查看指定房间原文，请显式传对应房间 viewer（如指定房间名）或 "*"。'
        )
    return notes


def _handle_recall(
    conn: sqlite3.Connection,
    view: View,
    _name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    _reject_unknown(
        arguments,
        {
            "viewer",
            "query",
            "since",
            "until",
            "hours",
            "cluster_id",
            "rooms",
            "mode",
            "select",
            "max_lines",
            "expand",
            "seed",
            "include_raw",
            "include_history",
            "history_limit",
        },
    )
    query = _optional_text(arguments, "query", maximum=MAX_QUERY_CHARS)
    since, until = _time_range(arguments)
    hours = _optional_int(arguments, "hours", default=None, minimum=1, maximum=720)
    cluster_id = _optional_text(arguments, "cluster_id", maximum=64)
    rooms = _optional_rooms(arguments)
    mode = arguments.get("mode", "auto")
    if mode not in {"auto", "keyword", "semantic"}:
        raise ToolInputError("mode must be 'auto', 'keyword', or 'semantic'")
    select = arguments.get("select", "platter")
    if select not in {"platter", "full", "sample"}:
        raise ToolInputError("select must be 'platter', 'full', or 'sample'")
    max_lines = _optional_int(arguments, "max_lines", default=None, minimum=1, maximum=12)
    expand = _optional_int(
        arguments, "expand", default=3, minimum=0, maximum=MAX_EXPANDED_CARDS
    )
    seed = _optional_int(arguments, "seed", default=None)
    include_raw = _optional_bool(arguments, "include_raw", False)
    include_history = _optional_bool(arguments, "include_history", False)
    history_limit = _optional_int(
        arguments, "history_limit", default=5, minimum=1, maximum=10
    )

    out = retrieval.recall_platter(
        conn,
        view,
        query=query,
        since=since,
        until=until,
        hours=hours,
        cluster_id=cluster_id,
        rooms=rooms,
        mode=mode,
        select=select,
        max_lines=max_lines,
        expand=expand,
        seed=seed,
        include_raw=include_raw,
        include_history=include_history,
        history_limit=history_limit,
    )
    expanded_cards = out.get("expanded_cards", [])
    retrieval.record_card_access(
        retrieval._db_path_from_conn(conn),
        [c.card_id for c in expanded_cards],
        view.label(),
    )
    raw_unavailable_hint: str | None = None
    if include_raw:
        for c in expanded_cards:
            if c.raw is None and c.raw_unavailable:
                raw_unavailable_hint = c.raw_unavailable
                break
    notes = _viewer_notes(
        view,
        cfg,
        partial_history=include_history and query is not None,
        raw_unavailable=raw_unavailable_hint,
    )
    rendered = retrieval.render_recall(
        out,
        show_raw=include_raw,
        notes=notes,
        max_field_chars=MAX_CARD_FIELD_CHARS,
        max_raw_chars=MAX_RAW_CHARS,
    )
    return _tool_result(rendered)


def _handle_card(
    conn: sqlite3.Connection,
    view: View,
    _name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    _reject_unknown(
        arguments,
        {
            "viewer",
            "card_id",
            "include_raw",
            "raw_context_turns",
            "context_window",
            "context_direction",
        },
    )
    card_id = _required_text(arguments, "card_id", maximum=200)
    include_raw = _optional_bool(arguments, "include_raw", False)
    raw_context_turns = _optional_int(
        arguments, "raw_context_turns", default=0, minimum=0, maximum=MAX_RAW_CONTEXT_TURNS
    )
    context_window = _optional_int(
        arguments, "context_window", default=0, minimum=0, maximum=20
    )
    context_direction = arguments.get("context_direction", "around")
    if context_direction not in {"around", "before"}:
        raise ToolInputError("context_direction must be 'around' or 'before'")

    card_obj = retrieval.card(
        conn, view, card_id, include_raw=include_raw, raw_context_turns=raw_context_turns
    )
    if card_obj is None:
        return _tool_error("card not found or not visible")

    retrieval.record_card_access(
        retrieval._db_path_from_conn(conn),
        [card_obj.card_id],
        view.label(),
    )
    meta = retrieval.card_metadata(conn, view, card_id)
    sibs = (
        retrieval.card_siblings(
            conn,
            view,
            card_id,
            direction=context_direction,
            limit=context_window,
        )
        or []
        if context_window
        else None
    )
    notes = _viewer_notes(
        view, cfg, raw_unavailable=card_obj.raw_unavailable if include_raw else None
    )
    rendered, _ = retrieval.format_card_detail(
        card_obj,
        show_raw=include_raw,
        max_field_chars=MAX_CARD_FIELD_CHARS,
        max_raw_chars=MAX_RAW_CHARS,
        meta=meta,
        siblings=sibs,
        selected_card_id=card_id if sibs is not None else None,
        notes=notes,
    )
    return _tool_result(rendered)


def _handle_cluster(
    conn: sqlite3.Connection,
    view: View,
    _name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    _reject_unknown(
        arguments,
        {"viewer", "cluster_id", "select", "rooms", "since", "until", "expand"},
    )
    cluster_id = _optional_text(arguments, "cluster_id", maximum=64)
    select = arguments.get("select", "platter")
    if select not in {"platter", "full"}:
        raise ToolInputError("select must be 'platter' or 'full'")
    rooms = _optional_rooms(arguments)
    since, until = _time_range(arguments)
    expand = _optional_int(
        arguments, "expand", default=3, minimum=0, maximum=MAX_EXPANDED_CARDS
    )

    out = retrieval.cluster_view(
        conn,
        view,
        cluster_id=cluster_id,
        select=select,
        rooms=rooms,
        since=since,
        until=until,
        expand=expand,
    )
    if out is None:
        return _tool_error("cluster not found or not visible")
    expanded_cards = out.get("expanded_cards", [])
    retrieval.record_card_access(
        retrieval._db_path_from_conn(conn),
        [c.card_id for c in expanded_cards],
        view.label(),
    )
    notes = _viewer_notes(view, cfg)
    rendered = retrieval.render_cluster(
        out,
        notes=notes,
        max_field_chars=MAX_CARD_FIELD_CHARS,
    )
    return _tool_result(rendered)


_TOOL_HANDLERS = {
    "neroli_recall": _handle_recall,
    "neroli_card": _handle_card,
    "neroli_cluster": _handle_cluster,
}


def call_tool(
    conn: sqlite3.Connection,
    default_viewer: str | None,
    name: str,
    raw_arguments: Any,
    *,
    cfg: config.Config | None = None,
) -> dict[str, Any]:
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return _tool_error(f"unknown Neroli tool: {name}")
    if raw_arguments is None:
        arguments: dict[str, Any] = {}
    elif isinstance(raw_arguments, dict):
        arguments = raw_arguments
    else:
        return _tool_error("tool arguments must be an object")
    try:
        view = _parse_viewer(arguments, default_viewer)
        return handler(conn, view, name, arguments, cfg)
    except ToolInputError as exc:
        return _tool_error(str(exc))


def _tool_result(text: str) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": text,
            }
        ],
    }


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "isError": True,
        "content": [{"type": "text", "text": message}],
    }


def _response(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def dispatch(
    conn: sqlite3.Connection,
    default_viewer: str | None,
    request: Any,
    *,
    cfg: config.Config | None = None,
) -> dict[str, Any] | None:
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _error(
            request.get("id") if isinstance(request, dict) else None,
            -32600,
            "Invalid Request",
        )
    request_id = request.get("id")
    method = request.get("method")
    if "id" not in request:
        return None
    if method == "initialize":
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        requested = params.get("protocolVersion")
        protocol = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return _response(
            request_id,
            {
                "protocolVersion": protocol,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
                "instructions": (
                    "Neroli tools are view-first and return compact plain text aligned with "
                    "bin/recall.py (viewer is a room name, room list, or '*'; rooms narrows "
                    "results without granting access).\n"
                    "- neroli_recall: one-shot entry point with 3 orthogonal axes: "
                    "(1) Scope (equal priority: query, since/until/hours with YYYY-MM-DD "
                    "or local offset e.g. 2026-10-31T22:00:00+08:00, cluster_id, rooms) — "
                    "pass query for topic/entity clues (dynamically picks 1..max_lines "
                    "genuinely relevant branches); omit query and browse by time for "
                    "temporal clues ('last night'/'yesterday') or when a query missed; "
                    "for specific events by time, narrow since/until to a few hours or "
                    "raise max_lines up to 12 so default 6 does not truncate branches. "
                    "(2) Strategy select ('platter' default, 'full', 'sample'). "
                    "(3) Detail (expand 0..6, include_raw=false, include_history=false).\n"
                    "- Platter tiers: default select='platter' outputs 3 salience tiers "
                    "(expanded cards, headline context, folded filler) without raw "
                    "transcripts. include_raw defaults to false—avoid enabling it on "
                    "initial recall because verbatim transcripts are very long.\n"
                    "- neroli_card: deep-read one card with primary cluster & salience, "
                    "optional include_raw=true (default false; use only when exact wording "
                    "is needed) for room-owned transcript nodes, and context_window>0 "
                    "for conversation siblings.\n"
                    "- neroli_cluster: omit cluster_id to list top-level directories, or "
                    "pass cluster_id to drill down branches and event timelines."
                ),
            },
        )
    if method == "ping":
        return _response(request_id, {})
    if method == "tools/list":
        return _response(request_id, {"tools": list(TOOLS)})
    if method == "tools/call":
        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            return _error(request_id, -32602, "Invalid tools/call parameters")
        try:
            result = call_tool(
                conn,
                default_viewer,
                params["name"],
                params.get("arguments"),
                cfg=cfg,
            )
        except Exception as exc:  # Protocol boundary: return tool error, never corrupt stdout.
            print(f"[neroli-mcp] tool failure: {exc}", file=sys.stderr)
            result = _tool_error(f"Neroli retrieval failed ({type(exc).__name__}): {exc}")
        return _response(request_id, result)
    return _error(request_id, -32601, f"Method not found: {method}")


def serve(
    conn: sqlite3.Connection,
    default_viewer: str | None,
    *,
    input_stream: TextIO = sys.stdin,
    output_stream: TextIO = sys.stdout,
    cfg: config.Config | None = None,
) -> None:
    for line in input_stream:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            response = _error(None, -32700, "Parse error")
        else:
            response = dispatch(conn, default_viewer, request, cfg=cfg)
        if response is not None:
            output_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            output_stream.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Neroli read-only stdio MCP server")
    parser.add_argument("--db", type=Path, default=db.DB)
    parser.add_argument(
        "--viewer",
        help="optional default viewer for callers that omit the tool argument",
    )
    args = parser.parse_args(argv)
    cfg = config.load()
    conn = connect_readonly(args.db)
    try:
        serve(conn, args.viewer, cfg=cfg)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
