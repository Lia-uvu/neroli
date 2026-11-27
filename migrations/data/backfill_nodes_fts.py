#!/usr/bin/env python3
"""Backfill conversation_nodes_fts from canonical conversation_nodes (jieba tokenized)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rebuild conversation_nodes_fts from conversation_nodes."
    )
    parser.add_argument("--db", type=Path, default=db.DB)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.dry_run:
        conn = db.connect_readonly(args.db) if hasattr(db, "connect_readonly") else db.connect(args.db)
        try:
            eligible = conn.execute(
                """
                SELECT COUNT(*) FROM conversation_nodes
                WHERE kind = 'message' AND TRIM(COALESCE(text, '')) != ''
                """
            ).fetchone()[0]
            indexed = conn.execute("SELECT COUNT(*) FROM conversation_nodes_fts").fetchone()[0]
            print(
                json.dumps(
                    {
                        "mode": "dry-run",
                        "eligible_nodes": eligible,
                        "indexed_nodes": indexed,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        finally:
            conn.close()

    conn = db.connect(args.db)
    try:
        indexed = db.rebuild_conversation_nodes_fts(conn)
        quick_check = conn.execute("PRAGMA quick_check").fetchone()[0]
        print(
            json.dumps(
                {
                    "mode": "applied",
                    "indexed_nodes": indexed,
                    "quick_check": quick_check,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
