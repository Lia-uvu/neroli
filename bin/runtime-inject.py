#!/usr/bin/env python3
"""Fast entrypoint for Neroli runtime pointer injection (AGY PreInvocation hook)."""
from __future__ import annotations

import json
import sys
from pathlib import Path


def _fast_exit_if_followup() -> str | None:
    """Short-circuit invocationNum != 0 before importing retrieval/jieba/sqlite."""
    if "--stdin-agy" not in sys.argv[1:]:
        return None
    raw = sys.stdin.read()
    if not raw.strip():
        print("{}")
        raise SystemExit(0)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print("{}")
        raise SystemExit(0)
    if not isinstance(payload, dict) or payload.get("invocationNum", 0) != 0:
        print("{}")
        raise SystemExit(0)
    return raw


if __name__ == "__main__":
    cached_stdin = _fast_exit_if_followup()
    if cached_stdin is not None:
        import io
        sys.stdin = io.StringIO(cached_stdin)

    ROOT = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT / "vendor"))

    from retrieval.runtime import main  # noqa: E402

    raise SystemExit(main())
