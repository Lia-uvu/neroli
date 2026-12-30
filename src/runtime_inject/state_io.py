"""Local state, ledger, transcript, structure, and latency log I/O for runtime_inject."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
from typing import Any

import config

from .core import (
    ContextMessage,
    ConversationLedger,
    extract_transcript_image_paths,
    extract_user_request_text,
    slice_recent_turns,
)

__all__ = [
    "MAX_TRACKED_CONVERSATIONS",
    "append_latency_log",
    "atomic_write_json",
    "load_ledger",
    "load_structure_text",
    "read_recent_transcript_messages",
    "save_ledger",
]

MAX_TRACKED_CONVERSATIONS = 50


def atomic_write_json(path: Path, data: Any, *, trailing_newline: bool = False) -> None:
    """Atomically write JSON data to ``path`` via sibling tempfile + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            if trailing_newline:
                fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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


def append_latency_log(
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
            media_paths = extract_transcript_image_paths(obj)
            if text or media_paths:
                parsed.append(
                    ContextMessage(
                        role="user",
                        text=text,
                        step_index=step_index,
                        media_paths=media_paths,
                    )
                )
        elif entry_type == "PLANNER_RESPONSE":
            text = content.strip()
            if text:
                parsed.append(ContextMessage(role="assistant", text=text, step_index=step_index))

    return slice_recent_turns(parsed, max_turns)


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

        atomic_write_json(state_file, raw_map)
    except OSError:
        return


