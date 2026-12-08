"""Agent-written recent summary built from cards-last-24 plus read-only recall."""
from __future__ import annotations

import datetime as dt
import inspect
import json
import os
import re
import shutil
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

import config
import policy
import summarycheck
import workbench
from config import MEMORY, Config, ModelProfile, default_persona_path, fill_username, load_settings, read_persona_text
from context import render_cards_last_24
from db import DB, create_pipeline_run, record_model_call
from model import ModelRunner, model_attempts
from policy import Field, parse_view
from timefmt import configured_timezone

WORKBENCH_DIR = MEMORY / "data" / "last24-summary"
PROMPT_FILE = MEMORY / "prompts" / "last24-summary.md"
STRUCTURE_FILE = MEMORY / "prompts" / "structure.md"
MAX_QUEUE_RETRIES = 2
_RETRY_MARKER = "<!-- neroli-queue-retry -->"


def summary_settings(*, cfg: Config | None = None) -> dict:
    settings = (cfg.settings if cfg and cfg.settings else load_settings())
    return settings.get("last24_summary", {})


def max_chars(room: str | None = None, *, cfg: Config | None = None) -> int:
    if room is not None:
        active_cfg = cfg or config.load()
        room_cfg = active_cfg.room(room)
        if room_cfg is not None and room_cfg.last24_max_chars is not None:
            return room_cfg.last24_max_chars
    return int(summary_settings(cfg=cfg).get("max_chars", 700))


def summary_agent_name(*, cfg: Config | None = None) -> str:
    return str(summary_settings(cfg=cfg).get("agent_name", "Assistant"))


def summary_now_label() -> str:
    return dt.datetime.now(configured_timezone()).strftime("%Y-%m-%d %H:%M")


def enabled_rooms(
    viewer: str | None = None, *, cfg: Config | None = None
) -> list[str]:
    active_cfg = cfg or config.load()
    settings = summary_settings(cfg=active_cfg)
    if not settings.get("enabled", True):
        return []
    enabled = [room.name for room in active_cfg.rooms_with("last24_summary")]
    if viewer is None:
        return enabled
    return [room for room in enabled if room == viewer]


def summary_path_for(room: str, *, cfg: Config | None = None) -> Path:
    active_cfg = cfg or config.load()
    room_cfg = active_cfg.room(room)
    if room_cfg is None or room_cfg.dir is None:
        raise ValueError(f"unknown room or missing dir for summary output: {room!r}")
    return room_cfg.dir / "summary-last-24.md"


def recent_card_count(
    conn: sqlite3.Connection, room: str, *, cfg: Config | None = None
) -> int:
    settings = (cfg.settings if cfg and cfg.settings else load_settings())
    lookback = settings.get("context", {}).get("lookback_hours", 24)
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=lookback)).isoformat()
    visible, params = policy.where(parse_view(room), Field.CARD_ROW, "cards")
    return conn.execute(
        f"SELECT COUNT(*) FROM cards WHERE timestamp >= ? AND {visible}",
        (cutoff, *params),
    ).fetchone()[0]


def export_workbench(
    conn: sqlite3.Connection,
    room: str,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
) -> Path:
    active_cfg = cfg or config.load()
    dest = WORKBENCH_DIR / room
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "cards-last-24.md").write_text(
        render_cards_last_24(conn, room, cfg=active_cfg),
        encoding="utf-8",
    )
    workbench.write_recall_wrapper(dest, db_path, room)
    workbench.write_last24_submit(dest, max_chars(room, cfg=active_cfg))
    (dest / "submission.json").unlink(missing_ok=True)
    return dest


def _room_persona(room: str, *, cfg: Config | None = None) -> str:
    active_cfg = cfg or config.load()
    room_cfg = active_cfg.room(room)
    path = (
        room_cfg.persona
        if room_cfg is not None
        else default_persona_path(room, base_dir=active_cfg.base_dir)
    )
    if path.is_file():
        return read_persona_text(path)
    return "（无额外房间人设）"


def _structure_text(*, cfg: Config | None = None) -> str:
    settings = cfg.settings if (cfg is not None and cfg.settings) else load_settings()
    raw = (settings.get("last24_summary") or {}).get("structure_file")
    if isinstance(raw, str) and raw.strip():
        p = Path(raw.strip()).expanduser()
        if not p.is_absolute():
            base = cfg.base_dir if cfg is not None else MEMORY
            p = base / p
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    if STRUCTURE_FILE.is_file():
        return STRUCTURE_FILE.read_text(encoding="utf-8").strip()
    return "（无）"


def _prompt_template() -> str:
    if not PROMPT_FILE.exists():
        return ""
    text = PROMPT_FILE.read_text(encoding="utf-8")
    block = re.search(
        r"##\s*当前运行prompt版本.*?(`{3,})[a-zA-Z]*\n(.*?)\n\1",
        text,
        re.S,
    )
    return block.group(2).strip() if block else text


_CLI_EXECUTION_INSTRUCTIONS = """核实与提交：
- 核实命令（最多调用 8 次）：`./recall --card ID`（可加 `--around` 或 `--before N|all --expand M`）、`./recall <关键词> --expand 3`、`./recall --time <起> [止] [--room 房间]`。如果摘要里提到更早的事或因果、指代没看明白，先用 `./recall` 展开原卡核实再写。
- 写好后把 JSON 写入 `result.json` 并运行 `./submit result.json` 提交：

```json
{"summary": "最近 24 小时小结正文"}
```

返回 `PASS` 才算完成；被拒绝就按原因改好重交，提交成功后不用再输出别的。"""

_QUEUE_EXECUTION_INSTRUCTIONS = """输出格式：
- 以上卡片已展开全部可见正文，无需调用本地工具。
- 请只输出合法 JSON（裸 JSON 或 ```json 代码块），不要附加其他说明：

```json
{"summary": "最近 24 小时小结正文"}
```"""


def fill_prompt(
    room: str,
    cards_text: str | None = None,
    *,
    cfg: Config | None = None,
    mode: str = "cli",
) -> str:
    if mode == "cli":
        execution_instructions = _CLI_EXECUTION_INSTRUCTIONS
    elif mode == "queue":
        execution_instructions = _QUEUE_EXECUTION_INSTRUCTIONS
    else:
        raise ValueError(f"unsupported last24 prompt mode: {mode!r}")

    active_cfg = cfg or config.load()
    settings = active_cfg.settings or load_settings()
    # {username} 只在模板层替换，先于注入——卡片/persona/structure 里的字面文本不受波及。
    template = fill_username(_prompt_template(), settings=settings)
    rendered = (
        template.replace("{room}", room)
        .replace("{structure}", _structure_text(cfg=active_cfg))
        .replace("{time}", summary_now_label())
        .replace("{summary-max}", str(max_chars(room, cfg=active_cfg)))
        .replace("{execution-instructions}", execution_instructions)
    )
    if "{agent-persona}" in rendered or "{agent_persona}" in rendered:
        persona = _room_persona(room, cfg=active_cfg)
        rendered = rendered.replace("{agent-persona}", persona).replace(
            "{agent_persona}", persona
        )
    if "{cards-last-24}" in rendered or "{cards_last_24}" in rendered:
        if cards_text is None:
            wb_cards = WORKBENCH_DIR / room / "cards-last-24.md"
            cards_value = (
                wb_cards.read_text(encoding="utf-8").strip()
                if wb_cards.is_file()
                else "（无）"
            )
        else:
            cards_value = cards_text.strip()
        rendered = rendered.replace("{cards-last-24}", cards_value).replace(
            "{cards_last_24}", cards_value
        )
    return rendered


def _factory_accepts_room(model_factory: Callable[..., ModelRunner]) -> bool:
    try:
        params = inspect.signature(model_factory).parameters
    except (TypeError, ValueError):
        return False
    return "room" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class Last24SummaryError(RuntimeError):
    """Raised when one or more rooms fail during last24 summary generation."""

    def __init__(
        self,
        message: str,
        *,
        results: list[dict],
        failures: list[tuple[str, Exception]],
    ) -> None:
        super().__init__(message)
        self.results = results
        self.failures = failures


def run_summaries(
    conn: sqlite3.Connection,
    model_factory: Callable[..., ModelRunner],
    viewer: str | None = None,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
    rooms: Sequence[str] | None = None,
) -> list[dict]:
    active_cfg = cfg or config.load()
    target_rooms = list(rooms) if rooms is not None else enabled_rooms(viewer, cfg=active_cfg)
    run_id = create_pipeline_run(conn, "last24-summary", PROMPT_FILE, [])
    accepts_room = _factory_accepts_room(model_factory)
    results: list[dict] = []
    failures: list[tuple[str, Exception]] = []
    for room in target_rooms:
        limit_chars = max_chars(room, cfg=active_cfg)
        prompt = ""
        error_recorded = False
        try:
            if recent_card_count(conn, room, cfg=active_cfg) == 0:
                body = "最近24小时没有可见的新事件卡。"
                _write_summary(room, body, cfg=active_cfg)
                results.append({"room": room, "summary_chars": len(body), "model": False})
                continue
            dest = export_workbench(conn, room, db_path, cfg=active_cfg)
            cards_text = (dest / "cards-last-24.md").read_text(encoding="utf-8")
            prompt = fill_prompt(room, cards_text=cards_text, cfg=active_cfg)
            model = model_factory(str(dest), room=room) if accepts_room else model_factory(str(dest))
            try:
                raw = model.run(prompt)
            except Exception as error:
                _record_attempts(conn, run_id, room, prompt, model)
                parsed = _read_submission(dest, limit_chars)
                if parsed is None:
                    record_model_call(
                        conn,
                        run_id,
                        f"last24:{room}:error",
                        prompt,
                        f"(error: {error})",
                        {"error": str(error)},
                        session_id=room,
                    )
                    conn.commit()
                    error_recorded = True
                    raise
                raw = f"(stdout empty, recovered from submission.json: {error})"
                submitted = True
            else:
                _record_attempts(conn, run_id, room, prompt, model)
                parsed = _read_submission(dest, limit_chars)
                submitted = parsed is not None
                if parsed is None:
                    parsed = _parse_output(raw)
                    errors = summarycheck.check(parsed, max_chars=limit_chars)
                    if errors:
                        record_model_call(
                            conn,
                            run_id,
                            f"last24:{room}:error",
                            prompt,
                            raw,
                            {"errors": errors, "parsed": parsed},
                            session_id=room,
                        )
                        conn.commit()
                        error_recorded = True
                        raise RuntimeError(
                            "last24 summary produced no valid submission: " + "; ".join(errors)
                        )
            record_model_call(
                conn, run_id, f"last24:{room}", prompt, raw, parsed, session_id=room
            )
            body = parsed["summary"].strip()
            _write_summary(room, body, cfg=active_cfg)
            conn.commit()
            results.append(
                {
                    "room": room,
                    "summary_chars": len(body),
                    "model": True,
                    "submitted": submitted,
                }
            )
        except Exception as exc:
            if not error_recorded:
                conn.rollback()
                try:
                    record_model_call(
                        conn,
                        run_id,
                        f"last24:{room}:error",
                        prompt,
                        f"(error: {exc})",
                        {"error": str(exc)},
                        session_id=room,
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
            failures.append((room, exc))
    if failures:
        detail = "; ".join(f"{r}: {e}" for r, e in failures)
        raise Last24SummaryError(
            f"last24 summary failed for {len(failures)}/{len(target_rooms)} rooms ({detail})",
            results=results,
            failures=failures,
        )
    return results


def _read_submission(dest: Path, limit_chars: int) -> dict | None:
    path = dest / "submission.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if not summarycheck.check(data, max_chars=limit_chars) else None


def _parse_output(text: str) -> dict:
    match = re.search(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL)
    blob = match.group(1) if match else None
    if blob is None:
        start, end = text.find("{"), text.rfind("}")
        blob = text[start : end + 1] if start != -1 and end > start else ""
    try:
        data = json.loads(blob)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


def _record_attempts(
    conn: sqlite3.Connection,
    run_id: str,
    room: str,
    prompt: str,
    model: ModelRunner,
) -> None:
    for attempt in model_attempts(model):
        stdout = str(attempt.get("stdout") or "")
        stderr = str(attempt.get("stderr") or "")
        meta = {k: v for k, v in attempt.items() if k not in ("stdout", "stderr")}
        record_model_call(
            conn,
            run_id,
            f"last24:{room}:attempt",
            prompt,
            stdout or (f"(error: {stderr})" if stderr else ""),
            meta,
            session_id=room,
        )
    conn.commit()


def _write_summary(
    room: str, body: str, *, cfg: Config | None = None
) -> None:
    now = dt.datetime.now(configured_timezone()).strftime("%Y-%m-%d %H:%M")
    path = summary_path_for(room, cfg=cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    agent = summary_agent_name(cfg=cfg)
    path.write_text(
        f"# 最近24小时小结（更新至 {now}）\n\n"
        f"> {agent} 根据事件卡整理；需要时可用 recall 核实\n\n"
        f"{body}\n",
        encoding="utf-8",
    )


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _unlink_job_files(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _append_retry_feedback(
    prompt_path: Path,
    errors: Sequence[str],
    attempt: int,
    max_retries: int,
) -> None:
    """Replace any previous retry note at the end of prompt_path and append the new failure."""
    raw = prompt_path.read_text(encoding="utf-8")
    marker_idx = raw.find(_RETRY_MARKER)
    base = raw[:marker_idx].rstrip() if marker_idx != -1 else raw.rstrip()
    err_text = "; ".join(errors)
    note = (
        f"\n\n{_RETRY_MARKER}\n"
        f"> 上一次提交未通过校验（第 {attempt}/{max_retries} 次自动重试）：{err_text}\n"
        '> 请直接修正上述问题后重新输出完整 JSON（仅含 `{"summary": "..."}`）。\n'
    )
    _atomic_write_text(prompt_path, base + note)


def _db_path_for_conn(conn: sqlite3.Connection, fallback: Path = DB) -> Path:
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for row in rows:
            name = row["name"] if isinstance(row, sqlite3.Row) else row[1]
            file_path = row["file"] if isinstance(row, sqlite3.Row) else row[2]
            if name == "main" and file_path:
                return Path(file_path)
    except sqlite3.Error:
        pass
    return fallback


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


def profile_for_room(
    room: str,
    *,
    cfg: Config | None = None,
    explicit_profile: ModelProfile | None = None,
) -> ModelProfile:
    if explicit_profile is not None:
        return explicit_profile
    active_cfg = cfg or config.load()
    room_cfg = active_cfg.room(room)
    if room_cfg is not None and room_cfg.last24_model:
        return active_cfg.model_profile(room_cfg.last24_model)
    return active_cfg.profile_for_section("last24_summary", "model_profile")


def export_last24_job(
    conn: sqlite3.Connection,
    room: str,
    profile: ModelProfile,
    *,
    db_path: Path | None = None,
    queue_dir: Path | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Export one room's last24 summary prompt and workbench metadata to a queue directory."""
    active_cfg = cfg or config.load()
    resolved_db = db_path or _db_path_for_conn(conn)
    qdir = queue_dir or profile.queue_dir
    if qdir is None:
        raise ValueError(f"no queue_dir configured for profile {profile.name!r}")

    job_id = f"last24-{room}"
    meta_path = qdir / f"{job_id}.meta.json"
    prompt_path = qdir / f"{job_id}.prompt.md"
    result_path = qdir / f"{job_id}.json"

    if recent_card_count(conn, room, cfg=active_cfg) == 0:
        body = "最近24小时没有可见的新事件卡。"
        _write_summary(room, body, cfg=active_cfg)
        _unlink_job_files(meta_path, prompt_path)
        return {
            "room": room,
            "summary_chars": len(body),
            "model": False,
            "queued": False,
        }

    qdir.mkdir(parents=True, exist_ok=True)
    dest = export_workbench(conn, room, resolved_db, cfg=active_cfg)
    cards_text = render_cards_last_24(conn, room, cfg=active_cfg, include_body=True)
    limit_chars = max_chars(room, cfg=active_cfg)
    prompt_body = fill_prompt(room, cards_text=cards_text, cfg=active_cfg, mode="queue")
    meta = {
        "kind": "last24",
        "job_id": job_id,
        "room": room,
        "profile": profile.name,
        "model": profile.model,
        "workbench_dir": str(dest),
        "max_chars": limit_chars,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    _atomic_write_text(prompt_path, prompt_body + "\n")
    _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    return {
        "room": room,
        "queued": True,
        "job_id": job_id,
        "queue_dir": str(qdir),
        "workbench_dir": str(dest),
        "meta_path": str(meta_path),
        "prompt_path": str(prompt_path),
    }


def enqueue_changed_rooms(
    conn: sqlite3.Connection,
    changed_rooms: Sequence[str],
    *,
    db_path: Path | None = None,
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Enqueue last24 jobs for changed rooms whose configured profile uses provider='queue'."""
    active_cfg = cfg or config.load()
    if not changed_rooms or not summary_settings(cfg=active_cfg).get("enabled", True):
        return []
    enabled = set(enabled_rooms(cfg=active_cfg))
    results: list[dict[str, Any]] = []
    for room in changed_rooms:
        if room not in enabled:
            continue
        try:
            prof = profile_for_room(room, cfg=active_cfg)
        except ValueError:
            continue
        if prof.provider != "queue":
            continue
        results.append(export_last24_job(conn, room, prof, db_path=db_path, cfg=active_cfg))
    return results


def import_last24_jobs(
    conn: sqlite3.Connection,
    *,
    cfg: Config | None = None,
    profile_name: str | None = None,
    queue_dir: Path | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Validate and commit completed ``kind='last24'`` queue jobs."""
    active_cfg = cfg or config.load()
    qdirs = _queue_dirs_for_import(
        active_cfg, profile_name=profile_name, queue_dir=queue_dir
    )
    imported: list[dict[str, Any]] = []
    retried: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    run_ids_by_model: dict[str, str] = {}

    def _run_id_for(model_name: str, room: str) -> str:
        key = f"{model_name}:{room}"
        rid = run_ids_by_model.get(key)
        if rid is None:
            room_cfg = active_cfg.room(room)
            personas = [room_cfg.persona] if room_cfg and room_cfg.persona.is_file() else []
            rid = create_pipeline_run(conn, f"last24-summary:{model_name}", PROMPT_FILE, personas)
            run_ids_by_model[key] = rid
        return rid

    for qdir in qdirs:
        if not qdir.is_dir():
            continue
        for meta_path in sorted(qdir.glob("*.meta.json")):
            file_job_id = meta_path.name[: -len(".meta.json")]
            result_path = qdir / f"{file_job_id}.json"
            prompt_path = qdir / f"{file_job_id}.prompt.md"
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                if result_path.is_file():
                    failed.append({"job_id": file_job_id, "error": f"invalid job metadata: {exc}"})
                continue
            if not isinstance(meta, dict) or meta.get("kind") != "last24":
                continue
            if not result_path.is_file():
                continue

            try:
                job_id = str(meta.get("job_id") or file_job_id)
                room = str(meta["room"])
                model_name = str(meta.get("model") or meta.get("profile") or "queue")
                limit_chars = int(meta.get("max_chars") or max_chars(room, cfg=active_cfg))
            except (ValueError, KeyError, TypeError) as exc:
                failed.append({"job_id": file_job_id, "error": f"invalid last24 metadata: {exc}"})
                continue

            try:
                raw_text = result_path.read_text(encoding="utf-8")
            except OSError as exc:
                failed.append({"job_id": job_id, "room": room, "error": str(exc)})
                continue

            prompt_text = (
                prompt_path.read_text(encoding="utf-8")
                if prompt_path.is_file()
                else f"last24={room}"
            )
            parsed = _parse_output(raw_text)
            errors = summarycheck.check(parsed, max_chars=limit_chars)
            run_id = _run_id_for(model_name, room)

            if errors:
                record_model_call(
                    conn,
                    run_id,
                    f"last24:{room}:error",
                    prompt_text,
                    raw_text,
                    {"errors": errors, "parsed": parsed, "job_id": job_id, "queue_dir": str(qdir)},
                    session_id=room,
                )
                conn.commit()
                retry_count = int(meta.get("retry_count") or 0)
                max_retries = int(
                    meta.get("max_retries")
                    if meta.get("max_retries") is not None
                    else MAX_QUEUE_RETRIES
                )
                err_msg = "; ".join(errors)
                if prompt_path.is_file() and retry_count < max_retries:
                    next_attempt = retry_count + 1
                    _append_retry_feedback(prompt_path, errors, next_attempt, max_retries)
                    meta["retry_count"] = next_attempt
                    meta["last_error"] = err_msg
                    meta["retried_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
                    _atomic_write_text(
                        meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n"
                    )
                    _unlink_job_files(result_path)
                    retried.append(
                        {
                            "job_id": job_id,
                            "room": room,
                            "attempt": next_attempt,
                            "max_retries": max_retries,
                            "error": err_msg,
                        }
                    )
                    continue
                failed.append(
                    {
                        "job_id": job_id,
                        "room": room,
                        "error": err_msg,
                    }
                )
                continue

            try:
                body = str(parsed["summary"]).strip()
                _write_summary(room, body, cfg=active_cfg)
                record_model_call(
                    conn, run_id, f"last24:{room}", prompt_text, raw_text, parsed, session_id=room
                )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                record_model_call(
                    conn,
                    run_id,
                    f"last24:{room}:error",
                    prompt_text,
                    raw_text,
                    {"error": str(exc), "job_id": job_id, "queue_dir": str(qdir)},
                    session_id=room,
                )
                conn.commit()
                failed.append(
                    {
                        "job_id": job_id,
                        "room": room,
                        "error": str(exc),
                    }
                )
                continue

            _unlink_job_files(meta_path, prompt_path, result_path)
            imported.append(
                {
                    "job_id": job_id,
                    "room": room,
                    "summary_chars": len(body),
                    "model": model_name,
                }
            )

    return {"imported": imported, "retried": retried, "failed": failed}
