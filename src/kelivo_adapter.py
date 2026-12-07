"""Kelivo backup archive -> source-neutral conversation-tree adapter.

Reads Kelivo SQLite backups (``database/kelivo.db`` inside ``.zip`` backups or
direct ``.db`` files) and normalizes the chosen assistant's conversations into
``neroli-conversation-tree-v1`` envelopes.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator

SOURCE = "kelivo"
ARCHIVE_OBSERVATION_KIND = "archive-root"
DEFAULT_ASSISTANT_NAME = "Claude"
DEFAULT_MODEL_FILTER = "claude"


@dataclass(frozen=True)
class KelivoTreeExport:
    envelope: dict[str, Any]
    report: dict[str, int | str | None]


@contextlib.contextmanager
def _open_kelivo_db(path: Path) -> Iterator[sqlite3.Connection]:
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            try:
                raw = zf.read("database/kelivo.db")
            except KeyError as exc:
                raise ValueError(f"missing database/kelivo.db inside {path}") from exc
        with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
            tmp.write(raw)
            tmp.flush()
            conn = sqlite3.connect(f"file:{tmp.name}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
            finally:
                conn.close()
        return

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _format_epoch_utc(value: Any, path: Path, where: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid Kelivo timestamp for {where} in {path}") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(dt.UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if not isinstance(value, (int, float)):
        raise ValueError(f"unsupported Kelivo timestamp {value!r} for {where} in {path}")
    seconds = float(value)
    if seconds > 1e14:
        seconds /= 1_000_000.0
    elif seconds > 1e11:
        seconds /= 1_000.0
    return dt.datetime.fromtimestamp(seconds, tz=dt.UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _resolve_assistant_id(
    conn: sqlite3.Connection,
    *,
    assistant_id: str | None,
    assistant_name: str,
    path: Path,
) -> str:
    rows = conn.execute("SELECT id, payload FROM assistant_rows").fetchall()
    if assistant_id is not None:
        if any(row["id"] == assistant_id for row in rows):
            return assistant_id
        raise ValueError(f"assistant_id {assistant_id!r} not found in {path}")

    matches: list[str] = []
    target = assistant_name.strip().lower()
    for row in rows:
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except ValueError:
            payload = {}
        name = str(payload.get("name") or "").strip().lower()
        if name == target:
            matches.append(row["id"])
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"no Kelivo assistant named {assistant_name!r} in {path}")
    raise ValueError(f"multiple Kelivo assistants named {assistant_name!r} in {path}: {matches}")


def _parse_version_selections(raw: str | None) -> dict[str, int]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, int):
            out[k] = v
    return out


def _is_allowed_assistant_model(model_id: str | None, model_substring: str | None) -> bool:
    if not model_substring:
        return True
    return isinstance(model_id, str) and model_substring.lower() in model_id.lower()


def _select_conversation_messages(
    rows: list[sqlite3.Row],
    selections: dict[str, int],
    *,
    model_substring: str | None,
) -> tuple[list[sqlite3.Row], int]:
    """Group rerolled slots by group_id, filter assistant models, and keep one per slot."""
    groups: list[tuple[str, list[sqlite3.Row]]] = []
    by_group: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        gid = row["group_id"] or row["id"]
        bucket = by_group.get(gid)
        if bucket is None:
            bucket = []
            by_group[gid] = bucket
            groups.append((gid, bucket))
        bucket.append(row)

    selected: list[sqlite3.Row] = []
    dropped_non_matching = 0
    for gid, bucket in groups:
        valid: list[sqlite3.Row] = []
        for row in bucket:
            if row["role"] == "assistant" and not _is_allowed_assistant_model(
                row["model_id"], model_substring
            ):
                dropped_non_matching += 1
                continue
            valid.append(row)
        if not valid:
            continue
        target_ver = selections.get(gid)
        chosen = next((row for row in valid if row["version"] == target_ver), None)
        if chosen is None:
            chosen = valid[-1]
        selected.append(chosen)
    return selected, dropped_non_matching


def _load_text_parts(conn: sqlite3.Connection, revision_ids: list[str]) -> dict[str, list[dict[str, str]]]:
    if not revision_ids:
        return {}
    out: dict[str, list[dict[str, str]]] = {}
    # Chunk to stay safely below SQLite's parameter limit.
    for offset in range(0, len(revision_ids), 500):
        chunk = revision_ids[offset : offset + 500]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT revision_id, payload
            FROM message_part_rows
            WHERE kind = 'text' AND revision_id IN ({placeholders})
            ORDER BY revision_id, ordinal
            """,
            chunk,
        ).fetchall()
        for row in rows:
            text = row["payload"]
            if isinstance(text, str) and text.strip():
                out.setdefault(row["revision_id"], []).append({"type": "text", "text": text})
    return out


def build_kelivo_tree(
    paths: Iterable[Path],
    *,
    room: str,
    source: str = SOURCE,
    assistant_id: str | None = None,
    assistant_name: str = DEFAULT_ASSISTANT_NAME,
    model_substring: str | None = DEFAULT_MODEL_FILTER,
) -> KelivoTreeExport:
    """Build one deterministic ``neroli-conversation-tree-v1`` envelope from Kelivo backups."""
    ordered_paths = sorted({Path(p) for p in paths}, key=str)
    if not ordered_paths:
        raise ValueError("at least one Kelivo backup path is required")

    conversations_seen = 0
    skipped_no_matching_assistant_msg = 0
    dropped_non_matching_messages = 0
    nodes_by_id: dict[str, dict[str, Any]] = {}
    observations_by_ctx: dict[str, dict[str, Any]] = {}

    for path in ordered_paths:
        with _open_kelivo_db(path) as conn:
            target_assistant_id = _resolve_assistant_id(
                conn, assistant_id=assistant_id, assistant_name=assistant_name, path=path
            )
            convs = conn.execute(
                """
                SELECT id, title, created_at, updated_at, version_selections_json
                FROM conversation_rows
                WHERE assistant_id = ?
                ORDER BY created_at, id
                """,
                (target_assistant_id,),
            ).fetchall()

            for conv in convs:
                conversations_seen += 1
                cid = conv["id"]
                msg_rows = conn.execute(
                    """
                    SELECT id, role, timestamp, model_id, provider_id,
                           message_order, version, group_id
                    FROM message_rows
                    WHERE conversation_id = ?
                    ORDER BY message_order, version, id
                    """,
                    (cid,),
                ).fetchall()
                selections = _parse_version_selections(conv["version_selections_json"])
                selected, dropped = _select_conversation_messages(
                    msg_rows, selections, model_substring=model_substring
                )
                dropped_non_matching_messages += dropped
                if not any(row["role"] == "assistant" for row in selected):
                    skipped_no_matching_assistant_msg += 1
                    continue

                parts_by_rev = _load_text_parts(conn, [row["id"] for row in selected])
                prev_node_id: str | None = None
                root_node_id: str | None = None
                last_occurred: str | None = None

                for row in selected:
                    nid = row["id"]
                    occurred_at = _format_epoch_utc(row["timestamp"], path, f"message {nid!r}")
                    if occurred_at:
                        last_occurred = occurred_at
                    blocks = parts_by_rev.get(nid, [])
                    role = row["role"]
                    node: dict[str, Any] = {
                        "native_node_id": nid,
                        "native_parent_node_id": prev_node_id,
                        "occurred_at": occurred_at,
                        "kind": "message" if (role in ("user", "assistant") and blocks) else "event",
                        "source_type": f"kelivo:{role}",
                    }
                    if node["kind"] == "message":
                        msg_obj: dict[str, Any] = {"role": role, "content": blocks}
                        if isinstance(row["provider_id"], str) and row["provider_id"].strip():
                            msg_obj["provider"] = row["provider_id"].strip()
                        if isinstance(row["model_id"], str) and row["model_id"].strip():
                            msg_obj["model"] = row["model_id"].strip()
                        node["message"] = msg_obj

                    existing = nodes_by_id.get(nid)
                    if existing is not None and existing != node:
                        raise ValueError(f"conflicting Kelivo message {nid!r} across backups in {path}")
                    nodes_by_id[nid] = node
                    if root_node_id is None:
                        root_node_id = nid
                    prev_node_id = nid

                observed_at = (
                    _format_epoch_utc(conv["updated_at"], path, f"conversation {cid!r}")
                    or last_occurred
                )
                if root_node_id is not None and observed_at is not None:
                    payload: dict[str, Any] = {"archive": "kelivo"}
                    if isinstance(conv["title"], str) and conv["title"].strip():
                        payload["title"] = conv["title"].strip()
                    observations_by_ctx[cid] = {
                        "native_context_id": cid,
                        "kind": ARCHIVE_OBSERVATION_KIND,
                        "native_node_id": root_node_id,
                        "observed_at": observed_at,
                        "payload": payload,
                    }

    nodes = sorted(
        nodes_by_id.values(),
        key=lambda item: (item.get("occurred_at") or "", item["native_node_id"]),
    )
    observations = [observations_by_ctx[k] for k in sorted(observations_by_ctx)]
    occurred = [n["occurred_at"] for n in nodes if n.get("occurred_at")]
    envelope = {
        "format": "neroli-conversation-tree-v1",
        "source": source,
        "room": room,
        "nodes": nodes,
        "observations": observations,
    }
    return KelivoTreeExport(
        envelope=envelope,
        report={
            "files": len(ordered_paths),
            "conversations_seen": conversations_seen,
            "contexts": len(observations),
            "skipped_non_claude_conversations": skipped_no_matching_assistant_msg,
            "dropped_non_claude_messages": dropped_non_matching_messages,
            "nodes": len(nodes),
            "roots": sum(1 for n in nodes if n["native_parent_node_id"] is None),
            "observations": len(observations),
            "first_occurred_at": min(occurred) if occurred else None,
            "last_occurred_at": max(occurred) if occurred else None,
        },
    )
