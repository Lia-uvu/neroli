#!/usr/bin/env python3
"""Fast entrypoint for Neroli runtime pointer injection (AGY PreInvocation hook).

Short-circuits follow-up invocations (``invocationNum != 0``) and tries the warm
local Unix-domain-socket daemon before importing ``retrieval`` / ``jieba`` /
``sqlite3``. Falls back transparently to in-process execution on any socket error.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import socket
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOCKET_PATH = ROOT / "data" / "runtime-inject.sock"

_BYPASS_DAEMON_FLAGS = frozenset({
    "--no-daemon",
    "--no-llm",
    "--dry-run",
    "--debug",
    "--db",
    "--mute-card",
    "--mute-cluster",
    "--unmute-card",
    "--sync-mutes",
    "-h",
    "--help",
})


def _fast_exit_if_followup(argv: list[str]) -> str | None:
    """Short-circuit invocationNum != 0 before importing retrieval/jieba/sqlite."""
    if "--stdin-agy" not in argv:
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


def _extract_flag_value(argv: list[str], flag: str) -> str | None:
    for i, tok in enumerate(argv):
        if tok == flag and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith(f"{flag}="):
            return tok.split("=", 1)[1]
    return None


def _can_use_daemon(argv: list[str]) -> bool:
    if "--stdin-agy" not in argv:
        return False
    for tok in argv:
        flag = tok.split("=", 1)[0]
        if flag in _BYPASS_DAEMON_FLAGS:
            return False
    return True


def _try_daemon(argv: list[str], raw_stdin: str) -> str | None:
    sock_override = _extract_flag_value(argv, "--socket")
    sock_path = Path(sock_override) if sock_override else DEFAULT_SOCKET_PATH
    if not sock_path.exists():
        return None
    try:
        payload = json.loads(raw_stdin)
    except json.JSONDecodeError:
        return None
    req = {
        "payload": payload,
        "viewer": _extract_flag_value(argv, "--viewer") or os.environ.get("NEROLI_VIEWER") or "",
        "state_file": _extract_flag_value(argv, "--state-file"),
        "conversation_id": _extract_flag_value(argv, "--conversation-id") or "default",
        "muted_file": _extract_flag_value(argv, "--muted-file"),
    }
    encoded = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.05)
            sock.connect(str(sock_path))
            sock.settimeout(3.8)
            sock.sendall(encoded)
            chunks: list[bytes] = []
            total = 0
            while total < 1024 * 1024:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if b"\n" in chunk:
                    break
        line = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8")
        if not line:
            return None
        resp = json.loads(line)
        if isinstance(resp, dict) and isinstance(resp.get("output"), dict):
            return json.dumps(resp["output"], ensure_ascii=False)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _strip_client_only_flags(argv: list[str]) -> list[str]:
    out: list[str] = []
    skip_next = False
    for tok in argv:
        if skip_next:
            skip_next = False
            continue
        if tok in ("--no-daemon",):
            continue
        if tok == "--socket":
            skip_next = True
            continue
        if tok.startswith("--socket="):
            continue
        out.append(tok)
    return out


if __name__ == "__main__":
    raw_argv = sys.argv[1:]
    cached_stdin = _fast_exit_if_followup(raw_argv)
    if cached_stdin is not None and _can_use_daemon(raw_argv):
        daemon_reply = _try_daemon(raw_argv, cached_stdin)
        if daemon_reply is not None:
            print(daemon_reply)
            raise SystemExit(0)

    if cached_stdin is not None:
        sys.stdin = io.StringIO(cached_stdin)

    sys.argv = [sys.argv[0], *_strip_client_only_flags(raw_argv)]
    sys.path.insert(0, str(ROOT / "src"))
    sys.path.insert(0, str(ROOT / "vendor"))

    from runtime_inject import main  # noqa: E402

    raise SystemExit(main())
