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

SERVER_INFO = {"name": "neroli", "version": "1.3.0"}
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
MAX_HISTORY_PREVIEW_CHARS = 300
MAX_EXPANDED_CARDS = 5
MAX_RAW_CHARS = 48_000
MAX_RAW_CONTEXT_TURNS = 10
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_INPUT_DESCRIPTION = (
    "Valid YYYY-MM-DD date or RFC 3339 timestamp with timezone "
    "(for example 2026-10-31T14:30:00Z)."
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
MODE_SCHEMA: dict[str, Any] = {
    "type": "string",
    "enum": ["keyword", "semantic", "auto"],
    "default": "keyword",
    "description": "Retrieval mode: 'keyword', 'semantic', or 'auto' (keyword with semantic fallback).",
}

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_WANDER_ANNOTATIONS: dict[str, bool] = {**_READ_ONLY_ANNOTATIONS, "idempotentHint": False}

TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "neroli_recall",
        "title": "Recall from Neroli memory and home history",
        "description": (
            "Search both visible event cards and canonical home history under the "
            "same viewer policy. Pass rooms to narrow results without widening access."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
                "mode": MODE_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                "history_limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 5,
                },
                "rooms": ROOMS_SCHEMA,
                "with_trajectory": {
                    "type": "boolean",
                    "default": False,
                    "description": "Attach minimal root-to-hit canonical trajectory via card_nodes.",
                },
                "history_room": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 200,
                    "description": "Deprecated and ignored; pass viewer and optional rooms instead.",
                },
                "since": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "until": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "expand": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_EXPANDED_CARDS,
                    "default": 3,
                    "description": "Expand the first N Card results.",
                },
            },
            "required": ["viewer", "query"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "neroli_search",
        "title": "Search Neroli memory",
        "description": (
            "Search visible Neroli event cards by keywords or embeddings. "
            "Returns compact card references plus bounded expansions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "query": {"type": "string", "minLength": 1, "maxLength": MAX_QUERY_CHARS},
                "mode": MODE_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                "since": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "until": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "rooms": ROOMS_SCHEMA,
                "expand": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_EXPANDED_CARDS,
                    "default": 3,
                    "description": "Expand the first N results as full visible cards.",
                },
                "with_trajectory": {
                    "type": "boolean",
                    "default": False,
                    "description": "Attach minimal root-to-hit canonical trajectory via card_nodes.",
                },
            },
            "required": ["viewer", "query"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "neroli_card",
        "title": "Read a Neroli card",
        "description": (
            "Read one visible Neroli event card. Private text and verbatim raw "
            "conversation nodes are included only when viewer owns that room."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "card_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "include_raw": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include verbatim raw transcript nodes for an owning viewer.",
                },
                "include_turns": {
                    "type": "boolean",
                    "default": False,
                    "description": "Deprecated alias for include_raw.",
                },
                "raw_context_turns": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_RAW_CONTEXT_TURNS,
                    "default": 0,
                    "description": "Extend N context turns before and after the card when include_raw=true.",
                },
            },
            "required": ["viewer", "card_id"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "neroli_session_context",
        "title": "Read surrounding cards",
        "description": (
            "Read visible sibling cards in chronological order from the same "
            "conversation tree or session around/before one anchor card."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "card_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 12},
                "direction": {
                    "type": "string",
                    "enum": ["around", "before"],
                    "default": "around",
                },
                "expand": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_EXPANDED_CARDS,
                    "default": 3,
                    "description": "Expand up to N cards in narrative order.",
                },
            },
            "required": ["viewer", "card_id"],
            "additionalProperties": False,
        },
        "annotations": dict(_READ_ONLY_ANNOTATIONS),
    },
    {
        "name": "neroli_wander",
        "title": "Wander through older Neroli cards",
        "description": (
            "Surface older visible cards, preferring least-accessed cards and "
            "optionally accepting a deterministic PRNG seed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 3},
                "seed": {"type": "integer", "description": "Optional deterministic sampling seed."},
                "expand": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_EXPANDED_CARDS,
                    "default": 3,
                },
            },
            "required": ["viewer"],
            "additionalProperties": False,
        },
        "annotations": dict(_WANDER_ANNOTATIONS),
    },
    {
        "name": "neroli_recent",
        "title": "Browse Neroli cards by time",
        "description": (
            "List visible cards in a time range (or recent hours window), newest first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "viewer": VIEWER_SCHEMA,
                "since": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "until": {"type": "string", "maxLength": 64, "description": TIME_INPUT_DESCRIPTION},
                "hours": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 720,
                    "description": "Relative lookback window in hours when since is omitted.",
                },
                "rooms": ROOMS_SCHEMA,
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 40},
                "expand": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": MAX_EXPANDED_CARDS,
                    "default": 3,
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


def _optional_text(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise ToolInputError(f"{key} must be a string of at most 64 characters")
    return value or None


def _optional_time(arguments: dict[str, Any], key: str) -> str | None:
    value = _optional_text(arguments, key)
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


def _clip(
    value: str,
    field: str,
    truncated: list[str],
    *,
    maximum: int = MAX_CARD_FIELD_CHARS,
) -> str:
    if len(value) <= maximum:
        return value
    truncated.append(field)
    return value[:maximum] + "\n…[truncated by Neroli MCP]"


def _card_ref_payload(item: retrieval.CardHit | retrieval.CardDetail) -> dict[str, Any]:
    payload = {
        "card_id": item.card_id,
        "timestamp": item.timestamp,
        "local_time": item.local_time,
        "room": item.room,
        "headline": item.headline,
    }
    if isinstance(item, retrieval.CardHit):
        payload["why"] = item.why
    else:
        payload["turn_start"] = item.turn_start
        payload["turn_end"] = item.turn_end
    return payload


def _card_detail_payload(card: retrieval.CardDetail) -> dict[str, Any]:
    truncated: list[str] = []
    payload: dict[str, Any] = {
        "card_id": card.card_id,
        "session_id": card.session_id,
        "timestamp": card.timestamp,
        "local_time": card.local_time,
        "room": card.room,
        "headline": _clip(card.headline, "headline", truncated),
        "share": _clip(card.share, "share", truncated),
        "private": _clip(card.private, "private", truncated),
        "tags": list(card.tags),
        "turn_start": card.turn_start,
        "turn_end": card.turn_end,
        "source": card.source,
        "truncated_fields": truncated,
    }
    return payload


def _expanded_payloads(
    conn: sqlite3.Connection,
    refs: list[retrieval.CardHit] | list[retrieval.CardDetail],
    view: View,
    count: int,
) -> list[dict[str, Any]]:
    expanded: list[dict[str, Any]] = []
    for ref in refs[:count]:
        detail = (
            ref
            if isinstance(ref, retrieval.CardDetail)
            else retrieval.card(conn, view, ref.card_id)
        )
        if detail is not None:
            expanded.append(_card_detail_payload(detail))
    return expanded


def _raw_turns_payload(turns: list[retrieval.RawTurn]) -> tuple[list[dict[str, Any]], bool]:
    payloads: list[dict[str, Any]] = []
    used = 0
    truncated = False
    for turn in turns:
        remaining = MAX_RAW_CHARS - used
        if remaining <= 0:
            truncated = True
            break
        text = turn.text
        if len(text) > min(MAX_CARD_FIELD_CHARS, remaining):
            text = (
                text[: min(MAX_CARD_FIELD_CHARS, remaining)]
                + "\n…[truncated by Neroli MCP]"
            )
            truncated = True
        used += len(text)
        payloads.append(
            {
                "round": turn.round,
                "speaker": turn.speaker,
                "timestamp": turn.timestamp,
                "local_time": turn.local_time,
                "node_id": turn.node_id,
                "text": text,
            }
        )
    return payloads, truncated


def _trajectory_payload(traj: retrieval.Trajectory | None) -> dict[str, Any] | None:
    if traj is None:
        return None
    return {
        "root_node_id": traj.root_node_id,
        "tree_hit_count": traj.tree_hit_count,
        "hit_card_ids": list(traj.hit_card_ids),
        "cards": [_card_detail_payload(c) for c in traj.cards],
        "nodes": [
            {
                "node_id": n.node_id,
                "parent_node_id": n.parent_node_id,
                "room": n.room,
                "occurred_at": n.occurred_at,
                "role": n.role,
                "text": n.text,
                "card_ids": [c.card_id for c in n.cards],
            }
            for n in traj.nodes
        ],
    }


def _history_context_payload(item: dict[str, Any]) -> dict[str, Any]:
    truncated: list[str] = []
    payload = dict(item)
    for field, limit in (
        ("preview", MAX_HISTORY_PREVIEW_CHARS),
        ("snippet", MAX_CARD_FIELD_CHARS),
    ):
        value = payload.get(field)
        if isinstance(value, str):
            payload[field] = _clip(value, f"history.{field}", truncated, maximum=limit)
    payload["truncated_fields"] = truncated
    return payload


def _search_cards_resilient(
    conn: sqlite3.Connection,
    view: View,
    *,
    query: str,
    mode: str,
    limit: int,
    since: str | None,
    until: str | None,
    rooms: list[str] | None,
) -> tuple[list[retrieval.CardHit], str, str | None, dict[str, Any]]:
    diagnostics = retrieval.SearchDiagnostics()
    try:
        hits = retrieval.search(
            conn,
            view,
            query,
            mode=mode,
            limit=limit,
            since=since,
            until=until,
            rooms=rooms,
            diagnostics=diagnostics,
        )
        or_count = diagnostics.or_fallback_count
        tag_count = diagnostics.tag_fallback_count
        if mode == "semantic":
            search_mode = "semantic"
        elif or_count and tag_count:
            search_mode = "or_and_tag_fallback"
        elif or_count:
            search_mode = "or_fallback"
        elif tag_count:
            search_mode = "tag_fallback"
        else:
            search_mode = "exact_and"
        warning = None
        if or_count or tag_count:
            warning = (
                "Broader fallback added results "
                f"(OR={or_count}, tags={tag_count}); fallback results may not "
                "satisfy every query term."
            )
        return hits, search_mode, warning, {
            "query_terms": diagnostics.query_terms or [],
            "match_counts": {
                "exact_and": diagnostics.exact_and_count,
                "or_fallback": or_count,
                "tag_fallback": tag_count,
                "term_fallback": 0,
            },
        }
    except sqlite3.OperationalError as exc:
        _, flat_tokens = db._jieba_query_exprs(query)
        terms = list(dict.fromkeys(token for token in flat_tokens if token.strip()))
        if not terms:
            raise
        merged: list[retrieval.CardHit] = []
        seen: set[str] = set()
        term_errors: list[str] = []
        for term in terms:
            try:
                term_hits = retrieval.search(
                    conn,
                    view,
                    term,
                    mode=mode,
                    limit=limit,
                    since=since,
                    until=until,
                    rooms=rooms,
                )
            except sqlite3.OperationalError as term_exc:
                term_errors.append(f"{term}: {term_exc}")
                continue
            for hit in term_hits:
                if hit.card_id not in seen:
                    seen.add(hit.card_id)
                    merged.append(hit)
                    if len(merged) >= limit:
                        break
            if len(merged) >= limit:
                break
        warning = f"Card query degraded after {type(exc).__name__}: {exc}"
        if term_errors:
            warning += "; skipped terms: " + " | ".join(term_errors)
        return merged, "term_fallback", warning, {
            "query_terms": terms,
            "match_counts": {
                "exact_and": 0,
                "or_fallback": 0,
                "tag_fallback": 0,
                "term_fallback": len(merged),
            },
        }


def _viewer_notes(
    view: View,
    cfg: config.Config | None,
    *,
    is_recall: bool = False,
    history_room_passed: bool = False,
    raw_unavailable: str | None = None,
) -> list[str]:
    notes: list[str] = []
    if cfg is not None:
        unknown = view.unknown(cfg)
        if unknown:
            names = ", ".join(unknown)
            notes.append(f"{names} 不是已注册房间，已按只看 share 处理。")
        if is_recall and not view.covers_all_rooms(cfg):
            notes.append(
                '当前视角不含其他房间原文；如需检索或查看指定房间原文，请显式传对应房间 viewer（如 "den"）或 "*"。'
            )
    if history_room_passed:
        notes.append(
            "history_room 参数已废弃并被忽略；历史检索与卡片共享同一 viewer 视角（可用 rooms 收窄范围）。"
        )
    if raw_unavailable:
        notes.append(
            '当前视角不含该房间原文；如需检索或查看指定房间原文，请显式传对应房间 viewer（如 "den"）或 "*"。'
        )
    return notes


def _center_window(items: list[Any], center: int, size: int) -> tuple[int, list[Any]]:
    if size <= 0 or not items:
        return 0, []
    start = max(0, center - size // 2)
    end = min(len(items), start + size)
    start = max(0, end - size)
    return start, items[start:end]


def _handle_search_or_recall(
    conn: sqlite3.Connection,
    view: View,
    name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    allowed = {
        "viewer", "query", "mode", "limit", "since",
        "until", "rooms", "expand", "with_trajectory",
    }
    if name == "neroli_recall":
        allowed |= {"history_limit", "history_room"}
    _reject_unknown(arguments, allowed)

    query = _required_text(arguments, "query", maximum=MAX_QUERY_CHARS)
    mode = arguments.get("mode", "keyword")
    if mode not in {"keyword", "semantic", "auto"}:
        raise ToolInputError("mode must be 'keyword', 'semantic', or 'auto'")
    limit = _optional_int(arguments, "limit", default=8, minimum=1, maximum=20)
    expand = _optional_int(
        arguments, "expand", default=3, minimum=0, maximum=MAX_EXPANDED_CARDS
    )
    rooms = _optional_rooms(arguments)
    with_trajectory = _optional_bool(arguments, "with_trajectory", False)
    since, until = _time_range(arguments)

    hits, search_mode, warning, search_diagnostics = _search_cards_resilient(
        conn, view, query=query, mode=mode, limit=limit, since=since, until=until, rooms=rooms
    )
    traj_payload = (
        _trajectory_payload(retrieval.trajectory(conn, view, [h.card_id for h in hits]))
        if with_trajectory
        else None
    )
    card_payload: dict[str, Any] = {
        "query": query,
        "mode": mode,
        "count": len(hits),
        "search_mode": search_mode,
        "warning": warning,
        **search_diagnostics,
        "cards": [_card_ref_payload(item) for item in hits],
        "expanded_cards": _expanded_payloads(conn, hits, view, expand),
    }

    if name == "neroli_search":
        if with_trajectory:
            card_payload["trajectory"] = traj_payload
        card_payload["notes"] = _viewer_notes(view, cfg)
        return _tool_result(card_payload)

    history_room_raw = arguments.get("history_room")
    if history_room_raw is not None and (
        not isinstance(history_room_raw, str) or not history_room_raw.strip()
    ):
        raise ToolInputError("history_room must be a non-empty string if provided")
    history_limit = _optional_int(
        arguments, "history_limit", default=5, minimum=1, maximum=10
    )
    history_result = retrieval.history_search(
        conn, view, query, limit=history_limit, rooms=rooms
    )
    contexts = [_history_context_payload(item) for item in history_result["contexts"]]
    recall_payload: dict[str, Any] = {
        "query": query,
        "viewer": view.label(),
        "routes": ["cards", "home_history"],
        "card_search": card_payload,
        "history_search": {
            "view": view.label(),
            "rooms": rooms,
            "count": len(contexts),
            "has_more": history_result["has_more"],
            "contexts": contexts,
        },
        "notes": _viewer_notes(
            view, cfg, is_recall=True, history_room_passed=history_room_raw is not None
        ),
    }
    if with_trajectory:
        recall_payload["trajectory"] = traj_payload
    return _tool_result(recall_payload)


def _handle_wander(
    conn: sqlite3.Connection,
    view: View,
    _name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    _reject_unknown(arguments, {"viewer", "limit", "seed", "expand"})
    limit = _optional_int(arguments, "limit", default=3, minimum=1, maximum=20)
    seed = _optional_int(arguments, "seed", default=None)
    expand = _optional_int(
        arguments, "expand", default=3, minimum=0, maximum=MAX_EXPANDED_CARDS
    )
    hits = retrieval.wander(conn, view, limit=limit, seed=seed)
    return _tool_result(
        {
            "count": len(hits),
            "cards": [_card_ref_payload(item) for item in hits],
            "expanded_cards": _expanded_payloads(conn, hits, view, expand),
            "notes": _viewer_notes(view, cfg),
        }
    )


def _handle_recent(
    conn: sqlite3.Connection,
    view: View,
    _name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    _reject_unknown(
        arguments, {"viewer", "since", "until", "hours", "rooms", "limit", "expand"}
    )
    since, until = _time_range(arguments)
    hours = _optional_int(arguments, "hours", default=None, minimum=1, maximum=720)
    rooms = _optional_rooms(arguments)
    limit = _optional_int(arguments, "limit", default=40, minimum=1, maximum=100)
    expand = _optional_int(
        arguments, "expand", default=3, minimum=0, maximum=MAX_EXPANDED_CARDS
    )
    hits = retrieval.recent(
        conn, view, since=since, until=until, hours=hours, limit=limit, rooms=rooms
    )
    return _tool_result(
        {
            "count": len(hits),
            "cards": [_card_ref_payload(item) for item in hits],
            "expanded_cards": _expanded_payloads(conn, hits, view, expand),
            "notes": _viewer_notes(view, cfg),
        }
    )


def _handle_card(
    conn: sqlite3.Connection,
    view: View,
    _name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    card_id = _required_text(arguments, "card_id", maximum=200)
    _reject_unknown(
        arguments,
        {"viewer", "card_id", "include_raw", "include_turns", "raw_context_turns"},
    )
    include_raw = _optional_bool(arguments, "include_raw", False)
    include_turns = _optional_bool(arguments, "include_turns", False)
    raw_context_turns = _optional_int(
        arguments, "raw_context_turns", default=0, minimum=0, maximum=MAX_RAW_CONTEXT_TURNS
    )
    want_raw = include_raw or include_turns
    card_obj = retrieval.card(
        conn, view, card_id, include_raw=want_raw, raw_context_turns=raw_context_turns
    )
    if card_obj is None:
        return _tool_error("card not found or not visible")
    payload = _card_detail_payload(card_obj)
    if want_raw:
        if card_obj.raw is None:
            payload["raw"] = None
            payload["raw_unavailable"] = card_obj.raw_unavailable
            if include_turns:
                payload["turns"] = None
                payload["turns_unavailable"] = card_obj.raw_unavailable
        else:
            raw_items, truncated = _raw_turns_payload(card_obj.raw)
            payload["raw"] = raw_items
            payload["raw_truncated"] = truncated
            if include_turns:
                payload["turns"] = raw_items
                payload["turns_truncated"] = truncated
    payload["notes"] = _viewer_notes(
        view, cfg, raw_unavailable=card_obj.raw_unavailable if want_raw else None
    )
    return _tool_result(payload)


def _handle_session_context(
    conn: sqlite3.Connection,
    view: View,
    _name: str,
    arguments: dict[str, Any],
    cfg: config.Config | None,
) -> dict[str, Any]:
    card_id = _required_text(arguments, "card_id", maximum=200)
    _reject_unknown(arguments, {"viewer", "card_id", "limit", "direction", "expand"})
    direction = arguments.get("direction", "around")
    if direction not in {"around", "before"}:
        raise ToolInputError("direction must be 'around' or 'before'")
    limit = _optional_int(arguments, "limit", default=12, minimum=1, maximum=30)
    expand = _optional_int(
        arguments, "expand", default=3, minimum=0, maximum=MAX_EXPANDED_CARDS
    )
    cards = retrieval.card_siblings(conn, view, card_id, direction=direction, limit=None)
    if cards is None:
        return _tool_error("card not found or not visible")
    if direction == "around":
        selected_index = next(
            (idx for idx, item in enumerate(cards) if item.card_id == card_id),
            0,
        )
        start, window = _center_window(cards, selected_index, limit)
        _, expand_cards = _center_window(window, selected_index - start, expand)
    else:
        selected_index = None
        window = cards[-limit:] if len(cards) > limit else cards
        start = max(0, len(cards) - len(window))
        expand_cards = window[-expand:] if expand else []

    return _tool_result(
        {
            "card_id": card_id,
            "direction": direction,
            "total_cards": len(cards),
            "window_start": start,
            "selected_index": selected_index,
            "cards": [
                {**_card_ref_payload(item), "selected": item.card_id == card_id}
                for item in window
            ],
            "expanded_cards": _expanded_payloads(conn, expand_cards, view, len(expand_cards)),
            "notes": _viewer_notes(view, cfg),
        }
    )


_TOOL_HANDLERS = {
    "neroli_recall": _handle_search_or_recall,
    "neroli_search": _handle_search_or_recall,
    "neroli_wander": _handle_wander,
    "neroli_recent": _handle_recent,
    "neroli_card": _handle_card,
    "neroli_session_context": _handle_session_context,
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


def _tool_result(payload: Any) -> dict[str, Any]:
    return {
        "structuredContent": payload,
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            }
        ],
    }


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "isError": True,
        "structuredContent": {"error": {"message": message}},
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
                    "Neroli tools are read-only and view-first. Pass viewer as a room "
                    "name, list of rooms, or '*' across all tools; pass rooms to narrow "
                    "results without widening visibility. Use neroli_recall for cards + "
                    "canonical history, neroli_search for card discovery, neroli_card "
                    "with include_raw for room-owned raw transcript nodes, and "
                    "neroli_session_context for surrounding sibling cards."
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
