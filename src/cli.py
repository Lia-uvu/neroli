#!/usr/bin/env python3
"""Command-line interface for Neroli.

Supports clean subcommands (``ingest``, ``cards``, ``index``, ``last24``,
``curate``, ``history``, ``config``) alongside backward-compatible legacy flags
for Porch, launchd jobs, and existing scripts.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import config
from config import MEMORY, load_settings
from context import rebuild_context
from db import (
    DB,
    connect,
    create_pipeline_run,
    get_session_ids,
    ingest_conversation_tree,
    ingest_turns,
    rebuild_conversation_nodes_fts,
    reconcile_deleted_files,
    refresh_session_forks,
    room_for_session,
    save_source_cursors,
    select_changed_files_by_cursor,
    source_for_session,
)
from loaders import load_conversation_tree, load_sources_for_ingest, message_to_dict
from model import build_model, build_model_from_profile
from pipeline import (
    AutoCardsPartialError,
    _sessions_needing_update_details,
    auto_generate_cards,
    check_card_gen_threshold,
    finalize_card_updates,
    process_session,
    rebuild_index,
    reroom_cards,
    sessions_needing_update,
)
from policy import View, parse_view

SUBCOMMANDS = frozenset({"ingest", "cards", "index", "last24", "curate", "history", "config"})


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        try:
            parsed = shlex.split(value, comments=False, posix=True)
        except ValueError:
            parsed = []
        os.environ[key] = parsed[0] if parsed else value.strip().strip("\"'")


def default_inputs(cfg: config.Config | None = None) -> list[Path]:
    active_cfg = cfg or config.load()
    paths: list[Path] = []
    for src in active_cfg.sources(adapter="claude-code"):
        if src.path is not None and src.path.exists():
            paths.extend(src.path.glob("*.jsonl"))
    return sorted(paths, key=lambda path: path.stat().st_mtime)


def read_session_file(path: Path) -> list[str]:
    session_ids: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        session_ids.append(line.split()[0])
    return session_ids


def skip_processed_sessions(conn, session_ids: list[str]) -> list[str]:
    if not session_ids:
        return []
    placeholders = ",".join("?" for _ in session_ids)
    processed = {
        row["session_id"]
        for row in conn.execute(
            f"SELECT DISTINCT session_id FROM cards WHERE session_id IN ({placeholders})",
            session_ids,
        ).fetchall()
    }
    return [sid for sid in session_ids if sid not in processed]


def make_model(provider: str, model_name: str, args: argparse.Namespace):
    api_base_url = getattr(args, "api_base_url", None) or os.environ.get(
        "CLAUDE_MEMORY_API_BASE_URL"
    )
    return build_model(
        provider,
        model_name,
        api_base_url=api_base_url,
        api_key_env=getattr(args, "api_key_env", "CLAUDE_MEMORY_API_KEY"),
        temperature=getattr(args, "api_temperature", 0.0),
        max_tokens=getattr(args, "api_max_tokens", None),
        timeout=getattr(args, "api_timeout", 240.0),
        model_cmd=getattr(args, "model_cmd", None),
    )


def _add_model_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        default=None,
        help="Named model profile from settings.json -> model_profiles.",
    )
    parser.add_argument(
        "--provider",
        choices=["ollama", "api", "cli"],
        default=None,
        help="Override model provider (cli|api|ollama).",
    )
    parser.add_argument("--model", default=None, help="Override model name for the selected provider.")
    parser.add_argument("--model-cmd", default=None, help="Override command template for --provider cli.")
    parser.add_argument("--api-base-url", default=None, help="Override OpenAI-compatible API base URL.")
    parser.add_argument(
        "--api-key-env",
        default=None,
        help="Override environment variable containing the API key.",
    )
    parser.add_argument("--api-temperature", type=float, default=None, help="Override temperature for API calls.")
    parser.add_argument("--api-max-tokens", type=int, default=None, help="Override max_tokens for API calls.")
    parser.add_argument("--api-timeout", type=float, default=None, help="Override timeout in seconds.")


def _has_explicit_model_override(args: argparse.Namespace) -> bool:
    return any(
        getattr(args, attr, None) is not None
        for attr in ("profile", "provider", "model", "model_cmd")
    )


def _build_runner_for_profile(
    profile: config.ModelProfile,
    args: argparse.Namespace,
    *,
    allow_cli_override: bool = True,
    sandbox: str = "read-only",
    timeout: float | None = None,
    cwd: str | None = None,
    success_artifact: str | None = None,
):
    effective_timeout = (
        getattr(args, "api_timeout", None)
        if allow_cli_override and getattr(args, "api_timeout", None) is not None
        else timeout
    )
    if not allow_cli_override or not any(
        getattr(args, attr, None) is not None
        for attr in (
            "provider",
            "model",
            "model_cmd",
            "api_base_url",
            "api_key_env",
            "api_temperature",
            "api_max_tokens",
        )
    ):
        return build_model_from_profile(
            profile,
            sandbox=sandbox,
            timeout=effective_timeout,
            cwd=cwd,
            success_artifact=success_artifact,
        )

    merged = config.ModelProfile(
        name=profile.name,
        provider=getattr(args, "provider", None) or profile.provider,
        model=getattr(args, "model", None) or profile.model,
        cli_cmd=getattr(args, "model_cmd", None)
        if getattr(args, "model_cmd", None) is not None
        else profile.cli_cmd,
        reasoning_effort=profile.reasoning_effort,
        base_url=getattr(args, "api_base_url", None) or profile.base_url,
        api_key_env=getattr(args, "api_key_env", None) or profile.api_key_env,
        temperature=(
            getattr(args, "api_temperature", None)
            if getattr(args, "api_temperature", None) is not None
            else profile.temperature
        ),
        max_tokens=(
            getattr(args, "api_max_tokens", None)
            if getattr(args, "api_max_tokens", None) is not None
            else profile.max_tokens
        ),
        timeout=effective_timeout if effective_timeout is not None else profile.timeout,
    )
    return build_model_from_profile(
        merged,
        sandbox=sandbox,
        timeout=effective_timeout,
        cwd=cwd,
        success_artifact=success_artifact,
    )


def _card_model_resolver(args: argparse.Namespace, cfg: config.Config):
    """Return a (source, room) -> ModelRunner resolver honoring CLI overrides and per-source profiles."""
    cache: dict[str, Any] = {}
    explicit_profile_name = getattr(args, "profile", None)
    has_override = _has_explicit_model_override(args)

    def resolve(source: str | None, room: str | None):
        if explicit_profile_name:
            profile = cfg.model_profile(explicit_profile_name)
            key = f"override:{profile.name}"
        elif has_override:
            base_profile = cfg.card_profile_for(source, room)
            profile = base_profile
            key = f"override:{base_profile.name}"
        else:
            profile = cfg.card_profile_for(source, room)
            key = profile.name
        if key not in cache:
            cache[key] = _build_runner_for_profile(
                profile, args, allow_cli_override=has_override
            )
        return cache[key]

    return resolve


# ── Ingest helpers ───────────────────────────────────────────────────────────

def _dump_json(inputs: list[Path], out_path: Path, max_messages: int, cfg: config.Config) -> int:
    loaded_sources = load_sources_for_ingest(inputs, cfg=cfg)
    loaded = list(loaded_sources.messages)
    if max_messages > 0:
        loaded = loaded[-max_messages:]
    messages = [message_to_dict(msg) for msg in loaded]
    payload: object = messages
    if loaded_sources.conversation_trees:
        payload = {
            "messages": messages,
            "conversation_trees": [asdict(batch) for batch in loaded_sources.conversation_trees],
        }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out_path}")
    return 0


def _collect_claude_trees(
    paths: list[Path], cfg: config.Config
) -> list[Any]:
    from claude_code_adapter import export_claude_code_tree

    by_room: dict[str, list[Path]] = {}
    for path in paths:
        if path.suffix.lower() != ".jsonl":
            continue
        room = cfg.room_for_source_path(path)
        if room is None:
            raise ValueError(
                f"Claude Code tree input is outside configured project dirs: {path}"
            )
        by_room.setdefault(room, []).append(path)
    trees = []
    for room, room_paths in sorted(by_room.items()):
        envelope = export_claude_code_tree(room_paths, room=room)
        trees.append(
            load_conversation_tree(
                envelope, Path(f"claude-code-{room}-tree.json"), cfg=cfg
            )
        )
    return trees


def _collect_watched_agy_trees(
    conn,
    cfg: config.Config,
    *,
    scan_mode: bool,
) -> tuple[list[Any], list[tuple[str, str, dict[str, tuple[float, int]]]], bool]:
    """Discover and export changed ``agy`` transcripts using ``source_cursors``."""
    agy_sources = cfg.sources(adapter="agy", watch=True)
    if not agy_sources:
        return [], [], False

    from agy_adapter import discover_agy_transcripts, export_agy_tree

    use_incremental = bool(
        scan_mode
        and cfg.settings.get("watcher", load_settings().get("watcher", {})).get(
            "incremental_ingest", True
        )
    )
    trees = []
    cursor_updates: list[tuple[str, str, dict[str, tuple[float, int]]]] = []
    for src in agy_sources:
        if src.path is None or not src.path.expanduser().exists():
            continue
        for room_name in src.rooms:
            room_cfg = cfg.room(room_name)
            if room_cfg is None:
                continue
            convs = discover_agy_transcripts(src.path, room_cfg.dir)
            if not convs:
                continue
            if use_incremental:
                changed_paths, snapshot = select_changed_files_by_cursor(
                    conn, src.adapter, room_name, [tpath for _, tpath in convs]
                )
                cursor_updates.append((src.adapter, room_name, snapshot))
                changed_set = set(changed_paths)
                selected_convs = [(cid, tpath) for cid, tpath in convs if tpath in changed_set]
            else:
                selected_convs = convs
            if not selected_convs:
                continue
            envelope = export_agy_tree(selected_convs, room=room_name, source=src.adapter)
            trees.append(
                load_conversation_tree(
                    envelope, Path(f"agy-{room_name}-tree.json"), cfg=cfg
                )
            )
    return trees, cursor_updates, use_incremental


def _run_ingest(
    conn,
    cfg: config.Config,
    inputs: list[Path],
    *,
    scan_mode: bool,
    ingest_claude_tree: bool,
    db_path: Path,
    reconcile_deleted: bool = False,
) -> list[str]:
    all_scan_inputs = list(inputs)
    state_path = None
    new_mtimes = None
    tree_inputs = list(inputs)
    claude_cursors: list[tuple[str, str, dict[str, tuple[float, int]]]] = []
    use_incremental = bool(
        cfg.settings.get("watcher", load_settings().get("watcher", {})).get(
            "incremental_ingest", True
        )
    )
    if scan_mode and inputs and use_incremental:
        from incremental import load_state, save_state, select_incremental, state_path_for

        state_path = state_path_for(db_path)
        inputs, new_mtimes = select_incremental(conn, inputs, load_state(state_path))
        if ingest_claude_tree:
            by_room: dict[str, list[Path]] = {}
            for path in all_scan_inputs:
                room_name = cfg.room_for_source_path(path)
                if room_name:
                    by_room.setdefault(room_name, []).append(path)
            selected_tree: list[Path] = []
            for room_name, room_paths in sorted(by_room.items()):
                changed, snapshot = select_changed_files_by_cursor(
                    conn, "claude-code", room_name, room_paths
                )
                claude_cursors.append(("claude-code", room_name, snapshot))
                selected_tree.extend(changed)
            tree_inputs = selected_tree

    claude_trees = (
        _collect_claude_trees(tree_inputs, cfg)
        if ingest_claude_tree and tree_inputs
        else []
    )
    agy_trees, agy_cursors, agy_incremental = (
        _collect_watched_agy_trees(conn, cfg, scan_mode=scan_mode)
        if scan_mode
        else ([], [], False)
    )

    new_session_ids: list[str] = []
    if inputs or claude_trees or agy_trees:
        loaded = load_sources_for_ingest(inputs, cfg=cfg) if inputs else None
        all_messages = list(loaded.messages) if loaded is not None else []
        turn_messages = [
            msg
            for msg in all_messages
            if (src := cfg.source_for_path(getattr(msg, "source_file", None))) is None
            or src.cards
        ]
        if turn_messages:
            new_session_ids.extend(ingest_turns(conn, turn_messages))
        all_trees = [
            *(loaded.conversation_trees if loaded is not None else []),
            *claude_trees,
            *agy_trees,
        ]
        for tree in all_trees:
            new_session_ids.extend(
                ingest_conversation_tree(conn, tree, project_cards=False)
            )
        new_session_ids = sorted(set(new_session_ids))
        tree_nodes = sum(len(tree.nodes) for tree in all_trees)
        observations = sum(len(tree.observations) for tree in all_trees)
        print(
            f"loaded {len(all_messages)} messages + {tree_nodes} tree nodes + "
            f"{observations} observations; branches with new nodes: {len(new_session_ids)}"
        )
    elif new_mtimes is not None or agy_incremental or claude_cursors:
        print("no changed files since last ingest")

    if new_mtimes is not None and state_path is not None:
        save_state(state_path, new_mtimes)
    for adapter_name, room_name, snapshot in (*claude_cursors, *agy_cursors):
        save_source_cursors(conn, adapter_name, room_name, snapshot, prune_missing=True)

    if reconcile_deleted:
        project_dirs = [
            src.path for src in cfg.sources(adapter="claude-code") if src.path is not None
        ]
        pruned = reconcile_deleted_files(conn, project_dirs)
        if pruned:
            refresh_session_forks(conn)
            conn.commit()
            print(f"reconcile: removed {pruned} turns from deleted source files")

    return new_session_ids


# ── Pipeline stage handlers ──────────────────────────────────────────────────

def run_last24_summary(
    conn, args: argparse.Namespace, viewer: str | None = None, *, cfg: config.Config | None = None
) -> list[dict]:
    """Generate recent per-room last-24 summaries via configured agentic CLI."""
    import last24

    active_cfg = cfg or config.load()
    settings = active_cfg.settings or load_settings()
    l24_cfg = settings.get("last24_summary", {})
    if not l24_cfg.get("enabled", True):
        print("last24 summary skipped (settings.last24_summary.enabled=false)")
        return []
    direct = bool(getattr(args, "summarize_last24", False) or getattr(args, "summarize", False))
    explicit_profile = (
        active_cfg.model_profile(args.profile)
        if (direct and getattr(args, "profile", None))
        else None
    )
    default_profile = explicit_profile or active_cfg.profile_for_section(
        "last24_summary", "model_profile"
    )

    def _profile_for_room(room_name: str | None) -> config.ModelProfile:
        if explicit_profile is not None or not room_name:
            return default_profile
        room_cfg = active_cfg.room(room_name)
        if room_cfg is not None and room_cfg.last24_model:
            return active_cfg.model_profile(room_cfg.last24_model)
        return default_profile

    target_rooms = last24.enabled_rooms(viewer, cfg=active_cfg)
    provider_override = getattr(args, "provider", None) if direct else None
    explicit_queue_dir = getattr(args, "queue_dir", None) if direct else None
    if not target_rooms:
        effective_provider = provider_override or default_profile.provider
        if effective_provider not in ("cli", "queue"):
            raise RuntimeError("last24 summary requires provider=cli or provider=queue")
        return []
    timeout = float(l24_cfg.get("timeout_seconds", 900))

    def model_factory(cwd: str, *, room: str | None = None):
        prof = _profile_for_room(room)
        effective_provider = provider_override or prof.provider
        if effective_provider != "cli":
            raise RuntimeError("last24 summary requires provider=cli so recall and ./submit can run")
        return _build_runner_for_profile(
            prof,
            args,
            allow_cli_override=direct,
            sandbox="workspace-write",
            timeout=timeout,
            cwd=cwd,
            success_artifact="submission.json",
        )

    def _print_results(items: list[dict]) -> None:
        for result in items:
            if result.get("queued"):
                print(
                    f"last24 {result['room']}: queued ({result['job_id']} -> {result['queue_dir']})"
                )
                continue
            via = (
                "no-model"
                if not result["model"]
                else ("submit" if result.get("submitted") else "stdout-fallback")
            )
            print(f"last24 {result['room']}: {result['summary_chars']}字 [{via}]")

    queue_rooms: list[tuple[str, config.ModelProfile]] = []
    sync_rooms: list[str] = []
    for room_name in target_rooms:
        prof = _profile_for_room(room_name)
        effective_provider = provider_override or prof.provider
        if effective_provider == "queue":
            queue_rooms.append((room_name, prof))
        else:
            sync_rooms.append(room_name)

    results: list[dict] = []
    failures: list[tuple[str, Exception]] = []
    for room_name, prof in queue_rooms:
        try:
            results.append(
                last24.export_last24_job(
                    conn,
                    room_name,
                    prof,
                    db_path=args.db,
                    queue_dir=explicit_queue_dir,
                    cfg=active_cfg,
                )
            )
        except Exception as exc:
            failures.append((room_name, exc))

    if sync_rooms:
        try:
            results.extend(
                last24.run_summaries(
                    conn,
                    model_factory,
                    viewer=viewer,
                    db_path=args.db,
                    cfg=active_cfg,
                    rooms=sync_rooms,
                )
            )
        except last24.Last24SummaryError as exc:
            results.extend(exc.results)
            failures.extend(exc.failures)

    if failures:
        _print_results(results)
        for room_name, err in failures:
            print(f"last24 {room_name}: FAILED ({err})")
        detail = "; ".join(f"{r}: {e}" for r, e in failures)
        raise last24.Last24SummaryError(
            f"last24 summary failed for {len(failures)}/{len(target_rooms)} rooms ({detail})",
            results=results,
            failures=failures,
        )
    _print_results(results)
    return results


def _effective_card_profile(
    args: argparse.Namespace,
    cfg: config.Config,
    source: str | None,
    room: str,
) -> config.ModelProfile:
    explicit_profile = getattr(args, "profile", None)
    if explicit_profile:
        return cfg.model_profile(explicit_profile)
    return cfg.card_profile_for(source, room)


def _print_degraded_index(index_stats: object) -> None:
    if not isinstance(index_stats, dict):
        return
    resolve_status = (index_stats.get("resolve") or {}).get("status")
    pack_status = (index_stats.get("vector_index") or {}).get("status")
    if resolve_status == "resolve_failed" or pack_status == "pack_failed":
        print(f"rebuilt index: {index_stats}")


def _exec_card_jobs(conn, args: argparse.Namespace, cfg: config.Config) -> int:
    import card_queue

    rc = 0
    if getattr(args, "import_jobs", False):
        res = card_queue.import_card_jobs(
            conn,
            cfg=cfg,
            profile_name=getattr(args, "profile", None),
            queue_dir=getattr(args, "queue_dir", None),
            no_index=getattr(args, "no_index", False),
        )
        for item in res["imported"]:
            print(f"imported {item['job_id']} [{item['room']}] ({item['cards']} cards)")
        for item in res["stale"]:
            print(f"stale {item['job_id']} [{item['room']}] ({item['reason']})")
        for item in res["failed"]:
            print(f"FAILED {item['job_id']}: {item['error']}")
        if not (res["imported"] or res["stale"] or res["failed"]):
            print("import-jobs: no completed jobs")
        _print_degraded_index(res.get("index"))
        if res["failed"]:
            rc = 1

    if getattr(args, "export_jobs", False):
        session_ids: list[str] = list(getattr(args, "session_id", None) or [])
        if getattr(args, "session_file", None):
            session_ids.extend(read_session_file(args.session_file))
        exported = card_queue.export_card_jobs(
            conn,
            cfg=cfg,
            profile_name=getattr(args, "profile", None),
            queue_dir=getattr(args, "queue_dir", None),
            session_ids=session_ids or None,
            max_jobs=getattr(args, "max_jobs", None),
            respect_threshold=not getattr(args, "ignore_threshold", False),
        )
        for item in exported:
            print(f"exported {item['job_id']} [{item['room']}] -> {item['prompt_path']}")
        if not exported:
            print("export-jobs: no eligible queue jobs")
    return rc


def _run_auto_cards(conn, args: argparse.Namespace, cfg: config.Config, *, dry_run: bool) -> int:
    import card_queue

    s = (cfg.settings or load_settings()).get("card_gen", {})
    if dry_run and getattr(args, "compare_turns", False):
        import pipeline

        cmp_result = pipeline._compare_tree_and_legacy_pending(conn, cfg=cfg)
        print(json.dumps(cmp_result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    queue_import_failed = False
    imported_from_queue = 0
    if not dry_run and card_queue.has_completed_jobs(cfg):
        import_res = card_queue.import_card_jobs(conn, cfg=cfg)
        imported_from_queue = len(import_res["imported"])
        for item in import_res["imported"]:
            print(f"auto-cards: imported {item['job_id']} [{item['room']}] ({item['cards']} cards)")
        for item in import_res["stale"]:
            print(f"auto-cards: stale {item['job_id']} [{item['room']}] ({item['reason']})")
        for item in import_res["failed"]:
            print(f"auto-cards queue import FAILED {item['job_id']}: {item['error']}")
        _print_degraded_index(import_res.get("index"))
        if import_res["failed"]:
            queue_import_failed = True

    all_targets = _sessions_needing_update_details(conn, cfg=cfg)
    targets = all_targets[: s.get("max_sessions_per_trigger", 3)]
    ok, reason = check_card_gen_threshold(conn, cfg=cfg)
    if dry_run:
        if not ok or not targets:
            why = reason if not ok else "no eligible sessions"
            suffix = f"; {len(targets)} pending" if targets and not ok else ""
            print(f"auto-cards dry-run: not triggered ({why}{suffix})")
            return 0
        for item in targets:
            prof = _effective_card_profile(args, cfg, item.get("source"), item["room"])
            print(f"{item['session_id']} [{item['room']}] ({prof.name})")
        print(f"auto-cards dry-run: would update {len(targets)} sessions")
        return 0

    summary_error: Exception | None = None
    if not ok or not targets:
        why = reason if not ok else "no eligible sessions"
        suffix = f"; {len(targets)} pending" if targets and not ok else ""
        print(f"auto-cards: not triggered ({why}{suffix})")
        if imported_from_queue:
            try:
                run_last24_summary(conn, args, viewer=args.context_room, cfg=cfg)
            except Exception as exc:
                summary_error = exc
                print(f"auto-cards last24 FAILED: {exc}")
        return 1 if (queue_import_failed or summary_error is not None) else 0

    has_explicit_override = _has_explicit_model_override(args)
    queue_targets: list[dict] = []
    sync_targets: list[dict] = []
    for item in targets:
        prof = _effective_card_profile(args, cfg, item.get("source"), item["room"])
        if prof.provider == "queue" and (not has_explicit_override or getattr(args, "profile", None) == prof.name):
            queue_targets.append(item)
        else:
            sync_targets.append(item)

    if queue_targets:
        exported = card_queue.export_card_jobs(
            conn,
            cfg=cfg,
            profile_name=getattr(args, "profile", None),
            session_ids=[item["session_id"] for item in queue_targets],
            max_jobs=len(queue_targets),
            respect_threshold=False,
        )
        print(f"auto-cards: exported {len(exported)} queue jobs")

    n = 0
    card_error: Exception | None = None
    if sync_targets:
        resolver = _card_model_resolver(args, cfg)
        profile_names = sorted({
            _effective_card_profile(args, cfg, item.get("source"), item["room"]).name
            for item in sync_targets
        })
        run_model_label = (
            resolver(sync_targets[0].get("source"), sync_targets[0]["room"]).name
            if len(profile_names) == 1
            else f"profiles:{','.join(profile_names)}"
        )
        run_id = create_pipeline_run(conn, run_model_label, None, [])
        try:
            n = auto_generate_cards(conn, run_id, resolver, cfg=cfg, targets=sync_targets)
        except AutoCardsPartialError as exc:
            n = exc.updated_count
            card_error = exc

    if n:
        remaining = max(0, len(all_targets) - n - len(queue_targets))
        suffix = f" ({remaining} pending)" if remaining else ""
        print(f"auto-cards: updated {n} sessions{suffix}")

    if n or imported_from_queue:
        try:
            run_last24_summary(conn, args, viewer=args.context_room, cfg=cfg)
        except Exception as exc:
            summary_error = exc
            print(f"auto-cards last24 FAILED: {exc}")

    if queue_import_failed or card_error is not None or summary_error is not None:
        if card_error is not None:
            print(f"auto-cards error: {card_error}")
        if summary_error is not None:
            print(f"auto-cards summary error: {summary_error}")
        return 1
    return 0


def _run_process_sessions(
    conn,
    args: argparse.Namespace,
    cfg: config.Config,
    session_ids: list[str],
    *,
    inputs: list[Path],
    has_explicit_inputs: bool,
    process_yesterday: bool,
    skip_processed: bool,
    dry_run: bool,
) -> int:
    if process_yesterday:
        import tree_cards

        recent_nodes = {
            row["node_id"]
            for row in conn.execute(
                """
                SELECT node_id FROM conversation_nodes
                WHERE kind = 'message' AND substr(occurred_at, 1, 10) >= date('now', '-1 day')
                """
            ).fetchall()
        }
        tree_sids: list[str] = []
        if recent_nodes:
            for branch in tree_cards.decompose_forest(conn).values():
                src_cfg = cfg.source_for(branch.source, branch.room)
                if src_cfg is not None and not src_cfg.cards:
                    continue
                if branch.owned_node_ids & recent_nodes:
                    tree_sids.append(branch.session_id)
        rows = conn.execute(
            """
            SELECT DISTINCT t.session_id FROM turns t
            JOIN messages m ON m.source_uuid = t.source_uuid
            WHERE substr(m.timestamp,1,10) >= date('now','-1 day')
              AND NOT EXISTS (
                SELECT 1 FROM conversation_card_branches b WHERE b.session_id = t.session_id
              )
            """
        ).fetchall()
        session_ids.extend(sorted(set(tree_sids) | {r["session_id"] for r in rows}))
        if not session_ids:
            print("no sessions with turns in the last day; nothing to card")
            return 0

    if not session_ids:
        if has_explicit_inputs:
            print("no new turns ingested")
            rebuild_context(conn, viewer=args.context_room, cfg=cfg)
            print(f"wrote {args.db}")
            return 0
        session_ids = get_session_ids(conn)
    if not session_ids:
        print("no turns found")
        return 1
    if skip_processed:
        before = len(session_ids)
        session_ids = skip_processed_sessions(conn, session_ids)
        print(
            f"skipped {before - len(session_ids)} already processed sessions; "
            f"remaining: {len(session_ids)}"
        )
    if not session_ids:
        print("no selected sessions to process")
        rebuild_context(conn, viewer=args.context_room, cfg=cfg)
        return 0
    if dry_run:
        for session_id in session_ids:
            print(session_id)
        return 0

    resolver = _card_model_resolver(args, cfg)
    first_source = source_for_session(conn, session_ids[0])
    first_room = room_for_session(conn, session_ids[0], cfg=cfg)
    run_id = create_pipeline_run(conn, resolver(first_source, first_room).name, None, inputs)

    failed = []
    changed = False
    for idx, session_id in enumerate(session_ids, 1):
        try:
            sess_source = source_for_session(conn, session_id)
            sess_room = room_for_session(conn, session_id, cfg=cfg)
            model = resolver(sess_source, sess_room)
            did_change = process_session(conn, run_id, session_id, model, room=sess_room, cfg=cfg)
            conn.commit()
            if did_change:
                changed = True
                rebuild_context(conn, cfg=cfg)
        except Exception as exc:
            conn.rollback()
            failed.append(session_id)
            print(f"[{idx}/{len(session_ids)}] FAILED {session_id}: {exc}")
        else:
            print(f"[{idx}/{len(session_ids)}] {session_id}")
    if failed:
        print(f"\n{len(failed)} sessions failed (timeout/API error)")

    summary_failed = False
    index_failed = False
    if changed:
        try:
            index_stats = finalize_card_updates(conn, cfg=cfg)
        except Exception as exc:
            index_failed = True
            index_stats = {"status": "failed", "error": str(exc)}
            print(f"index rebuild FAILED: {exc}")
        try:
            run_last24_summary(conn, args, viewer=args.context_room, cfg=cfg)
        except Exception as exc:
            summary_failed = True
            print(f"last24 summary FAILED: {exc}")
    else:
        rebuild_context(conn, cfg=cfg)
        index_stats = {"status": "skipped", "reason": "no card changes"}
    print(f"wrote {args.db}")
    print(f"rebuilt index: {index_stats}")
    print("wrote <room>/cards-last-24.md")
    return 1 if (failed or index_failed or summary_failed) else 0


def _run_curate_stage(
    conn,
    args: argparse.Namespace,
    cfg: config.Config,
    *,
    full: bool = False,
    snapshot: bool = False,
    dry_run: bool = False,
    export_workbench: bool = False,
    import_jobs: bool = False,
) -> int:
    if import_jobs:
        import curator

        res = curator.import_curate_jobs(
            conn,
            cfg=cfg,
            profile_name=getattr(args, "profile", None),
            queue_dir=getattr(args, "queue_dir", None),
        )
        for item in res["imported"]:
            fb = f" [+feedback {item['feedback_chars']}字]" if item.get("feedback_chars") else ""
            print(
                f"imported {item['job_id']} [{item['room']}] ({item['digest_chars']}字){fb}"
            )
        for item in res["failed"]:
            print(f"FAILED {item.get('job_id', '?')}: {item.get('error', 'unknown error')}")
        if not (res["imported"] or res["failed"]):
            print("import-jobs: no completed jobs")
        return 1 if res["failed"] else 0

    settings = cfg.settings or load_settings()
    ms = settings.get("midlayer", {})
    if not ms.get("enabled", True):
        print("curate skipped (settings.midlayer.enabled=false)")
        return 0
    import treesnap

    night = args.night or treesnap.tonight_night(cfg=cfg)
    if full:
        import curator

        explicit_profile = (
            cfg.model_profile(args.profile)
            if getattr(args, "profile", None)
            else None
        )
        default_profile = explicit_profile or cfg.profile_for_section("midlayer", "model_profile")

        def _profile_for_room(room_name: str | None) -> config.ModelProfile:
            if explicit_profile is not None or not room_name:
                return default_profile
            room_cfg = cfg.room(room_name)
            if room_cfg is not None and room_cfg.midlayer_model:
                return cfg.model_profile(room_cfg.midlayer_model)
            return default_profile

        timeout = float(ms.get("timeout_seconds", 900))
        treesnap.snapshot(conn, night=night)

        def make_curator_model(cwd: str, *, room: str | None = None):
            return _build_runner_for_profile(
                _profile_for_room(room),
                args,
                allow_cli_override=True,
                sandbox="workspace-write",
                timeout=timeout,
                cwd=cwd,
                success_artifact="submission.json",
            )

        def _print_curate_results(items: list[dict]) -> None:
            for r in items:
                if r.get("skipped"):
                    print(f"curate {r['room']}: skipped ({r['skipped']})")
                    continue
                if r.get("queued"):
                    print(f"curate {r['room']}: queued ({r['job_id']} -> {r['queue_dir']})")
                    continue
                via = "submit" if r.get("submitted") else "stdout-fallback"
                rc = f" [recall={r['recall_calls']}]" if "recall_calls" in r else ""
                po = r.get("pin_ops") or {}
                po_str = (
                    f" [pins +{po.get('added', 0)}/~{po.get('updated', 0)}/-{po.get('removed', 0)}]"
                    if any(po.values())
                    else ""
                )
                fb = f" [+feedback {r['feedback_chars']}字]" if r.get("feedback_chars") else ""
                print(f"curate {r['room']}: digest {r['digest_chars']}字 [{via}]{rc}{po_str}{fb}")

        cold_start = bool(getattr(args, "cold_start", False))
        room_filter = getattr(args, "room", None)
        target_rooms = curator.curate_rooms(cfg=cfg)
        if room_filter:
            target_rooms = [r for r in target_rooms if r == room_filter]
        provider_override = getattr(args, "provider", None)
        explicit_queue_dir = getattr(args, "queue_dir", None)
        sync_rooms: list[str] = []
        queue_rooms: list[tuple[str, config.ModelProfile]] = []
        for room_name in target_rooms:
            prof = _profile_for_room(room_name)
            effective_provider = provider_override or prof.provider
            if effective_provider == "queue":
                queue_rooms.append((room_name, prof))
            else:
                sync_rooms.append(room_name)

        results: list[dict] = []
        failures: list[tuple[str, Exception]] = []
        for room_name, prof in queue_rooms:
            try:
                results.append(
                    curator.export_curate_job(
                        conn,
                        room_name,
                        night,
                        prof,
                        db_path=args.db,
                        queue_dir=explicit_queue_dir,
                        cfg=cfg,
                        cold_start=cold_start,
                    )
                )
            except Exception as exc:
                failures.append((room_name, exc))

        if sync_rooms:
            try:
                results.extend(
                    curator.run_curation(
                        conn,
                        make_curator_model,
                        night=night,
                        db_path=args.db,
                        cfg=cfg,
                        rooms=sync_rooms,
                        cold_start=cold_start,
                    )
                )
            except curator.CurationError as exc:
                results.extend(exc.results)
                failures.extend(exc.failures)

        if failures:
            _print_curate_results(results)
            for room_name, err in failures:
                print(f"curate {room_name}: FAILED ({err})")
            detail = "; ".join(f"{r}: {e}" for r, e in failures)
            raise curator.CurationError(
                f"curator failed for {len(failures)}/{len(target_rooms)} rooms ({detail})",
                results=results,
                failures=failures,
            )
        if not results:
            print("no rooms enabled for curation (rooms.json outputs.midlayer)")
        _print_curate_results(results)
        return 0

    if snapshot:
        print(f"snapshot: {treesnap.snapshot(conn, night=night)}")
    if dry_run:
        print(
            treesnap.render_report(
                conn,
                night=night,
                viewer=parse_view(args.context_room or "*"),
                cold_start=bool(getattr(args, "cold_start", False)),
            )
        )
    if export_workbench:
        import curator

        dests = curator.export_all_workbenches(
            conn,
            night=night,
            db_path=args.db,
            cfg=cfg,
            cold_start=bool(getattr(args, "cold_start", False)),
        )
        for d in dests:
            print(f"workbench: {d}")
        if not dests:
            print("no rooms enabled for curation (rooms.json outputs.midlayer)")
    return 0


def _list_forks(conn) -> int:
    rows = conn.execute(
        """
        SELECT child_session_id, parent_session_id, fork_round,
               delta_start_round, shared_turns, child_turns,
               parent_turns, child_shared_ratio
        FROM session_forks
        ORDER BY detected_at DESC, child_session_id
        """
    ).fetchall()
    for r in rows:
        ratio = f"{r['child_shared_ratio']:.2f}"
        print(
            f"{r['child_session_id'][:8]} <- {r['parent_session_id'][:8]} "
            f"fork=R{r['fork_round']} delta=R{r['delta_start_round']} "
            f"shared={r['shared_turns']}/{r['child_turns']} ratio={ratio}"
        )
    print(f"forks: {len(rows)}")
    return 0


# ── Shared subcommand / legacy-flag executors ────────────────────────────────

def _exec_history(
    conn,
    view: View,
    action: str,
    *,
    rooms: list[str] | None = None,
    room: str | None = None,
    source: str | None = None,
    native_context_id: str | None = None,
    query: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> int:
    from history import list_history_contexts, render_history, search_history_contexts

    if action == "list":
        payload = list_history_contexts(
            conn, view, rooms=rooms, source=source, limit=limit, offset=offset
        )
    elif action == "search":
        if not query:
            raise ValueError("history search requires a query")
        payload = search_history_contexts(
            conn, view, query=query, rooms=rooms, source=source, limit=limit, offset=offset
        )
    elif action == "render":
        if not room:
            raise ValueError("--render-history requires --history-room")
        payload = render_history(
            conn, view, room=room, source=source, native_context_id=native_context_id
        )
    else:
        raise ValueError(f"unknown history action: {action!r}")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _print_queued_last24(items: list[dict]) -> None:
    for item in items:
        if item.get("queued"):
            print(
                f"last24 {item['room']}: queued ({item['job_id']} -> {item['queue_dir']})"
            )
        elif item.get("model") is False:
            print(f"last24 {item['room']}: {item['summary_chars']}字 [no-model]")


def _exec_rebuild_cards(
    conn, cfg: config.Config, context_room: str | None, *, db_path: Path = DB
) -> int:
    import last24

    changed = rebuild_context(conn, viewer=context_room, cfg=cfg)
    print("wrote <room>/cards-last-24.md")
    if changed:
        _print_queued_last24(
            last24.enqueue_changed_rooms(conn, changed, db_path=db_path, cfg=cfg)
        )
    return 0


def _exec_rebuild_index(conn, *, rebuild_nodes_fts: bool = False) -> int:
    if rebuild_nodes_fts:
        n = rebuild_conversation_nodes_fts(conn)
        print(f"rebuilt conversation_nodes_fts: {n} nodes")
        return 0
    print(f"rebuilt index: {rebuild_index(conn)}")
    return 0


def _exec_rebuild_forks(conn) -> int:
    n = refresh_session_forks(conn)
    conn.commit()
    print(f"rebuilt forks: {n}")
    return 0


def _exec_reroom_cards(conn, cfg: config.Config, context_room: str | None) -> int:
    stats = reroom_cards(conn, cfg=cfg)
    rebuild_context(conn, viewer=context_room, cfg=cfg)
    print(f"rerooted cards: {stats}")
    print("wrote <room>/cards-last-24.md")
    return 0


def _exec_last24(
    conn,
    args: argparse.Namespace,
    cfg: config.Config,
    *,
    rebuild_only: bool = False,
    export_workbench: bool = False,
    import_jobs: bool = False,
) -> int:
    import last24

    if import_jobs:
        res = last24.import_last24_jobs(
            conn,
            cfg=cfg,
            profile_name=getattr(args, "profile", None),
            queue_dir=getattr(args, "queue_dir", None),
        )
        for item in res["imported"]:
            print(
                f"imported {item['job_id']} [{item['room']}] ({item['summary_chars']}字)"
            )
        for item in res.get("retried", []):
            print(
                f"retrying {item['job_id']} [{item['room']}] "
                f"({item['attempt']}/{item['max_retries']}): {item['error']}"
            )
        for item in res["failed"]:
            print(f"FAILED {item.get('job_id', '?')}: {item.get('error', 'unknown error')}")
        if not (res["imported"] or res.get("retried") or res["failed"]):
            print("import-jobs: no completed jobs")
        return 1 if res["failed"] else 0

    changed = rebuild_context(conn, viewer=args.context_room, cfg=cfg)
    print("wrote <room>/cards-last-24.md")
    if rebuild_only and not export_workbench:
        if changed:
            _print_queued_last24(
                last24.enqueue_changed_rooms(conn, changed, db_path=args.db, cfg=cfg)
            )
        return 0
    if export_workbench:
        for room in last24.enabled_rooms(args.context_room, cfg=cfg):
            print(f"workbench: {last24.export_workbench(conn, room, args.db, cfg=cfg)}")
        return 0
    run_last24_summary(conn, args, viewer=args.context_room, cfg=cfg)
    return 0


def _exec_ingest_and_cards(
    conn,
    args: argparse.Namespace,
    cfg: config.Config,
    *,
    process_existing: bool,
    skip_processed: bool,
    process_yesterday: bool,
    ingest_claude_tree: bool,
    reconcile_deleted: bool,
    ingest_only: bool,
    dry_run: bool,
) -> int:
    if process_yesterday:
        process_existing = True
        skip_processed = True
    session_ids: list[str] = list(getattr(args, "session_id", None) or [])
    if getattr(args, "session_file", None):
        session_ids.extend(read_session_file(args.session_file))
    explicit_session_filter = bool(session_ids)
    if explicit_session_filter and not args.inputs:
        process_existing = True
    inputs = [] if process_existing else (args.inputs or default_inputs(cfg))
    has_explicit_inputs = bool(args.inputs)
    scan_mode = not (
        process_existing
        or args.inputs
        or explicit_session_filter
    )
    if inputs or (scan_mode and cfg.sources(adapter="agy", watch=True)):
        new_ids = _run_ingest(
            conn,
            cfg,
            inputs,
            scan_mode=scan_mode,
            ingest_claude_tree=ingest_claude_tree,
            db_path=args.db,
            reconcile_deleted=reconcile_deleted,
        )
        session_ids = (
            new_ids if not session_ids else sorted(set(session_ids) & set(new_ids))
        )
        if explicit_session_filter and not session_ids:
            print("no matching sessions after applying --session-id/--session-file filter")
            return 0
    if ingest_only:
        print(f"wrote {args.db}")
        return 0
    return _run_process_sessions(
        conn,
        args,
        cfg,
        session_ids,
        inputs=inputs,
        has_explicit_inputs=has_explicit_inputs,
        process_yesterday=process_yesterday,
        skip_processed=skip_processed,
        dry_run=dry_run,
    )


def _load_cli_config(args: argparse.Namespace) -> config.Config:
    rooms_file = getattr(args, "rooms_file", None)
    settings_file = getattr(args, "settings_file", None)
    if rooms_file is not None or settings_file is not None:
        return config.load(rooms_path=rooms_file, settings_path=settings_file)
    return config.load()


def _cmd_config(args: argparse.Namespace) -> int:
    action = args.config_action
    cfg = _load_cli_config(args)
    if action == "validate":
        src_count = len(cfg.source_configs)
        print(
            f"ok: {len(cfg.rooms)} rooms ({', '.join(cfg.room_names)}), "
            f"{src_count} source grants"
        )
        return 0
    if action == "rooms":
        if args.with_output:
            rooms = cfg.rooms_with(args.with_output)
        elif args.with_dir:
            rooms = cfg.rooms_with_dir()
        else:
            rooms = cfg.rooms
        for room in rooms:
            if args.with_dir and room.dir is not None:
                print(f"{room.name}\t{room.dir}")
            else:
                print(room.name)
        return 0
    if action == "sources":
        matched = cfg.sources(
            adapter=args.adapter,
            room=args.room,
            watch=True if args.watch else None,
            cards=True if args.cards else None,
        )
        if args.paths_only or args.watch:
            for src in matched:
                if src.path is not None:
                    print(src.path)
            return 0
        for src in matched:
            path_str = str(src.path) if src.path is not None else "-"
            extra = (
                f"\tmin_first_session_turns={src.min_first_session_turns}"
                if src.min_first_session_turns is not None
                else ""
            )
            print(
                f"{src.adapter}\t{','.join(src.rooms)}\t{path_str}\t"
                f"watch={str(src.watch).lower()}\tcards={str(src.cards).lower()}{extra}"
            )
        return 0
    if action == "setting":
        cur: Any = cfg.settings or load_settings(getattr(args, "settings_file", None))
        for part in args.key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                if args.default is not None:
                    print(args.default)
                    return 0
                print(f"missing setting: {args.key}", file=sys.stderr)
                return 1
        if isinstance(cur, bool):
            print("true" if cur else "false")
        elif isinstance(cur, (dict, list)):
            print(json.dumps(cur, ensure_ascii=False))
        else:
            print(cur)
        return 0
    raise ValueError(f"unknown config action: {action!r}")


def _cmd_history(args: argparse.Namespace) -> int:
    view = parse_view(args.viewer or "*")
    conn = connect(args.db)
    try:
        rooms = list(args.rooms or [])
        if getattr(args, "room", None):
            rooms.append(args.room)
        return _exec_history(
            conn,
            view,
            args.history_action,
            rooms=rooms or None,
            room=args.room,
            source=args.source,
            native_context_id=getattr(args, "context", None),
            query=getattr(args, "query", None) or getattr(args, "history_query", None),
            limit=getattr(args, "limit", 30),
            offset=getattr(args, "offset", 0),
        )
    finally:
        conn.close()


def _run_subcommand(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="neroli", description="Neroli CLI subcommands")
    sub = ap.add_subparsers(dest="command", required=True)

    # ingest
    p_ing = sub.add_parser("ingest", help="Ingest conversation inputs without generating cards.")
    p_ing.add_argument("inputs", nargs="*", type=Path)
    p_ing.add_argument("--db", type=Path, default=DB)
    p_ing.add_argument("--claude-tree", "--ingest-claude-tree", dest="claude_tree", action="store_true")
    p_ing.add_argument("--dump-json", type=Path, default=None)
    p_ing.add_argument("--max-messages", type=int, default=80)
    p_ing.add_argument("--reconcile-deleted", action="store_true", help="Explicit opt-in: prune turns for deleted JSONL files.")

    # cards
    p_cards = sub.add_parser("cards", help="Generate, update, rebuild, or audit event cards.")
    p_cards.add_argument("inputs", nargs="*", type=Path)
    p_cards.add_argument("--db", type=Path, default=DB)
    _add_model_args(p_cards)
    p_cards.add_argument("--auto", action="store_true")
    p_cards.add_argument("--export-jobs", action="store_true")
    p_cards.add_argument("--import-jobs", action="store_true")
    p_cards.add_argument("--queue-dir", type=Path, default=None)
    p_cards.add_argument("--max-jobs", type=int, default=None)
    p_cards.add_argument("--no-index", action="store_true")
    p_cards.add_argument("--ignore-threshold", action="store_true")
    p_cards.add_argument("--dry-run", action="store_true")
    p_cards.add_argument("--compare-turns", action="store_true")
    p_cards.add_argument("--process-existing", action="store_true")
    p_cards.add_argument("--skip-processed", action="store_true")
    p_cards.add_argument("--process-yesterday", action="store_true")
    p_cards.add_argument("--session-id", action="append")
    p_cards.add_argument("--session-file", type=Path)
    p_cards.add_argument("--context-room", default=None)
    p_cards.add_argument("--rebuild", action="store_true", help="Rewrite <room>/cards-last-24.md.")
    p_cards.add_argument("--reroom", action="store_true")
    p_cards.add_argument("--rebuild-forks", action="store_true")
    p_cards.add_argument("--list-forks", action="store_true")
    p_cards.add_argument("--claude-tree", "--ingest-claude-tree", dest="claude_tree", action="store_true")

    # index
    p_idx = sub.add_parser("index", help="Rebuild the Leiden card index.")
    p_idx.add_argument("--db", type=Path, default=DB)
    p_idx.add_argument("--rebuild", action="store_true", default=True)
    p_idx.add_argument("--rebuild-nodes-fts", action="store_true")

    # last24
    p_l24 = sub.add_parser("last24", help="Build cards-last-24 and run/export last24 summaries.")
    p_l24.add_argument("--db", type=Path, default=DB)
    _add_model_args(p_l24)
    p_l24.add_argument("--rebuild-cards", action="store_true")
    p_l24.add_argument("--export-workbench", action="store_true")
    p_l24.add_argument("--summarize", action="store_true")
    p_l24.add_argument("--import-jobs", action="store_true")
    p_l24.add_argument("--queue-dir", type=Path, default=None)
    p_l24.add_argument("--context-room", default=None)

    # curate
    p_cur = sub.add_parser("curate", help="Run nightly tree snapshots and per-room curator.")
    p_cur.add_argument("--db", type=Path, default=DB)
    _add_model_args(p_cur)
    p_cur.add_argument("--snapshot", action="store_true")
    p_cur.add_argument("--dry-run", action="store_true")
    p_cur.add_argument("--export-workbench", action="store_true")
    p_cur.add_argument("--import-jobs", action="store_true")
    p_cur.add_argument("--queue-dir", type=Path, default=None)
    p_cur.add_argument("--night", default=None)
    p_cur.add_argument("--context-room", default=None)
    p_cur.add_argument("--room", default=None, help="Only curate the specified room.")
    p_cur.add_argument("--cold-start", action="store_true", help="Disable tree time decay and widen expansion for initial pin board setup.")

    # history
    p_hist = sub.add_parser("history", help="Query or render canonical conversation history.")
    h_sub = p_hist.add_subparsers(dest="history_action", required=True)
    h_parent = argparse.ArgumentParser(add_help=False)
    h_parent.add_argument("--db", type=Path, default=DB)
    h_parent.add_argument("--viewer", default="*")
    h_parent.add_argument("--source", default=None)
    h_parent.add_argument("--rooms", nargs="+", default=None)
    h_parent.add_argument("--room", default=None)

    h_list = h_sub.add_parser("list", parents=[h_parent])
    h_list.add_argument("--limit", type=int, default=30)
    h_list.add_argument("--offset", type=int, default=0)

    h_search = h_sub.add_parser("search", parents=[h_parent])
    h_search.add_argument("query", nargs="?")
    h_search.add_argument("--query", dest="history_query", default=None)
    h_search.add_argument("--limit", type=int, default=20)
    h_search.add_argument("--offset", type=int, default=0)

    h_render = h_sub.add_parser("render", parents=[h_parent])
    h_render.add_argument("--context", default=None)

    # config
    p_cfg = sub.add_parser("config", help="Validate and inspect Neroli room/source configuration.")
    cfg_parent = argparse.ArgumentParser(add_help=False)
    cfg_parent.add_argument("--rooms-file", type=Path, default=None)
    cfg_parent.add_argument("--settings-file", type=Path, default=None)
    c_sub = p_cfg.add_subparsers(dest="config_action", required=True)
    c_sub.add_parser("validate", parents=[cfg_parent])
    c_rooms = c_sub.add_parser("rooms", parents=[cfg_parent])
    c_rooms.add_argument("--with-dir", action="store_true")
    c_rooms.add_argument("--with-output", default=None)
    c_sources = c_sub.add_parser("sources", parents=[cfg_parent])
    c_sources.add_argument("--adapter", default=None)
    c_sources.add_argument("--room", default=None)
    c_sources.add_argument("--watch", action="store_true")
    c_sources.add_argument("--cards", action="store_true")
    c_sources.add_argument("--paths", dest="paths_only", action="store_true")
    c_set = c_sub.add_parser("setting", parents=[cfg_parent])
    c_set.add_argument("key")
    c_set.add_argument("--default", default=None)

    args = ap.parse_args(argv)
    if args.command == "config":
        return _cmd_config(args)
    if args.command == "history":
        return _cmd_history(args)

    cfg = config.load()
    if args.command == "ingest":
        inputs = args.inputs or default_inputs(cfg)
        if args.dump_json:
            return _dump_json(inputs, args.dump_json, args.max_messages, cfg)
        conn = connect(args.db)
        try:
            _run_ingest(
                conn,
                cfg,
                inputs,
                scan_mode=not bool(args.inputs),
                ingest_claude_tree=args.claude_tree,
                db_path=args.db,
                reconcile_deleted=args.reconcile_deleted,
            )
            print(f"wrote {args.db}")
            return 0
        finally:
            conn.close()

    conn = connect(args.db)
    try:
        if args.command == "index":
            return _exec_rebuild_index(
                conn, rebuild_nodes_fts=getattr(args, "rebuild_nodes_fts", False)
            )
        if args.command == "last24":
            return _exec_last24(
                conn,
                args,
                cfg,
                rebuild_only=args.rebuild_cards
                and not (args.export_workbench or args.summarize or args.import_jobs),
                export_workbench=args.export_workbench,
                import_jobs=args.import_jobs,
            )
        if args.command == "curate":
            any_sub = args.snapshot or args.dry_run or args.export_workbench or args.import_jobs
            return _run_curate_stage(
                conn,
                args,
                cfg,
                full=not any_sub,
                snapshot=args.snapshot,
                dry_run=args.dry_run,
                export_workbench=args.export_workbench,
                import_jobs=args.import_jobs,
            )
        if args.command == "cards":
            if args.rebuild:
                return _exec_rebuild_cards(conn, cfg, args.context_room, db_path=args.db)
            if args.rebuild_forks:
                return _exec_rebuild_forks(conn)
            if args.reroom:
                return _exec_reroom_cards(conn, cfg, args.context_room)
            if args.list_forks:
                return _list_forks(conn)
            if args.auto:
                return _run_auto_cards(conn, args, cfg, dry_run=args.dry_run)
            if args.import_jobs or args.export_jobs:
                return _exec_card_jobs(conn, args, cfg)
            return _exec_ingest_and_cards(
                conn,
                args,
                cfg,
                process_existing=args.process_existing,
                skip_processed=args.skip_processed,
                process_yesterday=args.process_yesterday,
                ingest_claude_tree=args.claude_tree,
                reconcile_deleted=False,
                ingest_only=False,
                dry_run=args.dry_run,
            )
    finally:
        conn.close()
    return 0


# ── Legacy flat-flag parser (Porch, launchd & scripts compatibility) ─────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Neroli: ingest transcripts, build factual memory.")
    parser.add_argument("inputs", nargs="*", type=Path, help="Claude JSONL, tree JSON, or test txt files.")
    _add_model_args(parser)
    parser.add_argument("--db", type=Path, default=DB)
    parser.add_argument("--max-messages", type=int, default=80, help="Tail limit for --dump-json convenience only; use 0 for all.")
    parser.add_argument("--rebuild-cards", "--rebuild-context", dest="rebuild_context", action="store_true", help="Only rewrite <room>/cards-last-24.md.")
    parser.add_argument("--rebuild-index", action="store_true", help="Only rebuild the card index.")
    parser.add_argument("--rebuild-nodes-fts", action="store_true", help="Rebuild conversation_nodes_fts from conversation_nodes.")
    parser.add_argument("--rebuild-forks", action="store_true", help="Rebuild session fork relationships.")
    parser.add_argument("--reroom-cards", action="store_true", help="Re-derive each card's room and rebuild context.")
    parser.add_argument("--list-forks", action="store_true", help="List session fork relationships.")
    parser.add_argument("--render-history", action="store_true")
    parser.add_argument("--list-history-contexts", action="store_true")
    parser.add_argument("--search-history", action="store_true")
    parser.add_argument("--history-query", default=None)
    parser.add_argument("--history-room", default=None)
    parser.add_argument("--history-source", default=None)
    parser.add_argument("--history-context", default=None)
    parser.add_argument("--history-limit", type=int, default=30)
    parser.add_argument("--history-offset", type=int, default=0)
    parser.add_argument("--dump-json", type=Path)
    parser.add_argument("--ingest-only", action="store_true")
    parser.add_argument("--ingest-claude-tree", action="store_true")
    parser.add_argument("--reconcile-deleted", action="store_true")
    parser.add_argument("--process-existing", action="store_true")
    parser.add_argument("--session-id", action="append")
    parser.add_argument("--session-file", type=Path)
    parser.add_argument("--skip-processed", action="store_true")
    parser.add_argument("--process-yesterday", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--compare-turns", action="store_true")
    parser.add_argument("--viewer", dest="context_room", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--context-room", dest="context_room", default=None)
    parser.add_argument("--room", default=None)
    parser.add_argument("--auto-cards", action="store_true")
    parser.add_argument("--summarize-last24", action="store_true")
    parser.add_argument("--last24-export-workbench", action="store_true")
    parser.add_argument("--curate", action="store_true")
    parser.add_argument("--curate-snapshot", action="store_true")
    parser.add_argument("--curate-dry-run", action="store_true")
    parser.add_argument("--curate-export-workbench", action="store_true")
    parser.add_argument("--night", default=None)
    return parser


def _run_legacy(argv: list[str] | None) -> int:
    args = build_parser().parse_args(argv)
    cfg = config.load()
    if args.dump_json:
        inputs = [] if (args.process_existing or args.process_yesterday) else (args.inputs or default_inputs(cfg))
        return _dump_json(inputs, args.dump_json, args.max_messages, cfg)

    conn = connect(args.db)
    try:
        view = parse_view(args.context_room) if args.context_room else View.ALL
        rooms = [args.history_room] if args.history_room else None
        if args.list_history_contexts:
            return _exec_history(
                conn, view, "list",
                rooms=rooms, source=args.history_source,
                limit=args.history_limit, offset=args.history_offset,
            )
        if args.search_history:
            if not args.history_query:
                raise ValueError("--search-history requires --history-query")
            return _exec_history(
                conn, view, "search",
                rooms=rooms, source=args.history_source, query=args.history_query,
                limit=args.history_limit, offset=args.history_offset,
            )
        if args.render_history:
            return _exec_history(
                conn, view, "render",
                room=args.history_room, source=args.history_source,
                native_context_id=args.history_context,
            )
        if args.rebuild_context:
            return _exec_rebuild_cards(conn, cfg, args.context_room, db_path=args.db)
        if args.rebuild_index:
            return _exec_rebuild_index(conn)
        if args.rebuild_nodes_fts:
            return _exec_rebuild_index(conn, rebuild_nodes_fts=True)
        if args.rebuild_forks:
            return _exec_rebuild_forks(conn)
        if args.reroom_cards:
            return _exec_reroom_cards(conn, cfg, args.context_room)
        if args.list_forks:
            return _list_forks(conn)
        if args.auto_cards:
            return _run_auto_cards(conn, args, cfg, dry_run=args.dry_run)
        if args.summarize_last24 or args.last24_export_workbench:
            return _exec_last24(
                conn, args, cfg, export_workbench=args.last24_export_workbench
            )
        if args.curate or args.curate_snapshot or args.curate_dry_run or args.curate_export_workbench:
            return _run_curate_stage(
                conn, args, cfg,
                full=args.curate, snapshot=args.curate_snapshot,
                dry_run=args.curate_dry_run, export_workbench=args.curate_export_workbench,
            )
        return _exec_ingest_and_cards(
            conn,
            args,
            cfg,
            process_existing=args.process_existing,
            skip_processed=args.skip_processed,
            process_yesterday=args.process_yesterday,
            ingest_claude_tree=args.ingest_claude_tree,
            reconcile_deleted=args.reconcile_deleted,
            ingest_only=args.ingest_only,
            dry_run=args.dry_run,
        )
    finally:
        conn.close()


def run(argv: list[str] | None = None) -> int:
    load_env_file(MEMORY / ".env")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] in SUBCOMMANDS and not Path(raw_argv[0]).is_file():
        return _run_subcommand(raw_argv)
    return _run_legacy(raw_argv)


if __name__ == "__main__":
    raise SystemExit(run())
