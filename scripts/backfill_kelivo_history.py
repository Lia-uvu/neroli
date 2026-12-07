#!/usr/bin/env python3
"""Backfill Kelivo backup archives into Neroli's canonical conversation tree.

Dry-run by default; pass ``--apply`` to write nodes and archive-root observations.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import loaders  # noqa: E402
from config import load_settings  # noqa: E402
from kelivo_adapter import DEFAULT_ASSISTANT_NAME, DEFAULT_MODEL_FILTER, build_kelivo_tree  # noqa: E402

DEFAULT_DB = ROOT / "data" / "fragments.db"


def _default_origin_data() -> Path | None:
    configured = load_settings().get("ingest", {}).get("origin_data_dir")
    return Path(configured) if configured else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dry-run or apply Kelivo history backfill.")
    parser.add_argument("inputs", nargs="*", type=Path, help="Optional explicit kelivo .zip or .db paths.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--origin-data", type=Path, default=_default_origin_data())
    parser.add_argument("--room", required=True, help="Target canonical room (checked against rooms.json).")
    parser.add_argument("--assistant-name", default=DEFAULT_ASSISTANT_NAME)
    parser.add_argument("--model-filter", default=DEFAULT_MODEL_FILTER)
    parser.add_argument("--apply", action="store_true", help="Write to DB; without this flag, dry-run only.")
    args = parser.parse_args(argv)

    if args.inputs:
        paths = sorted(args.inputs, key=str)
    else:
        if args.origin_data is None:
            parser.error("需要传入输入路径，或在 settings.ingest.origin_data_dir 配置默认目录")
        paths = sorted(args.origin_data.glob("kelivo_backup_*.zip"), key=str)

    if not paths:
        print("no Kelivo backup files found", file=sys.stderr)
        return 1

    model_filter = args.model_filter.strip() or None
    exported = build_kelivo_tree(
        paths,
        room=args.room,
        assistant_name=args.assistant_name,
        model_substring=model_filter,
    )
    report: dict[str, object] = {
        "mode": "apply" if args.apply else "dry-run",
        "source": exported.envelope["source"],
        "room": args.room,
        **exported.report,
    }
    if not args.apply:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    batch = loaders.load_conversation_tree(
        exported.envelope,
        Path(f"kelivo-{args.room}-tree.json"),
    )
    conn = db.connect(args.db)
    try:
        db.ingest_conversation_tree(conn, batch, project_cards=False)
        report["result"] = {
            "stored_nodes": conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0],
            "stored_observations": conn.execute("SELECT COUNT(*) FROM conversation_observations").fetchone()[0],
            "quick_check": conn.execute("PRAGMA quick_check").fetchone()[0],
        }
    finally:
        conn.close()
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
