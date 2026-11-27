#!/usr/bin/env python3
"""Ingest Antigravity (agy) transcripts for configured rooms into Neroli."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import db  # noqa: E402
import loaders  # noqa: E402
from agy_adapter import DEFAULT_AGY_HOME, SOURCE, discover_agy_transcripts, export_agy_tree  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest Antigravity transcripts for configured agy sources."
    )
    parser.add_argument("--db", type=Path, default=db.DB)
    parser.add_argument(
        "--room",
        default=None,
        help="Optional room filter (defaults to all configured adapter='agy' sources).",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Ignore source_cursors and re-read all discovered transcripts.",
    )
    parser.add_argument(
        "--no-project-cards",
        action="store_true",
        help="Accepted for compatibility (native conversation_nodes mode never projects legacy turns).",
    )
    args = parser.parse_args(argv)

    cfg = config.load()
    sources = cfg.sources(adapter=SOURCE, room=args.room)
    if not sources:
        print(json.dumps({"rooms": {}, "note": "no matching agy sources"}, ensure_ascii=False, indent=2))
        return 0

    cursor_conn = db.connect(args.db) if (not args.full and args.db.exists()) else None
    batches: list[tuple[object, str, dict[str, tuple[float, int]] | None]] = []
    report: dict[str, object] = {"rooms": {}}
    try:
        for src in sources:
            agy_home = src.path or DEFAULT_AGY_HOME
            for room_name in src.rooms:
                if args.room and room_name != args.room:
                    continue
                room_cfg = cfg.room(room_name)
                if room_cfg is None or room_cfg.dir is None:
                    raise ValueError(
                        f"agy source for room {room_name!r} requires room.dir in config/rooms.json"
                    )
                conversations = discover_agy_transcripts(agy_home, room_cfg.dir)
                cursor_snapshot: dict[str, tuple[float, int]] | None = None
                if cursor_conn is not None:
                    changed_paths, cursor_snapshot = db.select_changed_files_by_cursor(
                        cursor_conn, SOURCE, room_name, [tpath for _, tpath in conversations]
                    )
                    changed_set = set(changed_paths)
                    selected_convs = [(cid, tpath) for cid, tpath in conversations if tpath in changed_set]
                else:
                    selected_convs = conversations
                if not selected_convs:
                    report["rooms"][room_name] = {
                        "conversations": 0,
                        "skipped_unchanged": len(conversations),
                        "nodes": 0,
                        "observations": 0,
                        "project_cards": False,
                        "card_model": cfg.card_profile_for(SOURCE, room_name).name if src.cards else None,
                    }
                    continue
                envelope = export_agy_tree(selected_convs, room=room_name)
                batch = loaders.load_conversation_tree(
                    envelope, Path(f"agy-{room_name}-tree.json"), cfg=cfg
                )
                batches.append((batch, room_name, cursor_snapshot))
                report["rooms"][room_name] = {
                    "conversations": len(selected_convs),
                    "nodes": len(batch.nodes),
                    "observations": len(batch.observations),
                    "project_cards": False,
                    "card_model": cfg.card_profile_for(SOURCE, room_name).name if src.cards else None,
                }
    finally:
        if cursor_conn is not None:
            cursor_conn.close()

    if args.dry_run:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    conn = db.connect(args.db)
    changed_sessions: list[str] = []
    try:
        for batch, room_name, cursor_snapshot in batches:
            changed_sessions.extend(
                db.ingest_conversation_tree(conn, batch, project_cards=False)
            )
            if cursor_snapshot is not None:
                db.save_source_cursors(conn, SOURCE, room_name, cursor_snapshot, prune_missing=True)
        report["result"] = {
            "stored_nodes": conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0],
            "stored_observations": conn.execute(
                "SELECT COUNT(*) FROM conversation_observations"
            ).fetchone()[0],
            "changed_card_sessions": len(set(changed_sessions)),
            "quick_check": conn.execute("PRAGMA quick_check").fetchone()[0],
        }
    finally:
        conn.close()

    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
