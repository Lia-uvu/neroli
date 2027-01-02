"""Midlayer 模块（三）：夜间 curator 编排。

工作台导出 + 夜间 curator 调用：每房间导出海马体全景树与只读 recall/submit 包装脚本，
让该房间 agent 结合自身 persona 与检索结果白纸重写 digest.md。
"""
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

from zoneinfo import ZoneInfo

import config
import pins
import policy
import submitcheck
import timefmt
import treesnap
import workbench
from config import MEMORY, Config, ModelProfile, fill_username, load_settings, read_persona_text, strip_file_includes
from db import DB, create_pipeline_run, record_model_call
from model import ModelRunner, model_attempts
from policy import Field, parse_view

CURATOR_DIR = MEMORY / "data" / "curator"
PROMPT_FILE = MEMORY / "prompts" / "night-curator.md"
PIN_BOARD_PROMPT_FILE = MEMORY / "prompts" / "pin-board.md"
STRUCTURE_FILE = MEMORY / "prompts" / "structure.md"


def _midlayer_settings(cfg: Config | None = None) -> dict:
    settings = (cfg.settings if cfg and cfg.settings else load_settings())
    return settings.get("midlayer", {})


def digest_max_tokens(*, cfg: Config | None = None) -> int:
    """digest 的注入预算（token 估算值）。提交门、落盘裁剪、prompt 告知共用一处。"""
    mid = _midlayer_settings(cfg)
    return int(mid.get("digest_max_tokens", mid.get("digest_max_chars", 1000)))


def pins_max_cards(*, cfg: Config | None = None) -> int:
    """图钉卡片数量硬上限（动态读取 settings.midlayer.pins_max_cards）。"""
    mid = _midlayer_settings(cfg)
    return int(mid.get("pins_max_cards", pins.DEFAULT_PINS_MAX_CARDS))


def pins_enabled_for_room(room: str, *, cfg: Config | None = None) -> bool:
    """该房间是否启用夜间图钉板（由 settings.midlayer.pins_rooms 控制）。"""
    rooms = _midlayer_settings(cfg).get("pins_rooms")
    if not isinstance(rooms, (list, tuple, set)):
        return False
    return room in {str(r).strip() for r in rooms if isinstance(r, str) and r.strip()}


def curate_rooms(*, cfg: Config | None = None) -> list[str]:
    """启用夜间 curator 的房间列表（由 rooms.json -> outputs.midlayer 与 settings.midlayer.enabled 控制）。"""
    active_cfg = cfg or config.load()
    if not _midlayer_settings(active_cfg).get("enabled", True):
        return []
    return [room.name for room in active_cfg.rooms_with("midlayer")]


def fresh_card_count(conn: sqlite3.Connection, room: str, night: str) -> int:
    """保险拴：该 viewer 自上次成功 digest 以来的可见新卡数（无成功史则数全部）。"""
    visible, params = policy.where(parse_view(room), Field.CARD_ROW, "c")
    sql = f"SELECT COUNT(*) FROM cards c WHERE {visible}"
    last_success = _last_digest_night(conn, room, night)
    if last_success:
        sql += " AND c.timestamp > ?"
        params = [*params, treesnap._fresh_cutoff(last_success)]
    return conn.execute(sql, params).fetchone()[0]


def _last_digest_night(conn: sqlite3.Connection, room: str, night: str) -> str | None:
    """该房间当前 night 之前最近一次真正成功落盘的 curator 夜。"""
    row = conn.execute(
        "SELECT MAX(night) AS n FROM digests WHERE room = ? AND night < ?",
        (room, night),
    ).fetchone()
    return row["n"] if row and row["n"] else None


def export_workbench(
    conn: sqlite3.Connection,
    room: str,
    night: str,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
    cold_start: bool = False,
) -> Path:
    """导出一个房间的工作台到 data/curator/<night>/<room>/，返回目录。"""
    active_cfg = cfg or config.load()
    dest = CURATOR_DIR / night / room
    dest.mkdir(parents=True, exist_ok=True)
    for stale in (
        "view.db",
        "prev-digest.md",
        "constants.json",
        "tree-report.md",
        "tree-full-picture.md",
        "submission.json",
    ):
        (dest / stale).unlink(missing_ok=True)

    view = parse_view(room)
    last_success = _last_digest_night(conn, room, night)
    tree_view = treesnap.render_report(
        conn,
        night=night,
        viewer=view,
        fresh_after_night=last_success,
        fresh_from_success=True,
        cold_start=cold_start,
    )
    (dest / "tree-view.md").write_text(tree_view, encoding="utf-8")

    pins_on = pins_enabled_for_room(room, cfg=active_cfg)
    pins_limit = pins_max_cards(cfg=active_cfg)
    pins_view_path = dest / "pins-view.md"
    if pins_on:
        pins_view = pins.render_pins_xml(
            conn,
            room,
            view,
            max_cards=pins_limit,
            omit_when_empty=cold_start,
        )
        if pins_view:
            pins_view_path.write_text(pins_view + "\n", encoding="utf-8")
        else:
            pins_view_path.unlink(missing_ok=True)
    else:
        pins_view_path.unlink(missing_ok=True)

    workbench.write_recall_wrapper(dest, db_path, room)
    workbench.write_curator_submit(
        dest,
        digest_max_tokens(cfg=active_cfg),
        db_path=db_path,
        room=room,
        pins_enabled=pins_on,
        pins_max_cards=pins_limit,
    )
    return dest


def export_all_workbenches(
    conn: sqlite3.Connection,
    night: str | None = None,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
    cold_start: bool = False,
) -> list[Path]:
    """对所有启用的房间导出工作台，并清理过期夜。返回导出的目录列表。"""
    active_cfg = cfg or config.load()
    night = night or treesnap.tonight_night(cfg=active_cfg)
    rooms = curate_rooms(cfg=active_cfg)
    dests = [
        export_workbench(
            conn, room, night, db_path, cfg=active_cfg, cold_start=cold_start
        )
        for room in rooms
    ]
    cleanup_old_workbenches(cfg=active_cfg)
    return dests


def cleanup_old_workbenches(
    keep_nights: int | None = None, *, cfg: Config | None = None
) -> list[str]:
    """删 data/curator/ 下超出 keep_nights 的夜目录（与快照保留同一参数）。"""
    if keep_nights is None:
        keep_nights = _midlayer_settings(cfg).get("snapshot_keep_nights", 14)
    if not CURATOR_DIR.exists() or not keep_nights or keep_nights <= 0:
        return []
    nights = sorted((p.name for p in CURATOR_DIR.iterdir() if p.is_dir()), reverse=True)
    pruned = nights[keep_nights:]
    for n in pruned:
        shutil.rmtree(CURATOR_DIR / n, ignore_errors=True)
    return pruned


# ---- 阶段 3：curator agent 编排 ----

def _prompt_template() -> str:
    """读取 curator prompt 的当前运行模板（不缓存，改完即生效）。"""
    if not PROMPT_FILE.exists():
        return ""
    text = PROMPT_FILE.read_text(encoding="utf-8")
    block = re.search(r"##\s*当前运行prompt版本.*?```[a-zA-Z]*\n(.*?)\n```", text, re.S)
    return block.group(1).strip() if block else text.strip()


def _workbench_text(dest: Path, name: str, fallback: str = "（无）") -> str:
    path = dest / name
    if not path.exists():
        return fallback
    text = path.read_text(encoding="utf-8").strip()
    return text or fallback


def _read_stripped_file(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    return strip_file_includes(path.read_text(encoding="utf-8"))


def _structure_file_path(*, cfg: Config | None = None) -> Path | None:
    settings = (cfg.settings if cfg and cfg.settings else load_settings()) or {}
    for section in ("midlayer", "last24_summary"):
        raw = (settings.get(section) or {}).get("structure_file")
        if isinstance(raw, str) and raw.strip():
            p = Path(raw.strip()).expanduser()
            if not p.is_absolute():
                base = cfg.base_dir if cfg is not None else MEMORY
                p = base / p
            return p.resolve() if p.is_file() else None
    return STRUCTURE_FILE.resolve() if STRUCTURE_FILE.is_file() else None


def _render_structure(*, cfg: Config) -> str:
    content = _read_stripped_file(_structure_file_path(cfg=cfg))
    return content or "（无）"


def _summary_last24_path(room: str, *, cfg: Config) -> Path | None:
    room_cfg = cfg.room(room)
    if room_cfg is None:
        return None
    if room_cfg.dir is not None:
        candidate = room_cfg.dir / "summary-last-24.md"
        if candidate.is_file():
            return candidate.resolve()
    for ctx_path in room_cfg.curator_context:
        if ctx_path.name == "summary-last-24.md" and ctx_path.is_file():
            return ctx_path.resolve()
    return None


def _render_summary_last24(room: str, *, cfg: Config) -> str:
    content = _read_stripped_file(_summary_last24_path(room, cfg=cfg))
    return content or "（无）"


def _render_long_term(room: str, *, cfg: Config) -> str:
    room_cfg = cfg.room(room)
    if room_cfg is None or not room_cfg.curator_context:
        return "（无）"
    excluded: set[Path] = set()
    if room_cfg.dir is not None:
        excluded.add((room_cfg.dir / "digest.md").resolve())
    struct_path = _structure_file_path(cfg=cfg)
    if struct_path is not None:
        excluded.add(struct_path)
    summary_path = _summary_last24_path(room, cfg=cfg)
    if summary_path is not None:
        excluded.add(summary_path)

    sections: list[str] = []
    for ctx_path in room_cfg.curator_context:
        if ctx_path.name == "summary-last-24.md":
            continue
        if ctx_path.resolve() in excluded or not ctx_path.is_file():
            continue
        content = _read_stripped_file(ctx_path)
        if content:
            sections.append(f"### {ctx_path.name}\n\n{content}")
    return "\n\n".join(sections) if sections else "（无）"


def _render_room_context(room: str, persona: str, *, cfg: Config) -> str:
    """Assemble persona plus optional read-only curator_context files (never digest.md)."""
    sections = [persona] if persona else []
    room_cfg = cfg.room(room)
    if room_cfg is not None and room_cfg.curator_context:
        digest_path = (
            (room_cfg.dir / "digest.md").resolve()
            if room_cfg.dir is not None
            else None
        )
        for ctx_path in room_cfg.curator_context:
            if digest_path is not None and ctx_path.resolve() == digest_path:
                continue
            content = _read_stripped_file(ctx_path)
            if not content:
                continue
            sections.append(f"### {ctx_path.name}\n\n{content}")
    return "\n\n".join(sections)


def _extract_prompt_block(text: str, heading: str) -> str:
    """从 prompt markdown 文件的指定二级标题下提取代码围栏内容（支持 3 个及以上反引号）。"""
    m = re.search(
        rf"^##\s*{re.escape(heading)}\b[^\n]*\n(?:[^\n]*\n)*?(`{{3,}})[^\n]*\n(.*?)\n\1(?=\s*$|\s*\n)",
        text,
        re.S | re.M,
    )
    return m.group(2).strip() if m else ""


def _render_pins_guide(
    room: str, *, cfg: Config, cold_start: bool = False
) -> str:
    if not pins_enabled_for_room(room, cfg=cfg):
        return ""
    if not PIN_BOARD_PROMPT_FILE.is_file():
        raise FileNotFoundError(f"missing pin board prompt file: {PIN_BOARD_PROMPT_FILE}")
    raw = PIN_BOARD_PROMPT_FILE.read_text(encoding="utf-8")
    heading = "冷启动prompt版本" if cold_start else "常规运行prompt版本"
    template = _extract_prompt_block(raw, heading)
    if not template:
        raise ValueError(f"missing '{heading}' block in {PIN_BOARD_PROMPT_FILE}")
    pins_max = str(pins_max_cards(cfg=cfg))
    replacements = {
        "{pins-max}": pins_max,
        "{pins_max}": pins_max,
    }
    pattern = re.compile("|".join(re.escape(k) for k in replacements))
    body = pattern.sub(lambda m: replacements[m.group(0)], template)
    return body + "\n\n"


def _render_pins_view(room: str, dest: Path, *, cfg: Config) -> str:
    if not pins_enabled_for_room(room, cfg=cfg):
        return ""
    path = dest / "pins-view.md"
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8").strip()
    return f"{text}\n\n" if text else ""


def _fill_prompt(
    room: str,
    night: str,
    dest: Path,
    *,
    cfg: Config | None = None,
    cold_start: bool = False,
) -> str:
    active_cfg = cfg or config.load()
    persona = read_persona_text(_agent_persona_file(room, cfg=active_cfg))
    room_context = _render_room_context(room, persona, cfg=active_cfg)
    structure = _render_structure(cfg=active_cfg)
    long_term = _render_long_term(room, cfg=active_cfg)
    summary_last24 = _render_summary_last24(room, cfg=active_cfg)
    tree_view = _workbench_text(dest, "tree-view.md")
    pins_guide = _render_pins_guide(room, cfg=active_cfg, cold_start=cold_start)
    pins_view = _render_pins_view(room, dest, cfg=active_cfg)
    settings = active_cfg.settings or load_settings()
    template = fill_username(_prompt_template(), settings=settings)
    max_tok = str(digest_max_tokens(cfg=active_cfg))
    recall_tools = workbench.render_recall_guide("cli")
    replacements = {
        "{digest-max}": max_tok,
        "{digest_max}": max_tok,
        "{room-context}": room_context,
        "{room_context}": room_context,
        "{agent-persona}": persona,
        "{agent_persona}": persona,
        "{structure}": structure,
        "{long-term}": long_term,
        "{long_term}": long_term,
        "{summary-last-24}": summary_last24,
        "{summary_last_24}": summary_last24,
        "{pins-guide}": pins_guide,
        "{pins_guide}": pins_guide,
        "{pins-view}": pins_view,
        "{pins_view}": pins_view,
        "{tree-view}": tree_view,
        "{tree_view}": tree_view,
        "{recall-tools}": recall_tools,
        "{recall_tools}": recall_tools,
    }
    pattern = re.compile("|".join(re.escape(k) for k in replacements))
    body = pattern.sub(lambda m: replacements[m.group(0)], template)
    return f"# 今晚 {night}，房间：{room}\n\n{body}"


def _factory_accepts_room(model_factory: Callable[..., ModelRunner]) -> bool:
    try:
        params = inspect.signature(model_factory).parameters
    except (TypeError, ValueError):
        return False
    return "room" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class CurationError(RuntimeError):
    """Raised when one or more rooms fail during nightly curation."""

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


def _validate_submission_dict(
    conn: sqlite3.Connection,
    room: str,
    data: object,
    *,
    max_tokens: int,
    pins_on: bool,
    pins_max: int = pins.DEFAULT_PINS_MAX_CARDS,
) -> list[str]:
    errors = submitcheck.check(data, max_tokens=max_tokens)
    if errors or not isinstance(data, dict):
        return errors
    pin_ops = data.get("pin_ops")
    if not pins_on:
        if pins.has_pin_ops(pin_ops):
            errors.append(f"房间 {room!r} 未启用图钉板，不能提交 pin_ops")
    else:
        errors.extend(
            pins.validate_pin_ops(
                conn, room, parse_view(room), pin_ops, max_cards=pins_max
            )
        )
    return errors


def run_curation(
    conn: sqlite3.Connection,
    model_factory: Callable[..., ModelRunner],
    night: str | None = None,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
    rooms: Sequence[str] | None = None,
    cold_start: bool = False,
) -> list[dict]:
    """每房间一次 agent 调用：看树 → 带 persona 推理并下钻 → 重写 digest。"""
    active_cfg = cfg or config.load()
    night = night or treesnap.tonight_night(cfg=active_cfg)
    target_rooms = list(rooms) if rooms is not None else curate_rooms(cfg=active_cfg)
    if not target_rooms:
        return []
    persona_files = [_agent_persona_file(room, cfg=active_cfg) for room in target_rooms]
    run_id = create_pipeline_run(conn, "curate", PROMPT_FILE, persona_files)
    accepts_room = _factory_accepts_room(model_factory)
    results = []
    failures: list[tuple[str, Exception]] = []
    limit_tokens = digest_max_tokens(cfg=active_cfg)
    pins_limit_cards = pins_max_cards(cfg=active_cfg)
    for room in target_rooms:
        prompt = ""
        error_recorded = False
        try:
            if not cold_start:
                n_fresh = fresh_card_count(conn, room, night)
                if not n_fresh:
                    results.append({"room": room, "skipped": "no-fresh-cards"})
                    continue
            pins_on = pins_enabled_for_room(room, cfg=active_cfg)
            dest = export_workbench(
                conn, room, night, db_path, cfg=active_cfg, cold_start=cold_start
            )
            model = model_factory(str(dest), room=room) if accepts_room else model_factory(str(dest))
            prompt = _fill_prompt(room, night, dest, cfg=active_cfg, cold_start=cold_start)
            try:
                raw = model.run(prompt)
            except Exception as error:
                _record_model_attempts(conn, run_id, room, prompt, model)
                parsed = _read_submission(dest, max_tokens=limit_tokens)
                if parsed is not None and _validate_submission_dict(
                    conn,
                    room,
                    parsed,
                    max_tokens=limit_tokens,
                    pins_on=pins_on,
                    pins_max=pins_limit_cards,
                ):
                    parsed = None
                if parsed is None:
                    record_model_call(
                        conn,
                        run_id,
                        f"curate:{room}:error",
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
                _record_model_attempts(conn, run_id, room, prompt, model)
                parsed = _read_submission(dest, max_tokens=limit_tokens)
                if parsed is not None and _validate_submission_dict(
                    conn,
                    room,
                    parsed,
                    max_tokens=limit_tokens,
                    pins_on=pins_on,
                    pins_max=pins_limit_cards,
                ):
                    parsed = None
                submitted = parsed is not None
                if not submitted:
                    parsed = _parse_output(raw)
                    errors = _validate_submission_dict(
                        conn,
                        room,
                        parsed,
                        max_tokens=limit_tokens,
                        pins_on=pins_on,
                        pins_max=pins_limit_cards,
                    )
                    if errors:
                        record_model_call(
                            conn,
                            run_id,
                            f"curate:{room}:error",
                            prompt,
                            raw,
                            {"errors": errors, "parsed": parsed},
                            session_id=room,
                        )
                        conn.commit()
                        error_recorded = True
                        raise RuntimeError(
                            "curator produced no valid submission: " + "; ".join(errors)
                        )
            record_model_call(conn, run_id, f"curate:{room}", prompt, raw, parsed, session_id=room)
            pin_counts = (
                pins.apply_pin_ops(conn, room, night, parsed.get("pin_ops"))
                if pins_on and pins.has_pin_ops(parsed.get("pin_ops"))
                else {"pinned": 0, "unpinned": 0}
            )
            digest = _limit_digest(parsed.get("digest") or "", max_tokens=limit_tokens)
            if digest:
                _write_digest(conn, room, night, digest, model.name, cfg=active_cfg)
            feedback = _extract_feedback(parsed)
            if feedback:
                _write_feedback(room, night, feedback, model.name, cfg=active_cfg)

            conn.commit()
            entry: dict[str, Any] = {
                "room": room,
                "digest_chars": len(digest),
                "submitted": submitted,
                "recall_calls": workbench.count_recall_calls(dest),
            }
            if any(pin_counts.values()):
                entry["pin_ops"] = pin_counts
            if feedback:
                entry["feedback_chars"] = len(feedback)
            results.append(entry)
        except Exception as exc:
            if not error_recorded:
                conn.rollback()
                try:
                    record_model_call(
                        conn,
                        run_id,
                        f"curate:{room}:error",
                        prompt,
                        f"(error: {exc})",
                        {"error": str(exc)},
                        session_id=room,
                    )
                    conn.commit()
                except Exception:
                    conn.rollback()
            failures.append((room, exc))
    cleanup_old_workbenches(cfg=active_cfg)
    if failures:
        detail = "; ".join(f"{r}: {e}" for r, e in failures)
        raise CurationError(
            f"curator failed for {len(failures)}/{len(target_rooms)} rooms ({detail})",
            results=results,
            failures=failures,
        )
    return results


def _record_model_attempts(
    conn: sqlite3.Connection,
    run_id: str,
    room: str,
    prompt: str,
    model: ModelRunner,
) -> None:
    attempts = model_attempts(model)
    for attempt in attempts:
        stdout = str(attempt.get("stdout") or "")
        stderr = str(attempt.get("stderr") or "")
        meta = {k: v for k, v in attempt.items() if k not in ("stdout", "stderr")}
        record_model_call(
            conn,
            run_id,
            f"curate:{room}:attempt",
            prompt,
            stdout or (f"(error: {stderr})" if stderr else ""),
            meta,
            session_id=room,
        )
    if attempts:
        conn.commit()


def _agent_persona_file(room: str, *, cfg: Config | None = None) -> Path:
    """该房间出卡与 curator 共用的 persona；找不到即报错，绝不冒用他房身份。"""
    active_cfg = cfg or config.load()
    room_cfg = active_cfg.room(room)
    if room_cfg is None:
        raise ValueError(f"unknown room for persona: {room!r}")
    if not room_cfg.persona.is_file():
        raise FileNotFoundError(
            f"missing persona file for room {room!r}: {room_cfg.persona}"
        )
    return room_cfg.persona


def _read_submission(
    dest: Path,
    *,
    max_tokens: int | None = None,
) -> dict | None:
    path = dest / "submission.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    limit = max_tokens if max_tokens is not None else digest_max_tokens()
    ok = isinstance(data, dict) and not submitcheck.check(data, max_tokens=limit)
    return data if ok else None


def _parse_output(text: str) -> dict:
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL)
    blob = m.group(1) if m else None
    if blob is None:
        start, end = text.find("{"), text.rfind("}")
        blob = text[start : end + 1] if start != -1 and end > start else ""
    try:
        data = json.loads(blob)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


def _limit_digest(text: str, max_tokens: int | None = None) -> str:
    if max_tokens is None:
        max_tokens = digest_max_tokens()
    allowed = int(max_tokens * submitcheck.TOKEN_SLACK)
    digest = text.strip()
    if submitcheck.estimate_tokens(digest) <= allowed:
        return digest
    kept: list[str] = []
    for para in re.split(r"\n{2,}", digest):
        para = para.strip()
        if not para:
            continue
        candidate = "\n\n".join(kept + [para])
        if submitcheck.estimate_tokens(candidate) > allowed:
            break
        kept.append(para)
    if kept:
        return "\n\n".join(kept)
    return digest[:allowed].rstrip()


def _room_dir(room: str, *, cfg: Config | None = None) -> Path:
    active_cfg = cfg or config.load()
    room_cfg = active_cfg.room(room)
    if room_cfg is None or room_cfg.dir is None:
        raise ValueError(f"unknown room or missing dir for curator output: {room!r}")
    return room_cfg.dir


def _write_digest(
    conn: sqlite3.Connection,
    room: str,
    night: str,
    body: str,
    model: str,
    *,
    cfg: Config | None = None,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO digests (night, room, body, model) VALUES (?, ?, ?, ?)",
        (night, room, body, model),
    )
    path = _room_dir(room, cfg=cfg) / "digest.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# 长期背景与近况（更新至 {night}）\n\n> 夜间 curator 根据当前记忆树重写\n\n{body}\n",
        encoding="utf-8",
    )


def _extract_feedback(parsed: dict) -> str:
    raw = parsed.get("feedback")
    return raw.strip() if isinstance(raw, str) else ""


def _feedback_path(*, cfg: Config | None = None) -> Path:
    base = cfg.base_dir if cfg is not None else MEMORY
    return base / "reports" / "curator-feedback.md"


def _write_feedback(
    room: str,
    night: str,
    feedback: str,
    model: str,
    *,
    cfg: Config | None = None,
) -> Path | None:
    """将 curator 附带的使用反馈追加写入 reports/curator-feedback.md（不污染 digest）。"""
    text = feedback.strip()
    if not text:
        return None
    tz_name = (cfg.settings or {}).get("timezone") if cfg is not None else None
    tz = ZoneInfo(str(tz_name)) if isinstance(tz_name, str) and tz_name.strip() else timefmt.configured_timezone()
    stamp = dt.datetime.now(tz).strftime("%Y-%m-%d %H:%M %z")
    path = _feedback_path(cfg=cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = ""
    if not path.exists() or path.stat().st_size == 0:
        header = "# Curator 反馈记录\n\n"
    block = f"## {night} · {room}（{stamp}）\n\n> model: `{model}`\n\n{text}\n\n"
    with path.open("a", encoding="utf-8") as f:
        f.write(header + block)
    return path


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


def export_curate_job(
    conn: sqlite3.Connection,
    room: str,
    night: str,
    profile: ModelProfile,
    *,
    db_path: Path = DB,
    queue_dir: Path | None = None,
    cfg: Config | None = None,
    cold_start: bool = False,
) -> dict[str, Any]:
    """Export one room's nightly curation prompt and workbench metadata to a queue directory."""
    active_cfg = cfg or config.load()
    if not cold_start and not fresh_card_count(conn, room, night):
        return {"room": room, "skipped": "no-fresh-cards"}

    dest = export_workbench(
        conn, room, night, db_path, cfg=active_cfg, cold_start=cold_start
    )
    qdir = queue_dir or profile.queue_dir
    if qdir is None:
        raise ValueError(f"no queue_dir configured for profile {profile.name!r}")
    qdir.mkdir(parents=True, exist_ok=True)

    job_id = f"{night}-{room}"
    meta_path = qdir / f"{job_id}.meta.json"
    prompt_path = qdir / f"{job_id}.prompt.md"
    result_path = qdir / f"{job_id}.json"
    limit_tokens = digest_max_tokens(cfg=active_cfg)

    prompt_body = _fill_prompt(room, night, dest, cfg=active_cfg, cold_start=cold_start)
    pins_hint = (
        "（如有改动图钉板可附带 `\"pin_ops\"`）"
        if pins_enabled_for_room(room, cfg=active_cfg)
        else ""
    )
    queue_footer = (
        "\n\n---\n\n"
        "<queue_output>\n"
        f"- 工作台目录：`{dest}`（内含 `tree-view.md`、只读 `./recall` 和门禁 `./submit`）。\n"
        f"- 如需核实旧卡细节，请先在 `{dest}` 下运行 `./recall ...`。\n"
        f"- 完成后（可选先在 `{dest}` 跑 `./submit` 验证），务必把最终 JSON（`{{\"digest\": \"...\"}}`{pins_hint}，若有顺手反馈可加可选字段 `\"feedback\"`）写入 `{result_path}`（UTF-8；支持裸 JSON 或 ```json 代码块）。\n"
        "</queue_output>\n"
    )
    meta = {
        "kind": "curate",
        "job_id": job_id,
        "night": night,
        "room": room,
        "profile": profile.name,
        "model": profile.model,
        "workbench_dir": str(dest),
        "max_tokens": limit_tokens,
        "pins_max_cards": pins_max_cards(cfg=active_cfg),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    _atomic_write_text(prompt_path, prompt_body + queue_footer)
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


def import_curate_jobs(
    conn: sqlite3.Connection,
    *,
    cfg: Config | None = None,
    profile_name: str | None = None,
    queue_dir: Path | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Validate and commit completed ``kind='curate'`` queue jobs."""
    active_cfg = cfg or config.load()
    qdirs = _queue_dirs_for_import(
        active_cfg, profile_name=profile_name, queue_dir=queue_dir
    )
    imported: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    run_ids_by_model: dict[str, str] = {}

    def _run_id_for(model_name: str, room: str) -> str:
        key = f"{model_name}:{room}"
        rid = run_ids_by_model.get(key)
        if rid is None:
            room_cfg = active_cfg.room(room)
            personas = [room_cfg.persona] if room_cfg and room_cfg.persona.is_file() else []
            rid = create_pipeline_run(conn, f"curate:{model_name}", PROMPT_FILE, personas)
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
            if not isinstance(meta, dict) or meta.get("kind") != "curate":
                continue
            if not result_path.is_file():
                continue

            try:
                job_id = str(meta.get("job_id") or file_job_id)
                room = str(meta["room"])
                night = str(meta["night"])
                model_name = str(meta.get("model") or meta.get("profile") or "queue")
                limit_tokens = int(meta.get("max_tokens") or digest_max_tokens(cfg=active_cfg))
                raw_pins_max = meta.get("pins_max_cards")
                pins_limit_cards = int(
                    raw_pins_max if raw_pins_max is not None else pins_max_cards(cfg=active_cfg)
                )
            except (ValueError, KeyError, TypeError) as exc:
                failed.append({"job_id": file_job_id, "error": f"invalid curate metadata: {exc}"})
                continue

            try:
                raw_text = result_path.read_text(encoding="utf-8")
            except OSError as exc:
                failed.append({"job_id": job_id, "room": room, "night": night, "error": str(exc)})
                continue

            prompt_text = (
                prompt_path.read_text(encoding="utf-8")
                if prompt_path.is_file()
                else f"curate={night}:{room}"
            )
            parsed = _parse_output(raw_text)
            pins_on = pins_enabled_for_room(room, cfg=active_cfg)
            errors = _validate_submission_dict(
                conn,
                room,
                parsed,
                max_tokens=limit_tokens,
                pins_on=pins_on,
                pins_max=pins_limit_cards,
            )
            run_id = _run_id_for(model_name, room)

            if errors:
                record_model_call(
                    conn,
                    run_id,
                    f"curate:{room}:error",
                    prompt_text,
                    raw_text,
                    {"errors": errors, "parsed": parsed, "job_id": job_id, "queue_dir": str(qdir)},
                    session_id=room,
                )
                conn.commit()
                failed.append(
                    {
                        "job_id": job_id,
                        "room": room,
                        "night": night,
                        "error": "; ".join(errors),
                    }
                )
                continue

            try:
                pin_counts = (
                    pins.apply_pin_ops(conn, room, night, parsed.get("pin_ops"))
                    if pins_on and pins.has_pin_ops(parsed.get("pin_ops"))
                    else {"pinned": 0, "unpinned": 0}
                )
                digest = _limit_digest(parsed.get("digest") or "", max_tokens=limit_tokens)
                if digest:
                    _write_digest(conn, room, night, digest, f"queue:{model_name}", cfg=active_cfg)
                feedback = _extract_feedback(parsed)
                if feedback:
                    _write_feedback(room, night, feedback, f"queue:{model_name}", cfg=active_cfg)
                record_model_call(
                    conn, run_id, f"curate:{room}", prompt_text, raw_text, parsed, session_id=room
                )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                record_model_call(
                    conn,
                    run_id,
                    f"curate:{room}:error",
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
                        "night": night,
                        "error": str(exc),
                    }
                )
                continue

            _unlink_job_files(meta_path, prompt_path, result_path)
            item: dict[str, Any] = {
                "job_id": job_id,
                "room": room,
                "night": night,
                "digest_chars": len(digest),
                "model": model_name,
            }
            if any(pin_counts.values()):
                item["pin_ops"] = pin_counts
            if feedback:
                item["feedback_chars"] = len(feedback)
            imported.append(item)

    return {"imported": imported, "failed": failed}
