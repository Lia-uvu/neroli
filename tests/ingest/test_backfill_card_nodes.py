"""Tests for migrations/data/backfill_card_nodes.py and the write-card invariant."""
from __future__ import annotations

import importlib.util
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
from memory_types import Message  # noqa: E402


def _load_backfill_module():
    path = ROOT / "migrations" / "data" / "backfill_card_nodes.py"
    spec = importlib.util.spec_from_file_location("backfill_card_nodes", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["backfill_card_nodes"] = module
    spec.loader.exec_module(module)
    return module


backfill = _load_backfill_module()


class BackfillCardNodesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.conn = db.connect(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _add_node_and_turn(
        self,
        *,
        session_id: str,
        room: str,
        source: str,
        rnd: int,
        node_id: str,
        native_node_id: str,
        source_uuid: str,
        text: str = "hello",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, parent_node_id,
             occurred_at, kind, source_type, role, text, message_json)
            VALUES (?, ?, ?, ?, NULL, '2026-08-03T12:00:00Z',
                    'message', 'message', 'user', ?, '{}')
            """,
            (node_id, source, room, native_node_id, text),
        )
        db.ingest_turns(
            self.conn,
            [
                Message(
                    role="user",
                    speaker="User",
                    text=text,
                    timestamp="2026-08-03T12:00:00Z",
                    session_id=session_id,
                    seq=rnd,
                    round=rnd,
                    label=str(rnd),
                    source=source,
                    source_uuid=source_uuid,
                    message_seq=1,
                    line_no=rnd,
                )
            ],
        )

    def test_dry_run_apply_idempotency_and_unmapped_legacy_card(self) -> None:
        # 1. claude-code card matching via (room, native_node_id = source_uuid)
        self._add_node_and_turn(
            session_id="cc-sess",
            room="den",
            source="claude-code",
            rnd=1,
            node_id="canon:cc-1",
            native_node_id="cc-raw-1",
            source_uuid="cc-raw-1",
        )
        db.insert_card(
            self.conn,
            {
                "card_id": "cc-sess#1",
                "session_id": "cc-sess",
                "turns": [1, 1],
                "headline": "cc headline",
                "share": "cc shared note",
                "private": "",
                "room": "den",
                "source": "claude-code",
                "tags": ["cc"],
            },
        )

        # 2. phone card matching via direct node_id = source_uuid
        self._add_node_and_turn(
            session_id="ph-sess",
            room="loft",
            source="phone",
            rnd=1,
            node_id="ph-node-1",
            native_node_id="ph-native-1",
            source_uuid="ph-node-1",
        )
        db.insert_card(
            self.conn,
            {
                "card_id": "ph-sess#1",
                "session_id": "ph-sess",
                "turns": [1, 1],
                "headline": "phone headline",
                "share": "phone shared note",
                "private": "",
                "room": "loft",
                "source": "phone",
                "tags": ["phone"],
            },
        )

        # 3. legacy cards: 100 mappable + 1 unmapped (no turns), so coverage = 99.01% >= 99%
        for i in range(100):
            sid = f"leg-{i}"
            self._add_node_and_turn(
                session_id=sid,
                room="den",
                source="legacy",
                rnd=1,
                node_id=f"canon:leg-{i}",
                native_node_id=f"leg-raw-{i}",
                source_uuid=f"leg-raw-{i}",
            )
            db.insert_card(
                self.conn,
                {
                    "card_id": f"{sid}#1",
                    "session_id": sid,
                    "turns": [1, 1],
                    "headline": f"legacy {i}",
                    "share": "legacy mapped",
                    "private": "",
                    "room": "den",
                    "source": "legacy",
                },
            )
        db.insert_card(
            self.conn,
            {
                "card_id": "leg-orphan#1",
                "session_id": "leg-orphan",
                "turns": [1, 1],
                "headline": "rare ancient orphan card",
                "share": "searchable orphan memory",
                "private": "",
                "room": "den",
                "source": "legacy",
            },
        )
        self.conn.commit()
        self.conn.close()

        # Dry-run writes nothing and removes temp index
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = backfill.main(["--db", str(self.db_path), "--dry-run"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("DRY-RUN", buf.getvalue())

        self.conn = db.connect(self.db_path)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM card_nodes").fetchone()[0], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
                (backfill.TEMP_INDEX_NAME,),
            ).fetchall(),
            [],
        )
        self.conn.close()

        # Apply writes mapped cards cleanly
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = backfill.main(["--db", str(self.db_path), "--apply"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("rows inserted into card_nodes: 102", buf.getvalue())

        self.conn = db.connect(self.db_path)
        mapped = {
            (r["card_id"], r["node_id"], r["position"])
            for r in self.conn.execute("SELECT card_id, node_id, position FROM card_nodes").fetchall()
        }
        self.assertIn(("cc-sess#1", "canon:cc-1", 1), mapped)
        self.assertIn(("ph-sess#1", "ph-node-1", 1), mapped)
        self.assertEqual(len(mapped), 102)
        # Unmapped orphan card stays present and FTS-searchable
        fts_hits = [
            r[0]
            for r in self.conn.execute(
                "SELECT card_id FROM cards_fts WHERE cards_fts MATCH 'orphan'"
            ).fetchall()
        ]
        self.assertEqual(fts_hits, ["leg-orphan#1"])
        self.conn.close()

        # Second --apply is idempotent (0 rows inserted, exit 0)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = backfill.main(["--db", str(self.db_path), "--apply"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("rows inserted into card_nodes: 0", buf.getvalue())
        self.conn = db.connect(self.db_path)

    def test_low_coverage_aborts_without_inserting(self) -> None:
        db.ingest_turns(
            self.conn,
            [
                Message(
                    role="user",
                    speaker="User",
                    text="missing node",
                    timestamp="2026-08-03T12:00:00Z",
                    session_id="s1",
                    seq=1,
                    round=1,
                    label="1",
                    source="claude-code",
                    source_uuid="missing-node-id",
                    message_seq=1,
                    line_no=1,
                )
            ],
        )
        db.insert_card(
            self.conn,
            {
                "card_id": "s1#1",
                "session_id": "s1",
                "turns": [1, 1],
                "headline": "unmapped",
                "share": "x",
                "private": "",
                "room": "den",
                "source": "claude-code",
            },
        )
        self.conn.commit()
        self.conn.close()

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = backfill.main(["--db", str(self.db_path), "--apply"])
        self.assertEqual(rc, 1)
        self.assertIn("LOW COVERAGE", out.getvalue())

        self.conn = db.connect(self.db_path)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM card_nodes").fetchone()[0], 0)

    def test_duplicate_room_native_aborts(self) -> None:
        for src, nid in (("claude-code", "n1"), ("porch", "n2")):
            self.conn.execute(
                """
                INSERT INTO conversation_nodes
                (node_id, source, room, native_node_id, parent_node_id,
                 occurred_at, kind, source_type, role, text, message_json)
                VALUES (?, ?, 'den', 'shared-native', NULL, '2026-08-03T12:00:00Z',
                        'message', 'message', 'user', 'hi', '{}')
                """,
                (nid, src),
            )
        self.conn.commit()
        self.conn.close()

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = backfill.main(["--db", str(self.db_path), "--dry-run"])
        self.assertEqual(rc, 1)
        self.assertIn("duplicate (room, native_node_id): 1", out.getvalue())
        self.conn = db.connect(self.db_path)

    def test_attach_card_nodes_enforces_write_invariant(self) -> None:
        db.ingest_turns(
            self.conn,
            [
                Message(
                    role="user",
                    speaker="User",
                    text="no node",
                    timestamp="2026-08-03T12:00:00Z",
                    session_id="no-node-sess",
                    seq=1,
                    round=1,
                    label="1",
                    source="claude-code",
                    source_uuid="missing-node",
                    message_seq=1,
                    line_no=1,
                )
            ],
        )
        db.insert_card(
            self.conn,
            {
                "card_id": "no-node-sess#1",
                "session_id": "no-node-sess",
                "turns": [1, 1],
                "headline": "orphan",
                "share": "s",
                "private": "",
                "room": "den",
                "source": "claude-code",
            },
        )
        with self.assertRaisesRegex(ValueError, "write-card invariant"):
            db.attach_card_nodes(self.conn, "no-node-sess#1", "no-node-sess", 1, 1)


if __name__ == "__main__":
    unittest.main()
