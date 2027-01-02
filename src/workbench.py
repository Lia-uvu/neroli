"""Minimal headless-agent workbench helpers (no view.db sandbox copy).

Both curator and last24 write a 3-line read-only ./recall wrapper that connects
directly to the canonical database with the room's viewer, plus a ./submit gate.
"""
from __future__ import annotations

import shlex
import stat
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent


def _make_executable(path: Path) -> None:
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def write_recall_wrapper(dest: Path, db_path: Path, room: str) -> Path:
    """Write a read-only ./recall shell wrapper targeting the main DB and logging invocations."""
    dest.mkdir(parents=True, exist_ok=True)
    # Remove any legacy view.db sandbox copy from prior versions.
    (dest / "view.db").unlink(missing_ok=True)
    recall_py = shlex.quote(str((SRC_DIR.parent / "bin" / "recall.py").resolve()))
    db_arg = shlex.quote(str(db_path.resolve()))
    viewer_arg = shlex.quote(room)
    log_arg = shlex.quote(str((dest / "recall.log").resolve()))
    script = (
        "#!/usr/bin/env sh\n"
        "set -eu\n"
        f'printf \'%s\\t%s\\n\' "$(date \'+%Y-%m-%dT%H:%M:%S%z\')" "$*" >> {log_arg} 2>/dev/null || true\n'
        f'exec python3 {recall_py} --db {db_arg} --viewer {viewer_arg} --readonly "$@"\n'
    )
    tool = dest / "recall"
    tool.write_text(script, encoding="utf-8")
    _make_executable(tool)
    return tool


def count_recall_calls(dest: Path) -> int:
    """Count logged ./recall invocations inside a workbench directory."""
    log_path = dest / "recall.log"
    if not log_path.exists():
        return 0
    return sum(1 for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())


def render_recall_guide(
    surface: str,
    *,
    viewer_hint: str | None = None,
    max_batch_cards: int = 12,
) -> str:
    """Single source of truth for Neroli retrieval usage guidance across MCP and workbench CLI.

    Both ``mcp_server`` (initialize instructions) and ``curator`` (``{recall-tools}``
    in ``prompts/night-curator.md``) render from this function so retrieval routing,
    platter tiers, fallback heuristics, and raw-transcript warnings never drift.
    """
    if surface == "mcp":
        v_hint = viewer_hint or "viewer is a room name, room list, or '*'"
        return (
            f"Neroli memory tools ({v_hint}; rooms narrows results without expanding access):\n\n"
            "- `neroli_recall`: main retrieval entry — combine `query`, `tag` (cross-branch synonym timeline), "
            "`since`/`until`/`hours`, `cluster_id`, and `select` (returns 1..max_lines branches + '其他相关枝条' preview headlines).\n"
            f"- `neroli_card`: deep-read 1 card (`card_id`) or up to {max_batch_cards} (`card_ids`), "
            "fetch conversation siblings (`context_window>0`), or load raw transcripts.\n"
            "- `neroli_cluster`: omit `cluster_id` to list top-level topics; pass `cluster_id` "
            "to inspect branch hierarchy and timeline.\n\n"
            "Rules:\n"
            "- Read card bodies first; keep `include_raw=false` and `include_history=false` unless "
            "exact original wording is needed (transcripts are very long).\n"
            "- When the clue is temporal ('last night', 'yesterday') or `query` misses an expected "
            "event, omit `query` and browse by time (`since`/`until` or `hours`)."
        )
    if surface == "cli":
        return (
            "工作台里有只读检索工具 `./recall`（已锁定本房间可见视角，返回与 MCP 一致的紧凑纯文本）。随时先查再写：\n"
            "1. 检索与浏览（按线索选入口，可组合）：\n"
            "   - 搜话题/实体（混合词法 + 语义，按相关性动态选出真正相关的枝条，并在「其他相关枝条」附带最匹配 headline 预览）：`./recall 词1 词2` / `./recall 词1 词2 --expand 3` / `./recall 词1 --mode semantic`\n"
            "   - 按标签/规范实体拉跨簇扁平时间线（自动经 `tag_entity_map` 展开同义标签，默认展开全部标题）：`./recall --tag <标签>`\n"
            "   - 按时间逛（偏时间线索，或关键词搜漏时改用时间窗核实；支持 `YYYY-MM-DD` 或带时区时间戳如 `2026-10-31T22:00:00+08:00`）：`./recall --time <起> [止]` / `./recall --hours 24`\n"
            "   - 下钻树枝或列顶层目录（`--cluster` 默认 `select=full` 展开全部 headline，`--select platter` 可折叠过程卡）：`./recall --cluster <ID>` / `./recall --top`\n"
            "   - 按房间过滤结果（可加在查询 / `--time` / `--cluster` 后，不扩大权限）：`--room <房间>` 或 `--rooms r1 r2`（如 `./recall --time <起> [止] --room room-a`）\n"
            "   - 拼盘与展开粒度：默认 `--select platter` 按显著度分三层输出（展开关键/命中卡、headline 上下文、折叠过程卡），`--select full` 全部展开；`--expand N` 控制展开正文卡数（默认 3）。\n"
            "2. 读卡与上下文：\n"
            "   - 读单卡或多卡正文（含主属簇与显著度）：`./recall --card <ID1> [ID2 ...]`\n"
            "   - 看同对话前后兄弟卡：`./recall --card <ID1> [ID2 ...] --around` / `./recall --card <ID1> [ID2 ...] --before 5 --expand 3`\n"
            "   - 原始对话（默认关闭）：`--raw`（可配 `--raw-context N`）仅对本房卡片附带逐字原文；原文通常很长，先看卡片正文，确需核对逐字原话时再加。"
        )
    raise ValueError(f"unsupported recall guide surface: {surface!r}")


_CURATOR_SUBMIT_TEMPLATE = '''#!/usr/bin/env python3
"""工作台提交口：夜间维护的结果从这里交，不要自己写文件。

用法：./submit result.json   或   cat result.json | ./submit
校验通过打印 PASS 并落 submission.json（重复提交覆盖）；不过打印 REJECTED
和逐条原因，改完重交。token 预算和字段都在这里审，交到 PASS 为止。
"""
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, {src!r})
import submitcheck  # noqa: E402

PINS_ENABLED = {pins_enabled!r}
PINS_MAX_CARDS = {pins_max_cards}
DB_PATH = {db_path!r}
ROOM = {room!r}


def main():
    if len(sys.argv) > 1 and sys.argv[1] != "-":
        text = Path(sys.argv[1]).read_text(encoding="utf-8")
    else:
        text = sys.stdin.read()
    try:
        data = json.loads(text)
    except ValueError as e:
        print(f"REJECTED: 不是合法 JSON（{{e}}）")
        return 1
    errors = submitcheck.check(data, max_tokens={max_tokens})
    pins_note = ""
    raw_pin_ops = data.get("pin_ops") if isinstance(data, dict) else None
    has_pin_ops = isinstance(raw_pin_ops, dict) and bool(
        (raw_pin_ops.get("pin") or []) or (raw_pin_ops.get("unpin") or [])
    )
    if not errors and not PINS_ENABLED and has_pin_ops:
        errors.append(f"房间 {{ROOM!r}} 未启用图钉板，不能提交 pin_ops")
    if not errors and PINS_ENABLED and DB_PATH and ROOM:
        import pins  # noqa: E402
        import policy  # noqa: E402

        conn = sqlite3.connect(f"file:{{DB_PATH}}?mode=ro", uri=True, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        try:
            errors.extend(
                pins.validate_pin_ops(
                    conn,
                    ROOM,
                    policy.parse_view(ROOM),
                    raw_pin_ops,
                    max_cards=PINS_MAX_CARDS,
                )
            )
            if not errors:
                pin_count = pins.board_usage_after_ops(conn, ROOM, raw_pin_ops)
                pins_note = f"，图钉 {{pin_count}}/{{PINS_MAX_CARDS}} 张"
        finally:
            conn.close()
    if errors:
        print("REJECTED:")
        for e in errors:
            print(f"- {{e}}")
        return 1
    (HERE / "submission.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    print(f"PASS: {{submitcheck.summary(data)}}{{pins_note}}。已提交。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


_LAST24_SUBMIT_TEMPLATE = '''#!/usr/bin/env python3
"""Submit a last-24 summary for validation and final recheck."""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, {src!r})
import summarycheck  # noqa: E402


def main():
    if len(sys.argv) > 1 and sys.argv[1] != "-":
        text = Path(sys.argv[1]).read_text(encoding="utf-8")
    else:
        text = sys.stdin.read()
    try:
        data = json.loads(text)
    except ValueError as error:
        print(f"REJECTED: 不是合法 JSON（{{error}}）")
        return 1
    errors = summarycheck.check(data, max_chars={max_chars})
    if errors:
        print("REJECTED:")
        for error in errors:
            print(f"- {{error}}")
        return 1
    (HERE / "submission.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    print(f"PASS: {{summarycheck.summary(data)}}。已提交。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def write_curator_submit(
    dest: Path,
    max_tokens: int,
    *,
    db_path: Path | None = None,
    room: str | None = None,
    pins_enabled: bool = False,
    pins_max_cards: int = 25,
) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    tool = dest / "submit"
    db_str = str(db_path.resolve()) if db_path is not None else ""
    tool.write_text(
        _CURATOR_SUBMIT_TEMPLATE.format(
            src=str(SRC_DIR.resolve()),
            max_tokens=max_tokens,
            pins_enabled=bool(pins_enabled),
            pins_max_cards=int(pins_max_cards),
            db_path=db_str,
            room=room or "",
        ),
        encoding="utf-8",
    )
    _make_executable(tool)
    return tool


def write_last24_submit(dest: Path, max_chars: int) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    tool = dest / "submit"
    tool.write_text(
        _LAST24_SUBMIT_TEMPLATE.format(src=str(SRC_DIR.resolve()), max_chars=max_chars),
        encoding="utf-8",
    )
    _make_executable(tool)
    return tool
