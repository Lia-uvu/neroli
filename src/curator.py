"""Midlayer 模块（三）：夜间 curator 编排。

工作台导出 + 夜间 curator 调用：每房间导出材料与只读 recall/submit 包装脚本，
让该房间 agent 根据当前记忆树重写 digest，并维护 constants。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import sqlite3
import uuid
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
from policy import Field, View, parse_view

CURATOR_DIR = MEMORY / "data" / "curator"
PROMPT_FILE = MEMORY / "prompts" / "night-curator.md"


def _midlayer_settings(cfg: Config | None = None) -> dict:
    settings = (cfg.settings if cfg and cfg.settings else load_settings())
    return settings.get("midlayer", {})


def digest_max_tokens(*, cfg: Config | None = None) -> int:
    """digest 的注入预算（token 估算值）。提交门、落盘裁剪、prompt 告知共用一处。"""
    mid = _midlayer_settings(cfg)
    return int(mid.get("digest_max_tokens", mid.get("digest_max_chars", 1000)))


def constants_limits(*, cfg: Config | None = None) -> tuple[int, int]:
    """(max_items, max_chars) budget caps for rendering constants.md."""
    mid = _midlayer_settings(cfg)
    return int(mid.get("constants_max_items", 40)), int(mid.get("constants_max_chars", 4000))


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
    (dest / "view.db").unlink(missing_ok=True)

    view = parse_view(room)
    report = treesnap.render_report(
        conn,
        night=night,
        viewer=view,
        fresh_after_night=_last_digest_night(conn, room, night),
        fresh_from_success=True,
    )
    (dest / "tree-report.md").write_text(report, encoding="utf-8")
    (dest / "tree-full-picture.md").write_text(
        _render_mainline_paths(conn, view, night),
        encoding="utf-8",
    )
    (dest / "constants.json").write_text(
        json.dumps(_room_constants(conn, room), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (dest / "prev-digest.md").unlink(missing_ok=True)
    workbench.write_recall_wrapper(dest, db_path, room)
    workbench.write_curator_submit(dest, digest_max_tokens(cfg=active_cfg))
    (dest / "submission.json").unlink(missing_ok=True)
    return dest


def _render_mainline_paths(conn: sqlite3.Connection, view: View, night: str) -> str:
    """「各主线的来路」：直查主库 + policy.where，消除与 view.db / 快照层的 ID 错位。"""
    bright_since = (
        dt.date.fromisoformat(night) - dt.timedelta(days=6)
    ).isoformat()
    visible_sql, visible_params = policy.where(view, Field.CARD_ROW, "c")

    def sub_cards(cid: str) -> list:
        return conn.execute(
            f"""
            WITH RECURSIVE sub(id) AS (
              SELECT ?
              UNION
              SELECT cluster_id FROM clusters, sub WHERE parent_cluster_id = sub.id
            )
            SELECT c.headline, date(c.timestamp) AS d
            FROM cards c
            JOIN cluster_members m ON c.card_id = m.card_id
            WHERE m.cluster_id IN (SELECT id FROM sub)
              AND c.timestamp IS NOT NULL
              AND {visible_sql}
            ORDER BY c.timestamp
            """,
            (cid, *visible_params),
        ).fetchall()

    def kw(summary: str, n: int = 4) -> str:
        return "/".join(re.sub(r"\(\d+\)", "", w) for w in summary.split()[:n])

    lines = ["各主线的来路（子簇按时间排；⇢连着的是该段首末两张卡；编号可 ./recall --cluster 下钻）："]
    for rid, rsum in conn.execute(
        "SELECT cluster_id, summary FROM clusters WHERE parent_cluster_id IS NULL"
    ).fetchall():
        cards = sub_cards(rid)
        if not cards:
            continue
        lines.append(f"  {rid} {kw(rsum)}  {len(cards)}卡 {cards[0][1]}起")
        kids = []
        for kid, ksum in conn.execute(
            "SELECT cluster_id, summary FROM clusters WHERE parent_cluster_id = ?",
            (rid,),
        ).fetchall():
            kc = sub_cards(kid)
            if len(kc) >= 4:
                kids.append((kid, ksum, kc))
        seen_heads: set[str] = set()
        for kid, ksum, kc in sorted(kids, key=lambda k: k[2][0][1]):
            lo, hi = kc[0][1], kc[-1][1]
            bright = hi >= bright_since
            state = f"活到{hi[5:]}" if bright else f"{hi[5:]}熄"
            head = next((h for h, _ in kc if h not in seen_heads), kc[0][0])
            seen_heads.add(head)
            lines.append(f"    {kid}（{lo[5:]}生·{state}，{len(kc)}卡）{head} ⇢ {kc[-1][0]}")
            if bright and len(kc) >= 3 and kc[-2][0] != kc[-1][0]:
                lines.append(f"        近况：{kc[-2][0]}")
    return "\n".join(lines) + "\n"


def _room_constants(conn: sqlite3.Connection, room: str) -> list[dict]:
    """现有篮子：shared 全部 + 本房 private 的 active 条目。"""
    where_sql, params = policy.where(parse_view(room), Field.CONSTANT_ROW)
    rows = conn.execute(
        f"""
        SELECT constant_id, room, shared, content, source_card_id
        FROM constants
        WHERE status = 'active' AND {where_sql}
        ORDER BY first_seen
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def export_all_workbenches(
    conn: sqlite3.Connection,
    night: str | None = None,
    db_path: Path = DB,
    *,
    cfg: Config | None = None,
) -> list[Path]:
    """对所有启用的房间导出工作台，并清理过期夜。返回导出的目录列表。"""
    active_cfg = cfg or config.load()
    night = night or treesnap.tonight_night()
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


def _split_tree_report(text: str) -> tuple[str, str]:
    """把 tree-report 拆成新动静（diff）和顶层热度（heat）。"""
    marker = "今晚有新卡的线"
    pos = text.find(marker)
    if pos == -1:
        return text.strip() or "（无）", "（无）"
    return text[pos:].strip() or "（无）", text[:pos].strip() or "（无）"


def _fill_prompt(
    room: str, night: str, dest: Path, *, cfg: Config | None = None
) -> str:
    active_cfg = cfg or config.load()
    persona = _agent_persona_file(room, cfg=active_cfg).read_text(encoding="utf-8").strip()
    constants = _workbench_text(dest, "constants.json")
    digest = _workbench_text(dest, "prev-digest.md")
    tree_diff, tree_heat = _split_tree_report(_workbench_text(dest, "tree-report.md"))
    full_picture = _workbench_text(dest, "tree-full-picture.md")
    settings = active_cfg.settings or load_settings()
    template = fill_username(_prompt_template(), settings=settings)
    max_tok = str(digest_max_tokens(cfg=active_cfg))
    template = template.replace("{digest-max}", max_tok).replace("{digest_max}", max_tok)
    body = (
        template.replace("{agent-persona}", persona)
        .replace("{agent_persona}", persona)
        .replace("{pre-constant}", constants)
        .replace("{pre_constant}", constants)
        .replace("{pre-digest}", digest)
        .replace("{pre_digest}", digest)
        .replace("{tree-diff}", tree_diff)
        .replace("{tree_diff}", tree_diff)
        .replace("{tree-heat}", tree_heat)
        .replace("{tree_heat}", tree_heat)
        .replace("{tree-full-picture}", full_picture)
        .replace("{tree_full_picture}", full_picture)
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
    """每房间一次 agent 调用：看树 → 下钻 → 写近况小结 + constants 操作。"""
    active_cfg = cfg or config.load()
    night = night or treesnap.tonight_night()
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
            parsed = _read_submission(conn, room, dest, max_tokens=limit_tokens)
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
            parsed = _read_submission(conn, room, dest, max_tokens=limit_tokens)
            submitted = parsed is not None
            if not submitted:
                parsed = _parse_output(raw)
                known_ids = {c["constant_id"] for c in _room_constants(conn, room)}
                errors = submitcheck.check(parsed, known_ids, max_tokens=limit_tokens)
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
        ops = parsed.get("constants") or []
        if digest:
            _write_digest(conn, room, night, digest, model.name, cfg=active_cfg)
        applied = _apply_constants_ops(conn, room, ops)

        constants_md = parsed.get("constants_md")
        changed = any(applied[k] for k in ("add", "update", "retire"))
        custom_md_used = isinstance(constants_md, str) and bool(constants_md.strip())
        excess = 0
        if custom_md_used:
            _write_constants_md(room, constants_md, cfg=active_cfg)
        elif changed:
            excess = render_constants_md(conn, room, cfg=active_cfg)

        if applied.get("shared_changed"):
            for target_room in rooms:
                if target_room == room and (custom_md_used or changed):
                    continue
                render_constants_md(conn, target_room, cfg=active_cfg)

        conn.commit()
        results.append(
            {
                "room": room,
                "digest_chars": len(digest),
                "submitted": submitted,
                "constants": {k: v for k, v in applied.items() if k != "shared_changed"},
                "constants_md": custom_md_used,
                "constants_excess": excess,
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
    conn: sqlite3.Connection,
    room: str,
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
    known_ids = {c["constant_id"] for c in _room_constants(conn, room)}
    limit = max_tokens if max_tokens is not None else digest_max_tokens()
    ok = isinstance(data, dict) and not submitcheck.check(data, known_ids, max_tokens=limit)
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
        f"# 近况（更新至 {night}）\n\n> 夜间 curator 根据当前记忆树重写\n\n{body}\n",
        encoding="utf-8",
    )


def _apply_constants_ops(conn: sqlite3.Connection, room: str, ops: list) -> dict:
    """把 add / update / retire 增量指令落到 constants 表。shared=1 允许任意房间改删。"""
    now = dt.datetime.now(dt.UTC).isoformat()
    view = parse_view(room)
    where_sql, where_params = policy.where(view, Field.CONSTANT_ROW)
    counts: dict = {
        "add": 0,
        "update": 0,
        "retire": 0,
        "skipped": 0,
        "shared_changed": False,
    }
    for op in ops:
        if not isinstance(op, dict):
            counts["skipped"] += 1
            continue
        kind = op.get("op")
        if kind == "add":
            content = (op.get("content") or "").strip()
            if not content:
                counts["skipped"] += 1
                continue
            is_shared = 1 if op.get("shared") else 0
            conn.execute(
                """
                INSERT INTO constants
                (constant_id, room, shared, content, source_card_id, status, first_seen, updated_at)
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    "k_" + uuid.uuid4().hex[:8],
                    room,
                    is_shared,
                    content,
                    op.get("source_card_id"),
                    now,
                    now,
                ),
            )
            counts["add"] += 1
            if is_shared:
                counts["shared_changed"] = True
        elif kind == "update" and op.get("constant_id"):
            existing = conn.execute(
                "SELECT room, shared FROM constants WHERE constant_id = ?",
                (op["constant_id"],),
            ).fetchone()
            sets, params = [], []
            if "content" in op:
                sets.append("content = ?")
                params.append((op.get("content") or "").strip())
            if "shared" in op:
                sets.append("shared = ?")
                params.append(1 if op.get("shared") else 0)
            if not sets:
                counts["skipped"] += 1
                continue
            sets.append("updated_at = ?")
            params.extend([now, op["constant_id"], *where_params])
            cur = conn.execute(
                f"UPDATE constants SET {', '.join(sets)} WHERE constant_id = ? AND {where_sql}",
                params,
            )
            if cur.rowcount:
                counts["update"] += 1
                if (existing and existing["shared"]) or op.get("shared") is not None:
                    counts["shared_changed"] = True
            else:
                counts["skipped"] += 1
        elif kind == "retire" and op.get("constant_id"):
            existing = conn.execute(
                "SELECT room, shared FROM constants WHERE constant_id = ?",
                (op["constant_id"],),
            ).fetchone()
            cur = conn.execute(
                f"UPDATE constants SET status='retired', updated_at=? WHERE constant_id=? AND {where_sql}",
                (now, op["constant_id"], *where_params),
            )
            if cur.rowcount:
                counts["retire"] += 1
                if existing and existing["shared"]:
                    counts["shared_changed"] = True
            else:
                counts["skipped"] += 1
        else:
            counts["skipped"] += 1
    return counts


def render_constants_md(
    conn: sqlite3.Connection, room: str, *, cfg: Config | None = None
) -> int:
    """重渲染 room_dir/constants.md：全院 shared + 本房 private；带硬预算上限。

    Returns the number of truncated items (0 if within budget).
    """
    view = parse_view(room)
    private_where, private_params = policy.where(view, Field.PRIVATE_CONSTANT)
    shared_rows = conn.execute(
        "SELECT content FROM constants WHERE status='active' AND shared=1 ORDER BY first_seen"
    ).fetchall()
    private_rows = conn.execute(
        f"""
        SELECT content FROM constants
        WHERE status='active' AND shared=0 AND {private_where}
        ORDER BY first_seen
        """,
        private_params,
    ).fetchall()

    max_items, max_chars = constants_limits(cfg=cfg)
    shared_items = [f"- {r['content']}" for r in shared_rows]
    private_items = [f"- {r['content']}" for r in private_rows]
    total_items = len(shared_items) + len(private_items)

    header = [
        f"# constants — {room}",
        "",
        "> 永久有效的事实篮子，夜间 curator 维护。shared 段全院可见。",
        "",
    ]

    def build_lines(s_list: list[str], p_list: list[str], excess_n: int) -> list[str]:
        out = [*header, "## 全院共享"]
        out += s_list or ["- （空）"]
        out.append("")
        out.append(f"## 本房（{room}）")
        out += p_list or ["- （空）"]
        if excess_n > 0:
            out.append("")
            out.append(f"> 超额 {excess_n} 条（已按预算上限截断）")
        return out

    kept_shared: list[str] = []
    kept_private: list[str] = []
    for item in shared_items:
        if len(kept_shared) + len(kept_private) >= max_items:
            break
        candidate_text = "\n".join(build_lines([*kept_shared, item], kept_private, 1)) + "\n"
        if len(candidate_text) > max_chars:
            break
        kept_shared.append(item)

    for item in private_items:
        if len(kept_shared) + len(kept_private) >= max_items:
            break
        candidate_text = "\n".join(build_lines(kept_shared, [*kept_private, item], 1)) + "\n"
        if len(candidate_text) > max_chars:
            break
        kept_private.append(item)

    excess = max(0, total_items - (len(kept_shared) + len(kept_private)))
    # If nothing was truncated, verify full render fits within max_chars too.
    text = "\n".join(build_lines(kept_shared, kept_private, excess)) + "\n"
    if excess == 0 and len(text) > max_chars:
        # Trim from private then shared until within max_chars with notice.
        while len(kept_private) or len(kept_shared):
            if kept_private:
                kept_private.pop()
            else:
                kept_shared.pop()
            excess = total_items - (len(kept_shared) + len(kept_private))
            text = "\n".join(build_lines(kept_shared, kept_private, excess)) + "\n"
            if len(text) <= max_chars:
                break

    path = _room_dir(room, cfg=cfg) / "constants.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return excess


def _write_constants_md(
    room: str, text: str, *, cfg: Config | None = None
) -> None:
    path = _room_dir(room, cfg=cfg) / "constants.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip("\n") + "\n", encoding="utf-8")
