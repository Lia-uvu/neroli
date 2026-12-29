"""CLI entrypoint and shared AGY PreInvocation hook protocol helpers for runtime_inject."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
from typing import Any

import config
from db import DB

from .core import parse_runtime_config
from .mute import (
    default_muted_cards_path,
    fetch_cluster_members,
    load_mute_state,
    save_mute_state,
    sync_hysteresis_mutes,
)
from .orchestrator import run_runtime_inject
from .retrieval_io import open_readonly_db

__all__ = [
    "AgyHookRequest",
    "build_agy_output",
    "main",
    "parse_agy_hook_payload",
]


@dataclass(frozen=True)
class AgyHookRequest:
    query: str
    viewer: str
    conversation_id: str
    step_count: int | None
    state_file: Path | None
    transcript_path: Path | None


def build_agy_output(pointer_block: str) -> dict[str, Any]:
    """Wrap a pointer block into the AGY PreInvocation hook response envelope."""
    if pointer_block:
        return {"injectSteps": [{"systemMessage": {"systemMessage": pointer_block}}]}
    return {}


def parse_agy_hook_payload(
    payload: Any,
    *,
    viewer: str = "",
    conversation_id: str = "default",
    state_file: Path | None = None,
) -> AgyHookRequest | None:
    """Parse an AGY PreInvocation payload, returning ``None`` when hook should skip."""
    if not isinstance(payload, dict):
        return None
    # Critical fast-path: PreInvocation fires on every model call in a turn.
    if payload.get("invocationNum", 0) != 0:
        return None
    effective_viewer = (viewer or "").strip() or "share-only"
    if effective_viewer == "share-only":
        return None

    query = str(payload.get("lastUserInput") or "")
    conv_id = str(payload.get("conversationId") or conversation_id or "default")
    raw_steps = payload.get("initialNumSteps")
    step_count = (
        raw_steps if isinstance(raw_steps, int) and not isinstance(raw_steps, bool) else None
    )

    resolved_state = state_file
    transcript_path: Path | None = None
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if art_dir:
        if resolved_state is None:
            resolved_state = Path(art_dir) / "scratch" / ".neroli_runtime_state.json"
        transcript_path = Path(art_dir) / ".system_generated" / "logs" / "transcript.jsonl"

    return AgyHookRequest(
        query=query,
        viewer=effective_viewer,
        conversation_id=conv_id,
        step_count=step_count,
        state_file=resolved_state,
        transcript_path=transcript_path,
    )


def _emit_agy_output(pointer_block: str) -> None:
    print(json.dumps(build_agy_output(pointer_block), ensure_ascii=False))


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Neroli runtime pointer-injection CLI / AGY hook")
    ap.add_argument("--stdin-agy", action="store_true", help="Read AGY PreInvocation payload from stdin")
    ap.add_argument("--query", default="", help="Direct query text (non-stdin mode)")
    ap.add_argument("--viewer", default=os.environ.get("NEROLI_VIEWER") or "", help="Room viewer name")
    ap.add_argument("--db", type=Path, default=DB, help="SQLite database path")
    ap.add_argument("--state-file", type=Path, default=None, help="JSON ledger path")
    ap.add_argument("--conversation-id", default="default", help="Conversation ID for ledger key")
    ap.add_argument("--no-llm", action="store_true", help="Bypass LLM gate and pick top keyword hits")
    ap.add_argument("--dry-run", action="store_true", help="Do not persist ledger updates")
    ap.add_argument("--mute-card", nargs="+", default=None, metavar="CARD_ID", help="Add card_id(s) to mute list and exit")
    ap.add_argument(
        "--mute-cluster",
        nargs="+",
        default=None,
        metavar="CLUSTER_ID",
        help="Add primary member card_id(s) from cluster_id(s) to mute list and exit",
    )
    ap.add_argument(
        "--unmute-card",
        nargs="+",
        default=None,
        metavar="CARD_ID",
        help="Remove card_id(s) from both seed and auto mute lists and exit",
    )
    ap.add_argument(
        "--sync-mutes",
        action="store_true",
        help="Run hysteresis auto-mute propagation across primary clusters and exit",
    )
    ap.add_argument("--muted-file", type=Path, default=None, help="Override muted cards JSON path")
    ap.add_argument("--debug", action="store_true", help="Log diagnostic info to stderr")
    return ap


def _handle_mute_command(args: argparse.Namespace) -> int:
    try:
        settings = config.load_settings()
    except (FileNotFoundError, ValueError, OSError):
        settings = {}
    rt_cfg = parse_runtime_config(settings)
    muted_path = args.muted_file if args.muted_file is not None else default_muted_cards_path(rt_cfg)
    if args.sync_mutes:
        stats = sync_hysteresis_mutes(
            args.db,
            muted_path,
            opener=open_readonly_db,
        )
        print(
            f"[runtime-inject] sync-mutes: seeds={stats['seeds']} auto={stats['auto']} "
            f"(+{stats['added']}/-{stats['removed']}, infected={stats['infected_clusters']}, "
            f"cleared={stats['cleared_clusters']}) -> {muted_path}"
        )
        return 0
    seeds, autos = load_mute_state(muted_path)
    prev_total = len(seeds | autos)
    if args.unmute_card:
        to_remove = {cid.strip() for cid in args.unmute_card if cid.strip()}
        seeds -= to_remove
        autos -= to_remove
        save_mute_state(muted_path, seeds, autos)
        new_total = len(seeds | autos)
        print(f"unmuted -{prev_total - new_total} card(s) (total={new_total}) -> {muted_path}")
        return 0
    to_add: set[str] = {cid.strip() for cid in (args.mute_card or []) if cid.strip()}
    if args.mute_cluster:
        conn = open_readonly_db(args.db)
        try:
            members_by_cluster = fetch_cluster_members(conn, args.mute_cluster)
        finally:
            conn.close()
        for members in members_by_cluster.values():
            to_add.update(members)
    seeds |= to_add
    autos -= seeds
    save_mute_state(muted_path, seeds, autos)
    new_total = len(seeds | autos)
    print(f"muted +{new_total - prev_total} card(s) (total={new_total}) -> {muted_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)

    if args.mute_card or args.mute_cluster or args.unmute_card or args.sync_mutes:
        return _handle_mute_command(args)

    if args.stdin_agy:
        try:
            raw_stdin = sys.stdin.read()
            if not raw_stdin.strip():
                print("{}")
                return 0
            payload = json.loads(raw_stdin)
            parsed = parse_agy_hook_payload(
                payload,
                viewer=args.viewer,
                conversation_id=args.conversation_id or "default",
                state_file=args.state_file,
            )
            if parsed is None:
                print("{}")
                return 0

            res = run_runtime_inject(
                parsed.query,
                parsed.viewer,
                db_path=args.db,
                state_file=parsed.state_file,
                conversation_id=parsed.conversation_id,
                step_count=parsed.step_count,
                transcript_path=parsed.transcript_path,
                muted_cards_file=args.muted_file,
                no_llm=args.no_llm,
                dry_run=args.dry_run,
            )
            if args.debug:
                print(
                    f"[runtime-inject] reason={res.reason} cands={res.candidate_count} "
                    f"llm={res.llm_called} ids={res.selected_ids} ms={res.elapsed_ms}",
                    file=sys.stderr,
                )
            _emit_agy_output(res.pointer_block)
            return 0
        except Exception as exc:  # noqa: BLE001 -- PreInvocation hook must fail open
            if args.debug:
                print(f"[runtime-inject] error={type(exc).__name__}: {exc}", file=sys.stderr)
            print("{}")
            return 0

    viewer = args.viewer or ""
    if not viewer:
        print("missing --viewer", file=sys.stderr)
        return 2
    res = run_runtime_inject(
        args.query,
        viewer,
        db_path=args.db,
        state_file=args.state_file,
        conversation_id=args.conversation_id,
        muted_cards_file=args.muted_file,
        no_llm=args.no_llm,
        dry_run=args.dry_run,
    )
    if args.debug:
        print(
            f"[runtime-inject] reason={res.reason} cands={res.candidate_count} "
            f"llm={res.llm_called} ids={res.selected_ids} ms={res.elapsed_ms}",
            file=sys.stderr,
        )
    if res.pointer_block:
        print(res.pointer_block)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
