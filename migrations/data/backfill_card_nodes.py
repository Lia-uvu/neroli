#!/usr/bin/env python3
"""Backfill missing ``card_nodes`` rows from ``turns`` -> ``conversation_nodes``.

Phase 1 data-only migration (no schema changes; PRAGMA user_version stays 15).
Defaults to ``--dry-run``: verifies ``(room, native_node_id)`` uniqueness and
reports per-source coverage without writing ``card_nodes``. Pass ``--apply``
after reviewing the dry-run report and taking a database backup.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

MEMORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = MEMORY_ROOT / "data" / "fragments.db"
REQUIRED_COVERAGE_SOURCES = ("claude-code", "phone", "legacy")
COVERAGE_THRESHOLD = 0.99
TEMP_INDEX_NAME = "temp_backfill_nodes_room_native_idx"


@dataclass
class SourceStats:
    total_cards: int = 0
    already_mapped: int = 0
    total_missing: int = 0
    fully_mapped: int = 0
    partially_mapped: int = 0
    no_turns: int = 0
    unmapped_turns: int = 0

    @property
    def coverage(self) -> float:
        if self.total_cards == 0:
            return 1.0
        return (self.already_mapped + self.fully_mapped) / self.total_cards


@dataclass
class BackfillReport:
    duplicate_room_native: int = 0
    total_missing_cards: int = 0
    rows_inserted: int = 0
    applied: bool = False
    by_source: dict[str, SourceStats] = field(default_factory=dict)
    low_coverage_sources: list[str] = field(default_factory=list)


def check_duplicate_room_native(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM (
            SELECT room, native_node_id
            FROM conversation_nodes
            GROUP BY room, native_node_id
            HAVING COUNT(*) > 1
        )
        """
    ).fetchone()
    return int(row[0] if row else 0)


def _missing_cards(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT c.card_id,
               c.session_id,
               c.turn_start,
               c.turn_end,
               c.room,
               COALESCE(c.source, 'legacy') AS source
        FROM cards c
        WHERE NOT EXISTS (
            SELECT 1 FROM card_nodes cn WHERE cn.card_id = c.card_id
        )
        ORDER BY c.card_id
        """
    ).fetchall()


def _resolve_card_nodes(
    conn: sqlite3.Connection, card: sqlite3.Row
) -> tuple[list[str], int, int]:
    """Return (ordered unique node_ids, turn_rows, unmapped_turns) for one card."""
    clauses = ["t.session_id = ?", "t.is_context = 0"]
    params: list[object] = [card["room"], card["session_id"]]
    start_round = card["turn_start"]
    end_round = card["turn_end"]
    if start_round is not None:
        hi = end_round if end_round is not None else start_round
        clauses.append("t.round BETWEEN ? AND ?")
        params.extend([start_round, hi])

    rows = conn.execute(
        f"""
        SELECT t.source_uuid,
               COALESCE(nd.node_id, nr.node_id) AS resolved_node_id
        FROM turns t
        LEFT JOIN conversation_nodes nd ON nd.node_id = t.source_uuid
        LEFT JOIN conversation_nodes nr
          ON nr.room = ? AND nr.native_node_id = t.source_uuid
        WHERE {' AND '.join(clauses)}
        ORDER BY t.round, t.message_seq, t.line_no
        """,
        params,
    ).fetchall()
    if not rows:
        return [], 0, 0

    node_ids: list[str] = []
    seen: set[str] = set()
    unmapped = 0
    for row in rows:
        nid = row["resolved_node_id"]
        if not nid:
            unmapped += 1
            continue
        if nid not in seen:
            seen.add(nid)
            node_ids.append(nid)
    return node_ids, len(rows), unmapped


def run_backfill(
    conn: sqlite3.Connection,
    *,
    apply: bool = False,
    allow_low_coverage: bool = False,
) -> BackfillReport:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    report = BackfillReport(applied=apply)
    duplicates = check_duplicate_room_native(conn)
    report.duplicate_room_native = duplicates
    if duplicates > 0:
        return report

    stats_by_source: dict[str, SourceStats] = defaultdict(SourceStats)
    pending_inserts: list[tuple[str, str, int]] = []

    try:
        conn.execute(
            f"CREATE INDEX IF NOT EXISTS {TEMP_INDEX_NAME} "
            "ON conversation_nodes(room, native_node_id)"
        )
        source_totals = conn.execute(
            """
            SELECT COALESCE(c.source, 'legacy') AS source,
                   COUNT(*) AS total_cards,
                   SUM(CASE WHEN EXISTS (
                       SELECT 1 FROM card_nodes cn WHERE cn.card_id = c.card_id
                   ) THEN 1 ELSE 0 END) AS already_mapped
            FROM cards c
            GROUP BY COALESCE(c.source, 'legacy')
            """
        ).fetchall()
        for row in source_totals:
            st = stats_by_source[str(row["source"] or "legacy")]
            st.total_cards = int(row["total_cards"] or 0)
            st.already_mapped = int(row["already_mapped"] or 0)

        missing = _missing_cards(conn)
        report.total_missing_cards = len(missing)

        for card in missing:
            src = str(card["source"] or "legacy")
            st = stats_by_source[src]
            st.total_missing += 1

            node_ids, turn_count, unmapped = _resolve_card_nodes(conn, card)
            if turn_count == 0:
                st.no_turns += 1
                continue
            if unmapped == 0:
                st.fully_mapped += 1
            elif node_ids:
                st.partially_mapped += 1
            else:
                st.unmapped_turns += 1

            for pos, node_id in enumerate(node_ids, start=1):
                pending_inserts.append((card["card_id"], node_id, pos))

        report.by_source = dict(sorted(stats_by_source.items()))
        for req_src in REQUIRED_COVERAGE_SOURCES:
            st = report.by_source.get(req_src)
            if st and st.total_cards > 0 and st.coverage < COVERAGE_THRESHOLD:
                report.low_coverage_sources.append(req_src)

        if apply and (not report.low_coverage_sources or allow_low_coverage):
            before = conn.total_changes
            with conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO card_nodes (card_id, node_id, position) "
                    "VALUES (?, ?, ?)",
                    pending_inserts,
                )
            report.rows_inserted = conn.total_changes - before
    finally:
        conn.execute(f"DROP INDEX IF EXISTS {TEMP_INDEX_NAME}")
        conn.commit()

    return report


def format_report(report: BackfillReport) -> str:
    mode = "APPLY" if report.applied else "DRY-RUN"
    lines = [
        f"card_nodes backfill [{mode}]:",
        f"  duplicate (room, native_node_id): {report.duplicate_room_native}",
        f"  cards missing card_nodes: {report.total_missing_cards}",
    ]
    for src, st in report.by_source.items():
        pct = st.coverage * 100.0
        lines.append(
            f"  - {src}: total={st.total_cards}, already_mapped={st.already_mapped}, "
            f"missing={st.total_missing}, newly_mapped={st.fully_mapped} ({pct:.2f}%), "
            f"partially_mapped={st.partially_mapped}, "
            f"no_turns={st.no_turns}, unmapped_turns={st.unmapped_turns}"
        )
    if report.low_coverage_sources:
        lines.append(
            "  LOW COVERAGE (< 99%): " + ", ".join(report.low_coverage_sources)
        )
    if report.applied:
        lines.append(f"  rows inserted into card_nodes: {report.rows_inserted}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill missing card_nodes rows from turns and conversation_nodes."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Analyze mapping coverage and print report without writing (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Insert mapped card_nodes rows inside a transaction.",
    )
    parser.add_argument(
        "--allow-low-coverage",
        action="store_true",
        help="Allow exit 0 / apply even if a required source is below 99%% coverage.",
    )
    args = parser.parse_args(argv)

    if not args.db.is_file():
        print(f"error: database does not exist: {args.db}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(str(args.db), timeout=30)
    try:
        report = run_backfill(
            conn,
            apply=bool(args.apply),
            allow_low_coverage=bool(args.allow_low_coverage),
        )
    finally:
        conn.close()

    print(format_report(report))
    if report.duplicate_room_native > 0:
        print(
            "ABORT: duplicate (room, native_node_id) rows detected in conversation_nodes",
            file=sys.stderr,
        )
        return 1
    if report.low_coverage_sources and not args.allow_low_coverage:
        print(
            "ABORT: coverage below 99% threshold for: "
            + ", ".join(report.low_coverage_sources),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
