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
    """Write a 3-line read-only ./recall shell wrapper targeting the main DB."""
    dest.mkdir(parents=True, exist_ok=True)
    # Remove any legacy view.db sandbox copy from prior versions.
    (dest / "view.db").unlink(missing_ok=True)
    retrieval_py = shlex.quote(str((SRC_DIR / "retrieval.py").resolve()))
    db_arg = shlex.quote(str(db_path.resolve()))
    viewer_arg = shlex.quote(room)
    script = (
        "#!/usr/bin/env sh\n"
        "set -eu\n"
        f'exec python3 {retrieval_py} --db {db_arg} --viewer {viewer_arg} --readonly "$@"\n'
    )
    tool = dest / "recall"
    tool.write_text(script, encoding="utf-8")
    _make_executable(tool)
    return tool


_CURATOR_SUBMIT_TEMPLATE = '''#!/usr/bin/env python3
"""工作台提交口：夜间维护的结果从这里交，不要自己写文件。

用法：./submit result.json   或   cat result.json | ./submit
校验通过打印 PASS 并落 submission.json（重复提交覆盖）；不过打印 REJECTED
和逐条原因，改完重交。token 预算、字段、constant_id 都在这里审，交到 PASS 为止。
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
    try:
        basket = json.loads((HERE / "constants.json").read_text(encoding="utf-8"))
        known_ids = {{c.get("constant_id") for c in basket}}
    except (OSError, ValueError):
        known_ids = None
    errors = submitcheck.check(data, known_ids, max_tokens={max_tokens})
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
