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
            "Neroli tools are view-first and return compact plain text aligned with "
            f"bin/recall.py ({v_hint}; rooms narrows "
            "results without granting access).\n"
            "- neroli_recall: one-shot entry point with 3 orthogonal axes: "
            "(1) Scope (equal priority: query, since/until/hours with YYYY-MM-DD "
            "or local offset e.g. 2026-10-31T22:00:00+08:00, cluster_id, rooms) — "
            "pass query for topic/entity clues (dynamically picks 1..max_lines "
            "genuinely relevant branches, and runner-up branches under '其他相关枝条' "
            "include a top matching headline preview); omit query and browse by time "
            "for temporal clues ('last night'/'yesterday') or when a query missed; "
            "pass cluster_id to drill into one branch (defaults to select='full' "
            "so all headlines unfold as a directory while expand still caps full "
            "bodies); for specific events by time, narrow since/until to a few hours "
            "or raise max_lines up to 12 so default 6 does not truncate branches. "
            "(2) Strategy select ('platter' default unless cluster_id is set, 'full', "
            "'sample'). (3) Detail (expand 0..6, include_raw=false, include_history=false).\n"
            "- Platter tiers: default select='platter' outputs 3 salience tiers "
            "(expanded cards, headline context, folded filler) without raw "
            "transcripts. include_raw defaults to false—avoid enabling it on "
            "initial recall because verbatim transcripts are very long.\n"
            f"- neroli_card: deep-read one card (card_id) or up to {max_batch_cards} "
            "cards at once (card_ids) with primary cluster & salience, optional "
            "include_raw=true (default false; use only when exact wording is needed) "
            "for room-owned transcript nodes, and context_window>0 for conversation "
            "siblings.\n"
            "- neroli_cluster: omit cluster_id to list top-level directories, or "
            "pass cluster_id to drill down branches and event timelines (defaults to "
            "select='full' to show all headlines; pass select='platter' to fold)."
        )
    if surface == "cli":
        return (
            "工作台里有只读检索工具 `./recall`（已锁定本房间可见视角，返回与 MCP 一致的紧凑纯文本）。随时先查再写：\n"
            "1. 检索与浏览（按线索选入口，可组合）：\n"
            "   - 搜话题/实体（混合词法 + 语义，按相关性动态选出真正相关的枝条，并在「其他相关枝条」附带最匹配 headline 预览）：`./recall 词1 词2` / `./recall 词1 词2 --expand 3` / `./recall 词1 --mode semantic`\n"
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
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, {src!r})
import submitcheck  # noqa: E402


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
    if errors:
        print("REJECTED:")
        for e in errors:
            print(f"- {{e}}")
        return 1
    (HERE / "submission.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
    print(f"PASS: {{submitcheck.summary(data)}}。已提交。")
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


def write_curator_submit(dest: Path, max_tokens: int) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    tool = dest / "submit"
    tool.write_text(
        _CURATOR_SUBMIT_TEMPLATE.format(src=str(SRC_DIR.resolve()), max_tokens=max_tokens),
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
