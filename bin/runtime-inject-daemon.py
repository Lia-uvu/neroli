#!/usr/bin/env python3
"""Persistent UDS daemon entrypoint for Neroli runtime pointer injection."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "vendor"))

from db import DB  # noqa: E402
from retrieval.runtime_daemon import DEFAULT_SOCKET_PATH, serve_forever  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Neroli runtime_inject Unix socket daemon")
    ap.add_argument("--socket", type=Path, default=DEFAULT_SOCKET_PATH, help="Unix socket path")
    ap.add_argument("--db", type=Path, default=DB, help="SQLite database path")
    args = ap.parse_args(argv)
    return serve_forever(socket_path=args.socket, db_path=args.db)


if __name__ == "__main__":
    raise SystemExit(main())
