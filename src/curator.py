"""Midlayer 模块（三）：夜间 curator 编排。

工作台导出 + 夜间 curator 调用：每房间导出海马体全景树与只读 recall/submit 包装脚本，
让该房间 agent 结合自身 persona 与检索结果白纸重写 digest.md。
"""
from __future__ import annotations

import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Callable

import config
import policy
import submitcheck
import treesnap
import workbench
from config import MEMORY, Config, fill_username, load_settings
from db import DB, create_pipeline_run, record_model_call
from model import ModelRunner, model_attempts
from policy import Field, parse_view

CURATOR_DIR = MEMORY / "data" / "curator"
PROMPT_FILE = MEMORY / "prompts" / "night-curator.md"


def _midlayer_settings(cfg: Config | None = None) -> dict:
    settings = (cfg.settings if cfg and cfg.settings else load_settings())
    return settings.get("midlayer", {})


def digest_max_tokens(*, cfg: Config | None = None) -> int:
    """digest 的注入预算（token 估算值）。提交门、落盘裁剪、prompt 告知共用一处。"""
    mid = _midlayer_settings(cfg)
    return int(mid.get("digest_max_tokens", mid.get("digest_max_chars", 1000)))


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
    tree_view = treesnap.render_report(
        conn,
        night=night,
        viewer=view,
        fresh_after_night=_last_digest_night(conn, room, night),
        fresh_from_success=True,
    )
    (dest / "tree-view.md").write_text(tree_view, encoding="utf-8")
    workbench.write_recall_wrapper(dest, db_path, room)
    workbench.write_curator_submit(dest, digest_max_tokens(cfg=active_cfg))
    return dest


def export_all_workbenches(
    conn: sqlite3.Connection,
    night: str | None = None,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
) -> list[Path]:
    """对所有启用的房间导出工作台，并清理过期夜。返回导出的目录列表。"""
    active_cfg = cfg or config.load()
    night = night or treesnap.tonight_night(cfg=active_cfg)
    rooms = curate_rooms(cfg=active_cfg)
    dests = [export_workbench(conn, room, night, db_path, cfg=active_cfg) for room in rooms]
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


def _fill_prompt(
    room: str, night: str, dest: Path, *, cfg: Config | None = None
) -> str:
    active_cfg = cfg or config.load()
    persona = _agent_persona_file(room, cfg=active_cfg).read_text(encoding="utf-8").strip()
    tree_view = _workbench_text(dest, "tree-view.md")
    settings = active_cfg.settings or load_settings()
    template = fill_username(_prompt_template(), settings=settings)
    max_tok = str(digest_max_tokens(cfg=active_cfg))
    template = template.replace("{digest-max}", max_tok).replace("{digest_max}", max_tok)
    body = (
        template.replace("{agent-persona}", persona)
        .replace("{agent_persona}", persona)
        .replace("{tree-view}", tree_view)
        .replace("{tree_view}", tree_view)
    )
    return f"# 今晚 {night}，房间：{room}\n\n{body}"


def run_curation(
    conn: sqlite3.Connection,
    model_factory: Callable[[str], ModelRunner],
    night: str | None = None,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
) -> list[dict]:
    """每房间一次 agent 调用：看树 → 带 persona 推理并下钻 → 重写 digest。"""
    active_cfg = cfg or config.load()
    night = night or treesnap.tonight_night(cfg=active_cfg)
    rooms = curate_rooms(cfg=active_cfg)
    persona_files = [_agent_persona_file(room, cfg=active_cfg) for room in rooms]
    run_id = create_pipeline_run(conn, "curate", PROMPT_FILE, persona_files)
    results = []
    limit_tokens = digest_max_tokens(cfg=active_cfg)
    for room in rooms:
        n_fresh = fresh_card_count(conn, room, night)
        if not n_fresh:
            results.append({"room": room, "skipped": "no-fresh-cards"})
            continue
        dest = export_workbench(conn, room, night, db_path, cfg=active_cfg)
        model = model_factory(str(dest))
        prompt = _fill_prompt(room, night, dest, cfg=active_cfg)
        try:
            raw = model.run(prompt)
        except Exception as error:
            _record_model_attempts(conn, run_id, room, prompt, model)
            parsed = _read_submission(dest, max_tokens=limit_tokens)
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
                raise
            raw = f"(stdout empty, recovered from submission.json: {error})"
            submitted = True
        else:
            _record_model_attempts(conn, run_id, room, prompt, model)
            parsed = _read_submission(dest, max_tokens=limit_tokens)
            submitted = parsed is not None
            if not submitted:
                parsed = _parse_output(raw)
                errors = submitcheck.check(parsed, max_tokens=limit_tokens)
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
                    raise RuntimeError(
                        "curator produced no valid submission: " + "; ".join(errors)
                    )
        record_model_call(conn, run_id, f"curate:{room}", prompt, raw, parsed, session_id=room)
        digest = _limit_digest(parsed.get("digest") or "", max_tokens=limit_tokens)
        if digest:
            _write_digest(conn, room, night, digest, model.name, cfg=active_cfg)

        conn.commit()
        results.append(
            {
                "room": room,
                "digest_chars": len(digest),
                "submitted": submitted,
            }
        )
    cleanup_old_workbenches(cfg=active_cfg)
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
