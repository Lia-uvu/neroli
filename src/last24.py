"""Agent-written recent summary built from cards-last-24 plus read-only recall."""
from __future__ import annotations

import datetime as dt
import inspect
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Callable

import config
import policy
import summarycheck
import workbench
from config import MEMORY, Config, default_persona_path, load_settings
from context import render_cards_last_24
from db import DB, create_pipeline_run, record_model_call
from model import ModelRunner, model_attempts
from policy import Field, parse_view
from timefmt import configured_timezone

WORKBENCH_DIR = MEMORY / "data" / "last24-summary"
PROMPT_FILE = MEMORY / "prompts" / "last24-summary.md"
STRUCTURE_FILE = MEMORY / "prompts" / "structure.md"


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
        return path.read_text(encoding="utf-8").strip()
    return "（无额外房间人设）"


def _structure_text() -> str:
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


def fill_prompt(
    room: str,
    cards_text: str | None = None,
    *,
    cfg: Config | None = None,
) -> str:
    active_cfg = cfg or config.load()
    template = _prompt_template()
    rendered = (
        template.replace("{room}", room)
        .replace("{structure}", _structure_text())
        .replace("{time}", summary_now_label())
        .replace("{summary-max}", str(max_chars(room, cfg=active_cfg)))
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


def run_summaries(
    conn: sqlite3.Connection,
    model_factory: Callable[..., ModelRunner],
    viewer: str | None = None,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
) -> list[dict]:
    active_cfg = cfg or config.load()
    rooms = enabled_rooms(viewer, cfg=active_cfg)
    run_id = create_pipeline_run(conn, "last24-summary", PROMPT_FILE, [])
    accepts_room = _factory_accepts_room(model_factory)
    results: list[dict] = []
    for room in rooms:
        limit_chars = max_chars(room, cfg=active_cfg)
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
