"""Runtime pointer-injection orchestrator and CLI for Neroli.

Combines strictly read-only local keyword retrieval (FTS5 + tags), pure
debounce/cooldown gating, and a zero-retry hard-timeout API gate call that
emits ultra-light ``<neroli_hint>`` card pointers for agent hooks.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from typing import Any
from urllib.parse import quote
import urllib.error
import urllib.request

import config
from db import DB
import policy

from .runtime_core import (
    ConversationLedger,
    RuntimeCandidate,
    RuntimeConfig,
    build_gate_messages,
    evaluate_candidates,
    filter_recent_candidates,
    format_pointer_block,
    parse_gate_response,
    parse_runtime_config,
    record_injected,
    should_skip_prompt,
)
from .search import search

MAX_TRACKED_CONVERSATIONS = 50


@dataclass(frozen=True)
class RuntimeInjectResult:
    pointer_block: str
    selected_ids: list[str]
    reason: str
    candidate_count: int
    elapsed_ms: float
    llm_called: bool


def _load_dotenv_if_needed(env_file: Path | None = None) -> None:
    path = env_file if env_file is not None else (config.MEMORY / ".env")
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _open_readonly_db(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"database does not exist: {resolved}")
    uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def fetch_keyword_candidates(
    conn: sqlite3.Connection,
    view: policy.View,
    query: str,
    limit: int,
) -> list[RuntimeCandidate]:
    """Fetch local-only FTS5/tag hits annotated with cluster, tags, and visible body."""
    hits = search(conn, view, query, mode="keyword", limit=limit)
    if not hits:
        return []
    card_ids = [h.card_id for h in hits]
    cluster_by_card: dict[str, str] = {}
    body_by_card: dict[str, str] = {}
    tags_by_card: dict[str, list[str]] = {}
    placeholders = ", ".join("?" for _ in card_ids)
    try:
        rows = conn.execute(
            f"""
            SELECT card_id, cluster_id, role
            FROM cluster_members
            WHERE card_id IN ({placeholders})
            ORDER BY CASE WHEN role = 'primary' THEN 0 ELSE 1 END, cluster_id
            """,
            card_ids,
        ).fetchall()
        for r in rows:
            cid = str(r["card_id"])
            if cid not in cluster_by_card:
                cluster_by_card[cid] = str(r["cluster_id"])
    except sqlite3.OperationalError:
        pass

    try:
        card_rows = conn.execute(
            f"""
            SELECT card_id, room, share, private
            FROM cards
            WHERE card_id IN ({placeholders})
            """,
            card_ids,
        ).fetchall()
        for r in card_rows:
            cid = str(r["card_id"])
            if not policy.allows(view, policy.Field.CARD_ROW, r):
                continue
            parts: list[str] = []
            share_text = str(r["share"] or "").strip()
            if share_text:
                parts.append(share_text)
            if policy.allows(view, policy.Field.PRIVATE, r):
                priv_text = str(r["private"] or "").strip()
                if priv_text:
                    parts.append(priv_text)
            if parts:
                body_by_card[cid] = "\n".join(parts)
    except sqlite3.OperationalError:
        pass

    try:
        tag_rows = conn.execute(
            f"""
            SELECT card_id, tag
            FROM card_tags
            WHERE card_id IN ({placeholders})
            ORDER BY card_id, tag
            """,
            card_ids,
        ).fetchall()
        for r in tag_rows:
            tags_by_card.setdefault(str(r["card_id"]), []).append(str(r["tag"]))
    except sqlite3.OperationalError:
        pass

    return [
        RuntimeCandidate(
            card_id=h.card_id,
            timestamp=h.timestamp or "",
            headline=h.headline or "",
            room=h.room or "",
            cluster_id=cluster_by_card.get(h.card_id, ""),
            score=h.score,
            body=body_by_card.get(h.card_id, ""),
            tags=" / ".join(tags_by_card.get(h.card_id, [])),
        )
        for h in hits
    ]


def call_gate_api(
    messages: list[dict[str, str]],
    profile: config.ModelProfile,
    *,
    timeout_seconds: float,
    max_tokens: int,
) -> str:
    """Single-shot, zero-retry OpenAI-compatible chat request that fails open to ''."""
    _load_dotenv_if_needed()
    base_url = (profile.base_url or os.environ.get("CLAUDE_MEMORY_API_BASE_URL") or "").rstrip("/")
    api_key = os.environ.get(profile.api_key_env, "")
    if not base_url or not api_key or profile.provider != "api":
        return ""

    payload: dict[str, Any] = {
        "model": profile.model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }
    if profile.thinking_disabled:
        payload["thinking"] = {"type": "disabled"}

    request = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            body = json.loads(response.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
        return content if isinstance(content, str) else ""
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        json.JSONDecodeError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
    ):
        return ""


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

        fd, tmp_name = tempfile.mkstemp(
            dir=str(state_file.parent),
            prefix=f".{state_file.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(raw_map, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, state_file)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError:
        return


def _resolve_model_profile(cfg: config.Config | None, name: str) -> config.ModelProfile | None:
    if cfg is None:
        return None
    try:
        return cfg.model_profile(name)
    except ValueError:
        return None


def run_runtime_inject(
    query: str,
    viewer: str,
    *,
    db_path: Path = DB,
    state_file: Path | None = None,
    conversation_id: str = "default",
    step_count: int | None = None,
    no_llm: bool = False,
    dry_run: bool = False,
    now_ts: datetime | None = None,
    settings_override: dict[str, Any] | None = None,
    cfg_override: config.Config | None = None,
) -> RuntimeInjectResult:
    """Execute one runtime pointer-injection pass (strictly read-only DB)."""
    t0 = time.monotonic()

    def _finish(
        selected: list[RuntimeCandidate],
        reason: str,
        cand_count: int,
        llm_called: bool,
    ) -> RuntimeInjectResult:
        return RuntimeInjectResult(
            pointer_block=format_pointer_block(selected),
            selected_ids=[c.card_id for c in selected],
            reason=reason,
            candidate_count=cand_count,
            elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
            llm_called=llm_called,
        )

    cfg_obj = cfg_override
    if cfg_obj is None:
        try:
            cfg_obj = config.load()
        except (FileNotFoundError, ValueError, OSError):
            cfg_obj = None

    if settings_override is not None:
        settings = settings_override
    elif cfg_obj is not None:
        settings = cfg_obj.settings
    else:
        try:
            settings = config.load_settings()
        except (FileNotFoundError, ValueError, OSError):
            settings = {}

    rt_cfg: RuntimeConfig = parse_runtime_config(settings)
    if not rt_cfg.enabled:
        return _finish([], "disabled", 0, False)

    if should_skip_prompt(query, min_chars=rt_cfg.min_query_chars):
        return _finish([], "skipped_noise", 0, False)

    view = policy.parse_view(viewer)
    if cfg_obj is not None and not view.all_rooms:
        enabled_any = any(
            (room_cfg := cfg_obj.room(rname)) is not None and room_cfg.has_output("runtime_inject")
            for rname in view.rooms
        )
        if not enabled_any:
            return _finish([], "room_disabled", 0, False)
    now = now_ts if now_ts is not None else datetime.now(timezone.utc)

    # Fetch slightly wider than candidate_limit so recency filtering doesn't starve results.
    fetch_limit = max(rt_cfg.candidate_limit * 2, 24)
    conn = _open_readonly_db(db_path)
    try:
        raw_candidates = fetch_keyword_candidates(conn, view, query, fetch_limit)
    finally:
        conn.close()

    candidates = filter_recent_candidates(
        raw_candidates, now, exclude_recent_hours=rt_cfg.exclude_recent_hours
    )
    if not candidates:
        return _finish([], "no_candidates", 0, False)

    ledger = load_ledger(state_file, conversation_id)
    to_eval, updated_ledger, reason = evaluate_candidates(
        candidates, ledger, rt_cfg, step_count=step_count
    )
    if reason != "trigger":
        if not dry_run:
            save_ledger(state_file, conversation_id, updated_ledger)
        return _finish([], reason, len(candidates), False)

    llm_called = False
    if no_llm:
        selected = to_eval[: rt_cfg.max_inject]
    else:
        profile = _resolve_model_profile(cfg_obj, rt_cfg.model_profile)
        if profile is None or profile.provider != "api":
            if not dry_run:
                save_ledger(state_file, conversation_id, updated_ledger)
            return _finish([], "no_api_profile", len(to_eval), False)

        messages = build_gate_messages(query, to_eval, rt_cfg.max_inject)
        # Budget remaining time carefully so hook stays within its outer timeout.
        remaining = max(0.3, rt_cfg.timeout_seconds - (time.monotonic() - t0))
        llm_called = True
        raw_reply = call_gate_api(
            messages,
            profile,
            timeout_seconds=remaining,
            max_tokens=rt_cfg.max_tokens,
        )
        if not raw_reply:
            if not dry_run:
                save_ledger(state_file, conversation_id, updated_ledger)
            return _finish([], "llm_empty_or_error", len(to_eval), True)

        by_id = {c.card_id: c for c in to_eval}
        chosen_ids = parse_gate_response(raw_reply, set(by_id.keys()), rt_cfg.max_inject)
        selected = [by_id[cid] for cid in chosen_ids]
        reason = "injected" if selected else "llm_rejected"

    if selected:
        updated_ledger = record_injected(updated_ledger, [c.card_id for c in selected])
    if not dry_run:
        save_ledger(state_file, conversation_id, updated_ledger)
    return _finish(selected, reason, len(to_eval), llm_called)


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
    ap.add_argument("--debug", action="store_true", help="Log diagnostic info to stderr")
    return ap


def _emit_agy_output(pointer_block: str) -> None:
    if pointer_block:
        print(
            json.dumps(
                {"injectSteps": [{"systemMessage": {"systemMessage": pointer_block}}]},
                ensure_ascii=False,
            )
        )
    else:
        print("{}")


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)

    if args.stdin_agy:
        try:
            raw_stdin = sys.stdin.read()
            if not raw_stdin.strip():
                print("{}")
                return 0
            payload = json.loads(raw_stdin)
            if not isinstance(payload, dict):
                print("{}")
                return 0
            # Critical fast-path: PreInvocation fires on every model call in a turn.
            if payload.get("invocationNum", 0) != 0:
                print("{}")
                return 0

            query = str(payload.get("lastUserInput") or "")
            conv_id = str(payload.get("conversationId") or args.conversation_id or "default")
            raw_steps = payload.get("initialNumSteps")
            step_count = raw_steps if isinstance(raw_steps, int) and not isinstance(raw_steps, bool) else None
            state_file = args.state_file
            if state_file is None:
                art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
                if art_dir:
                    state_file = Path(art_dir) / "scratch" / ".neroli_runtime_state.json"

            viewer = args.viewer or "share-only"
            if viewer == "share-only":
                print("{}")
                return 0

            res = run_runtime_inject(
                query,
                viewer,
                db_path=args.db,
                state_file=state_file,
                conversation_id=conv_id,
                step_count=step_count,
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
