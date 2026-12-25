"""Asynchronous file-queue export and import for external card generators."""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import config
import gen_cards
import pipeline
import tree_topology
from config import Config, ModelProfile
from context import rebuild_context
from db import create_pipeline_run, record_model_call, room_for_session, source_for_session


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _has_fast_session_metadata(conn: sqlite3.Connection, session_id: str) -> bool:
    if conn.execute(
        "SELECT 1 FROM cards WHERE session_id = ? AND source IS NOT NULL LIMIT 1",
        (session_id,),
    ).fetchone() is not None:
        return True
    has_legacy_branches = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_card_branches'"
    ).fetchone() is not None
    if has_legacy_branches and conn.execute(
        "SELECT 1 FROM conversation_card_branches WHERE session_id = ? LIMIT 1",
        (session_id,),
    ).fetchone() is not None:
        return True
    return conn.execute(
        "SELECT 1 FROM turns WHERE session_id = ? LIMIT 1",
        (session_id,),
    ).fetchone() is not None


def _pending_session_ids(queue_dir: Path) -> set[str]:
    if not queue_dir.is_dir():
        return set()
    pending: set[str] = set()
    for meta_path in queue_dir.glob("*.meta.json"):
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("session_id"), str):
            pending.add(data["session_id"])
    return pending


def _unique_job_id(queue_dir: Path, session_id: str, start_round: int, end_round: int) -> str:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{session_id[:8]}-r{start_round}-{end_round}"
    candidate = base
    seq = 2
    while (queue_dir / f"{candidate}.meta.json").exists():
        candidate = f"{base}-{seq}"
        seq += 1
    return candidate


def _resolve_export_profile(
    cfg: Config,
    *,
    profile_name: str | None,
    source: str | None,
    room: str,
) -> ModelProfile:
    if profile_name:
        return cfg.model_profile(profile_name)
    return cfg.card_profile_for(source, room)


def _queue_dirs_for_import(
    cfg: Config,
    *,
    profile_name: str | None = None,
    queue_dir: Path | None = None,
) -> list[Path]:
    if queue_dir is not None:
        return [queue_dir]
    if profile_name is not None:
        profile = cfg.model_profile(profile_name)
        if profile.provider != "queue" or profile.queue_dir is None:
            raise ValueError(
                f"model profile {profile.name!r} does not configure provider='queue' with queue_dir"
            )
        return [profile.queue_dir]
    dirs: list[Path] = []
    seen: set[Path] = set()
    for profile in cfg.model_profiles:
        if profile.provider == "queue" and profile.queue_dir is not None:
            if profile.queue_dir not in seen:
                seen.add(profile.queue_dir)
                dirs.append(profile.queue_dir)
    return dirs


def has_completed_jobs(
    cfg: Config | None = None,
    *,
    profile_name: str | None = None,
    queue_dir: Path | None = None,
) -> bool:
    """Return True if any queue directory contains a completed ``<job_id>.json`` pair."""
    active_cfg = cfg or config.load()
    for qdir in _queue_dirs_for_import(
        active_cfg, profile_name=profile_name, queue_dir=queue_dir
    ):
        if not qdir.is_dir():
            continue
        for meta_path in sorted(qdir.glob("*.meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get("kind") not in (None, "card"):
                continue
            job_id = meta_path.name[: -len(".meta.json")]
            if (qdir / f"{job_id}.json").is_file():
                return True
    return False


def export_card_jobs(
    conn: sqlite3.Connection,
    *,
    cfg: Config | None = None,
    profile_name: str | None = None,
    queue_dir: Path | None = None,
    session_ids: Sequence[str] | None = None,
    max_jobs: int | None = None,
    respect_threshold: bool = True,
) -> list[dict[str, Any]]:
    """Export leading single-window card generation jobs to ``queue_dir``."""
    active_cfg = cfg or config.load()
    card_settings = pipeline._card_gen_settings(active_cfg)
    limit = (
        max_jobs
        if max_jobs is not None
        else int(card_settings.get("max_sessions_per_trigger", 5))
    )
    if limit <= 0:
        return []

    if profile_name is not None:
        explicit_profile = active_cfg.model_profile(profile_name)
        if explicit_profile.provider != "queue" and queue_dir is None:
            raise ValueError(
                f"model profile {explicit_profile.name!r} has provider={explicit_profile.provider!r}; "
                "select a provider='queue' profile or pass --queue-dir"
            )

    candidates: list[tuple[str, str, str | None, ModelProfile, Path]] = []
    all_branches: dict[str, tree_topology.TreeBranch] | None = None
    if session_ids is not None:
        for sid in session_ids:
            if all_branches is None and not _has_fast_session_metadata(conn, sid):
                all_branches = tree_topology.decompose_forest(conn)
            room = room_for_session(
                conn, sid, cfg=active_cfg, branches_by_id=all_branches
            )
            if not room:
                raise ValueError(
                    f"cannot resolve room for session {sid!r}; refusing default-room fallback"
                )
            source = source_for_session(
                conn, sid, cfg=active_cfg, branches_by_id=all_branches
            )
            profile = _resolve_export_profile(
                active_cfg, profile_name=profile_name, source=source, room=room
            )
            if profile_name is None and queue_dir is None and profile.provider != "queue":
                continue
            dest = queue_dir or profile.queue_dir
            if dest is None:
                raise ValueError(
                    f"no queue_dir configured for profile {profile.name!r}; pass --queue-dir"
                )
            candidates.append((sid, room, source, profile, dest))
    else:
        for item in pipeline._sessions_needing_update_details(conn, cfg=active_cfg):
            sid = item["session_id"]
            room = item["room"]
            source = item.get("source")
            profile = _resolve_export_profile(
                active_cfg, profile_name=profile_name, source=source, room=room
            )
            if profile.provider != "queue":
                continue
            dest = queue_dir or profile.queue_dir
            if dest is None:
                continue
            candidates.append((sid, room, source, profile, dest))
        if not candidates:
            return []
        if respect_threshold:
            ok, _reason = pipeline.check_card_gen_threshold(conn, cfg=active_cfg)
            if not ok:
                return []

    pending_by_dir: dict[Path, set[str]] = {}
    forest_by_scope: dict[tuple[str, str], dict[str, tree_topology.TreeBranch]] = {}
    exported: list[dict[str, Any]] = []
    for sid, room, source, profile, dest in candidates:
        if len(exported) >= limit:
            break
        pending = pending_by_dir.get(dest)
        if pending is None:
            pending = _pending_session_ids(dest)
            pending_by_dir[dest] = pending
        if sid in pending:
            continue

        if all_branches is not None:
            branches_for_sid: dict[str, tree_topology.TreeBranch] | None = all_branches
        elif source and source != "legacy":
            scope_key = (source, room)
            branches_for_sid = forest_by_scope.get(scope_key)
            if branches_for_sid is None:
                branches_for_sid = tree_topology.decompose_forest(
                    conn, source_rooms=[scope_key]
                )
                forest_by_scope[scope_key] = branches_for_sid
        else:
            branches_for_sid = None

        prepared = gen_cards.prepare_session_tail_window(
            conn,
            sid,
            room,
            allow_noop=True,
            build_prompt=True,
            cfg=active_cfg,
            source=source,
            branches_by_id=branches_for_sid,
        )
        if prepared is None or prepared.prompt is None:
            continue

        dest.mkdir(parents=True, exist_ok=True)
        job_id = _unique_job_id(
            dest, sid, prepared.plan.context_start_round, prepared.window_end_round
        )
        prompt_path = dest / f"{job_id}.prompt.md"
        meta_path = dest / f"{job_id}.meta.json"
        meta = {
            "job_id": job_id,
            "session_id": sid,
            "room": room,
            "source": prepared.card_source,
            "profile": profile.name,
            "model": profile.model,
            "expected_tail_card_id": prepared.plan.owned_tail_card_id,
            "context_start_round": prepared.plan.context_start_round,
            "window_end_round": prepared.window_end_round,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        _atomic_write_text(prompt_path, prepared.prompt + "\n")
        _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        pending.add(sid)
        exported.append(
            {
                **meta,
                "queue_dir": str(dest),
                "meta_path": str(meta_path),
                "prompt_path": str(prompt_path),
            }
        )
    return exported


def _unlink_job_files(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def import_card_jobs(
    conn: sqlite3.Connection,
    *,
    cfg: Config | None = None,
    profile_name: str | None = None,
    queue_dir: Path | None = None,
    no_index: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """Validate and commit completed ``<job_id>.json`` outputs from queue directories."""
    active_cfg = cfg or config.load()
    qdirs = _queue_dirs_for_import(
        active_cfg, profile_name=profile_name, queue_dir=queue_dir
    )

    imported: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    changed_rooms: set[str] = set()
    run_ids_by_model: dict[str, str] = {}

    def _run_id_for(model_name: str) -> str:
        rid = run_ids_by_model.get(model_name)
        if rid is None:
            rid = create_pipeline_run(conn, model_name, None, [])
            run_ids_by_model[model_name] = rid
        return rid

    for qdir in qdirs:
        if not qdir.is_dir():
            continue
        for meta_path in sorted(qdir.glob("*.meta.json")):
            file_job_id = meta_path.name[: -len(".meta.json")]
            result_path = qdir / f"{file_job_id}.json"
            prompt_path = qdir / f"{file_job_id}.prompt.md"
            if not result_path.is_file():
                continue

            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    raise ValueError("meta.json root must be an object")
                if meta.get("kind") not in (None, "card"):
                    continue
                job_id = str(meta.get("job_id") or file_job_id)
                session_id = str(meta["session_id"])
                room = str(meta["room"])
                model_name = str(meta.get("model") or meta.get("profile") or "queue")
                window_end_round = int(meta["window_end_round"])
            except (OSError, ValueError, KeyError, TypeError) as exc:
                failed.append({"job_id": file_job_id, "error": f"invalid job metadata: {exc}"})
                continue

            try:
                raw_text = result_path.read_text(encoding="utf-8")
            except OSError as exc:
                failed.append({"job_id": job_id, "session_id": session_id, "room": room, "error": str(exc)})
                continue

            meta_source = str(meta["source"]) if meta.get("source") else None
            prepared = gen_cards.prepare_session_tail_window(
                conn,
                session_id,
                room,
                allow_noop=False,
                build_prompt=False,
                cfg=active_cfg,
                source=meta_source,
            )
            if prepared is None or prepared.plan.owned_tail_card_id != meta.get("expected_tail_card_id"):
                stale.append(
                    {
                        "job_id": job_id,
                        "session_id": session_id,
                        "room": room,
                        "reason": "tail_changed",
                    }
                )
                _unlink_job_files(meta_path, prompt_path, result_path)
                continue

            if prompt_path.is_file():
                prompt_text = prompt_path.read_text(encoding="utf-8")
            else:
                prompt_text = f"session={session_id}"

            cards = gen_cards.parse_cards(raw_text)
            run_id = _run_id_for(model_name)
            parse_error = None if cards else "model output contained no parseable cards"
            audit_meta = {
                "window": 1,
                "attempt": 1,
                "status": "success" if cards else "error",
                "returncode": 0,
                "parse_error": parse_error,
                "cards": cards if cards else [],
                "job_id": job_id,
                "queue_dir": str(qdir),
            }
            record_model_call(
                conn,
                run_id,
                "gen_cards_attempt" if cards else "gen_cards_attempt_error",
                prompt_text,
                raw_text,
                audit_meta,
                session_id=session_id,
            )
            conn.commit()

            if not cards:
                failed.append(
                    {
                        "job_id": job_id,
                        "session_id": session_id,
                        "room": room,
                        "error": parse_error,
                    }
                )
                continue

            window_messages = [
                m for m in prepared.messages if m.round <= window_end_round
            ] or prepared.messages
            try:
                committed = gen_cards.commit_session_cards(
                    conn,
                    run_id,
                    session_id,
                    room,
                    prepared.card_source,
                    model_name,
                    prepared.plan,
                    prepared.branch,
                    window_messages,
                    cards,
                    window_end_round=window_end_round,
                )
            except Exception as exc:
                conn.rollback()
                record_model_call(
                    conn,
                    run_id,
                    "gen_cards_attempt_error",
                    prompt_text,
                    raw_text,
                    {"job_id": job_id, "queue_dir": str(qdir), "commit_error": str(exc)},
                    session_id=session_id,
                )
                conn.commit()
                failed.append(
                    {
                        "job_id": job_id,
                        "session_id": session_id,
                        "room": room,
                        "error": str(exc),
                    }
                )
                continue

            _unlink_job_files(meta_path, prompt_path, result_path)
            changed_rooms.update(rebuild_context(conn, cfg=active_cfg))
            imported.append(
                {
                    "job_id": job_id,
                    "session_id": session_id,
                    "room": room,
                    "cards": len(committed),
                    "model": model_name,
                }
            )

    queued_last24: list[dict[str, Any]] = []
    if changed_rooms:
        import last24

        queued_last24 = last24.enqueue_changed_rooms(
            conn, sorted(changed_rooms), cfg=active_cfg
        )

    index_stats = None
    if imported and not no_index:
        index_stats = pipeline.finalize_card_updates(conn, cfg=active_cfg)

    result: dict[str, Any] = {"imported": imported, "stale": stale, "failed": failed}
    if queued_last24:
        result["last24_queued"] = queued_last24
    if index_stats is not None:
        result["index"] = index_stats
    return result
