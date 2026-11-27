"""Antigravity (agy) transcript JSONL -> source-neutral conversation-tree adapter.

Reads Antigravity's read-only conversation summary index to find top-level
interactive conversations belonging to a configured room's workspace directory,
then translates each conversation's ``transcript_full.jsonl`` (falling back to
``transcript.jsonl``) into a deterministic ``neroli-conversation-tree-v1``
envelope.

Only completed (``status == "DONE"``) portable user/assistant messages are
emitted; tool calls, tool results, thinking traces, and runtime system events
stay in Antigravity's native logs.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

SOURCE = "agy"
DEFAULT_AGY_HOME = Path("~/.gemini/antigravity")


def _uri_to_path(uri: str) -> Path | None:
    if not isinstance(uri, str) or not uri.strip():
        return None
    parsed = urlparse(uri.strip())
    if parsed.scheme == "file":
        raw_path = unquote(parsed.path)
        return Path(raw_path).resolve(strict=False) if raw_path else None
    if not parsed.scheme:
        return Path(uri.strip()).expanduser().resolve(strict=False)
    return None


def _matches_workspace(workspace_uris_raw: str, target_dir: Path) -> bool:
    if not workspace_uris_raw:
        return False
    try:
        uris = json.loads(workspace_uris_raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(uris, list):
        return False
    target_resolved = target_dir.expanduser().resolve(strict=False)
    for uri in uris:
        candidate = _uri_to_path(uri)
        if candidate is not None and candidate == target_resolved:
            return True
    return False


def _transcript_path(agy_home: Path, conversation_id: str) -> Path | None:
    logs_dir = agy_home / "brain" / conversation_id / ".system_generated" / "logs"
    full = logs_dir / "transcript_full.jsonl"
    if full.is_file():
        return full
    compact = logs_dir / "transcript.jsonl"
    if compact.is_file():
        return compact
    return None


def discover_agy_transcripts(
    agy_home: Path,
    workspace_dir: Path,
) -> list[tuple[str, Path]]:
    """Return sorted ``(conversation_id, transcript_path)`` pairs for one workspace.

    Opens ``conversation_summaries.db`` strictly read-only and skips subagents
    (``parent_conversation_id != ""`` or ``nesting_depth > 0``) and headless CLI
    runs (``CORTEX_TRAJECTORY_SOURCE_CLI``).
    """
    home = agy_home.expanduser()
    summary_db = home / "conversation_summaries.db"
    if not summary_db.is_file():
        raise FileNotFoundError(f"Antigravity summary DB not found: {summary_db}")

    conn = sqlite3.connect(f"file:{summary_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(
            """
            SELECT conversation_id, workspace_uris, parent_conversation_id,
                   nesting_depth, source
            FROM conversation_summaries
            ORDER BY conversation_id
            """
        ).fetchall()
    finally:
        conn.close()

    matched: list[tuple[str, Path]] = []
    for row in rows:
        if (row["parent_conversation_id"] or "").strip():
            continue
        if int(row["nesting_depth"] or 0) > 0:
            continue
        if (row["source"] or "").strip() == "CORTEX_TRAJECTORY_SOURCE_CLI":
            continue
        if not _matches_workspace(row["workspace_uris"] or "", workspace_dir):
            continue
        cid = (row["conversation_id"] or "").strip()
        if not cid:
            continue
        tpath = _transcript_path(home, cid)
        if tpath is not None:
            matched.append((cid, tpath))
    return sorted(matched, key=lambda item: item[0])


def _portable_role(step: dict[str, Any]) -> str | None:
    if step.get("status") != "DONE":
        return None
    step_type = step.get("type")
    step_source = step.get("source")
    if step_type == "USER_INPUT" and step_source == "USER_EXPLICIT":
        return "user"
    if step_type == "PLANNER_RESPONSE" and step_source == "MODEL":
        return "assistant"
    return None


def _string(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def export_agy_tree(
    conversations: Iterable[tuple[str, Path]],
    *,
    room: str,
    source: str = SOURCE,
) -> dict[str, Any]:
    """Translate Antigravity transcripts into one deterministic ``neroli-conversation-tree-v1`` envelope."""
    nodes: list[dict[str, Any]] = []
    observations: list[dict[str, Any]] = []
    seen_cids: set[str] = set()

    for conversation_id, transcript_path in sorted(
        conversations, key=lambda item: (item[0], str(item[1]))
    ):
        cid = conversation_id.strip()
        if not cid or cid in seen_cids:
            continue
        seen_cids.add(cid)

        path = Path(transcript_path)
        active_path: list[tuple[int, str]] = []
        last_occurred_at: str | None = None
        step_counts: dict[int, int] = {}

        with path.open("r", encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, 1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    step = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"invalid Antigravity JSONL at {path}:{line_no}"
                    ) from exc
                if not isinstance(step, dict):
                    continue

                role = _portable_role(step)
                if role is None:
                    continue
                text = _string(step.get("content"))
                if not text:
                    continue

                step_index = step.get("step_index")
                if not isinstance(step_index, int) or isinstance(step_index, bool):
                    continue
                occ = step_counts.get(step_index, 0) + 1
                step_counts[step_index] = occ
                native_node_id = (
                    f"{cid}:{step_index}" if occ == 1 else f"{cid}:{step_index}:r{occ}"
                )

                while active_path and active_path[-1][0] >= step_index:
                    active_path.pop()
                parent_node_id = active_path[-1][1] if active_path else None

                occurred_at = _string(step.get("created_at"))
                msg_payload: dict[str, Any] = {
                    "role": role,
                    "content": [{"type": "text", "text": text}],
                }
                model_name = _string(step.get("model"))
                if model_name:
                    msg_payload["model"] = model_name

                nodes.append(
                    {
                        "native_node_id": native_node_id,
                        "native_parent_node_id": parent_node_id,
                        "occurred_at": occurred_at,
                        "kind": "message",
                        "source_type": str(step.get("type")),
                        "message": msg_payload,
                    }
                )
                active_path.append((step_index, native_node_id))
                last_occurred_at = occurred_at

        if active_path:
            observations.append(
                {
                    "kind": "cursor",
                    "native_context_id": cid,
                    "native_node_id": active_path[-1][1],
                    "observed_at": last_occurred_at,
                }
            )

    return {
        "format": "neroli-conversation-tree-v1",
        "source": source,
        "room": room,
        "nodes": nodes,
        "observations": observations,
    }
