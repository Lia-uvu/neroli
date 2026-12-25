"""Card generation failure safety: preserve old cards and durably audit paid windows."""
from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import argparse  # noqa: E402
import json  # noqa: E402
from unittest import mock  # noqa: E402

import cli  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
from gen_cards import process_session_cards, update_session_cards  # noqa: E402
from memory_types import Message  # noqa: E402
from pipeline import (  # noqa: E402
    AutoCardsPartialError,
    auto_generate_cards,
    check_card_gen_threshold,
    finalize_card_updates,
)


def _messages(session_id: str, lo: int, hi: int, source_file: str = "") -> list[Message]:
    ts = datetime.now(timezone.utc).isoformat()
    return [
        Message(
            role="user", speaker="user", text=f"round {i}", timestamp=ts,
            session_id=session_id, seq=i, round=i, label=str(i),
            source_uuid=f"{session_id}-{i}", source_file=source_file,
            message_seq=1, line_no=i,
        )
        for i in range(lo, hi + 1)
    ]


class FakeModel:
    name = "fake:test"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0

    def run(self, _prompt):
        item = self.outputs[self.calls]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        return item


class CardGenFailureSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.conn = db.connect(root / "test.db")
        self.sid = "abcdefgh-session"
        persona = root / "den.md"
        persona.write_text("den persona\n", encoding="utf-8")
        self.cfg = config.from_dicts(
            {"rooms": [{"name": "den", "persona": str(persona)}]},
            base_dir=root,
        )

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _run_id(self, model):
        return db.create_pipeline_run(self.conn, model.name, None, [])

    def _ingest_with_nodes(self, msgs: list[Message], *, room: str = "den") -> None:
        db.ingest_turns(self.conn, msgs)
        for msg in msgs:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO conversation_nodes
                (node_id, source, room, native_node_id, parent_node_id,
                 occurred_at, kind, source_type, role, text, message_json)
                VALUES (?, 'claude-code', ?, ?, ?, ?, 'message', 'message', ?, ?, '{}')
                """,
                (
                    msg.source_uuid,
                    room,
                    msg.source_uuid,
                    msg.parent_uuid or None,
                    msg.timestamp,
                    msg.role,
                    msg.text,
                ),
            )
        self.conn.commit()

    def test_unparseable_update_preserves_old_tail_and_audits_raw(self):
        self._ingest_with_nodes(_messages(self.sid, 1, 3))
        good = FakeModel([
            "turns:1-3\nheadline:old tail\nshare:kept fact\nprivate:\ntags:test"
        ])
        process_session_cards(
            self.conn, self._run_id(good), self.sid, good, room="den", cfg=self.cfg
        )
        before = [tuple(r) for r in self.conn.execute(
            "SELECT card_id, headline FROM cards ORDER BY card_id"
        )]

        self._ingest_with_nodes(_messages(self.sid, 4, 4))
        bad_raw = "completed, but not in the required card format"
        bad = FakeModel([bad_raw])
        with self.assertRaisesRegex(RuntimeError, "no parseable cards"):
            update_session_cards(
                self.conn, self._run_id(bad), self.sid, bad, room="den", cfg=self.cfg
            )
        self.conn.rollback()

        after = [tuple(r) for r in self.conn.execute(
            "SELECT card_id, headline FROM cards ORDER BY card_id"
        )]
        self.assertEqual(after, before)
        audit = self.conn.execute(
            "SELECT step, raw_output FROM model_calls ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(audit["step"], "gen_cards_attempt_error")
        self.assertEqual(audit["raw_output"], bad_raw)
        ok, reason = check_card_gen_threshold(self.conn, cfg=self.cfg)
        self.assertFalse(ok)
        self.assertIn("too soon", reason)

    def test_late_window_failure_keeps_earlier_window_audit(self):
        db.ingest_turns(self.conn, _messages(self.sid, 1, 30))
        first = (
            "turns:1-7\nheadline:a\nshare:a\nprivate:\ntags:a\n\n"
            "turns:7-14\nheadline:b\nshare:b\nprivate:\ntags:b"
        )
        second = (
            "turns:7-20\nheadline:c\nshare:c\nprivate:\ntags:c\n\n"
            "turns:20-28\nheadline:d\nshare:d\nprivate:\ntags:d"
        )
        model = FakeModel([first, second, RuntimeError("third window failed")])
        with self.assertRaisesRegex(RuntimeError, "third window failed"):
            process_session_cards(
                self.conn, self._run_id(model), self.sid, model, room="den", cfg=self.cfg
            )
        self.conn.rollback()

        self.assertEqual(model.calls, 3)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 0)
        rows = self.conn.execute(
            "SELECT step, raw_output FROM model_calls ORDER BY id"
        ).fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["step"] for r in rows], [
            "gen_cards_attempt", "gen_cards_attempt", "gen_cards_attempt_error"
        ])
        self.assertIn("turns:1-7", rows[0]["raw_output"])
        self.assertIn("third window failed", rows[2]["raw_output"])

    def test_auto_cards_propagates_session_failures(self):
        root = Path(self.tmp.name)
        proj = root / ".claude" / "projects" / "den"
        proj.mkdir(parents=True)
        persona = root / "den.md"
        persona.write_text("den persona\n", encoding="utf-8")
        cfg = config.from_dicts(
            {
                "rooms": [{"name": "den", "persona": str(persona)}],
                "sources": [
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(proj),
                        "watch": False,
                        "cards": True,
                    }
                ],
            },
            settings_data={
                "card_gen": {
                    "min_new_turns": 3,
                    "min_interval_minutes": 60,
                    "min_first_session_turns": 3,
                }
            },
            base_dir=root,
        )
        self._ingest_with_nodes(
            _messages(self.sid, 1, 5, source_file=str(proj / "session.jsonl")),
        )
        model = FakeModel([RuntimeError("provider failed after accepting request")])

        with redirect_stdout(StringIO()), \
                self.assertRaisesRegex(RuntimeError, "failed for 1/1 sessions"):
            auto_generate_cards(self.conn, self._run_id(model), model, cfg=cfg)

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM model_calls WHERE step='gen_cards_attempt_error'"
            ).fetchone()[0],
            1,
        )

    def test_partial_auto_cards_updates_cards_last24_and_runs_last24_summary(self):
        root = Path(self.tmp.name)
        dir_a = root / "room_a"
        dir_b = root / "room_b"
        proj_a = root / ".claude" / "projects" / "room_a"
        proj_b = root / ".claude" / "projects" / "room_b"
        for d in (dir_a, dir_b, proj_a, proj_b):
            d.mkdir(parents=True)
        persona_a = root / "room_a.md"
        persona_b = root / "room_b.md"
        persona_a.write_text("room_a persona\n", encoding="utf-8")
        persona_b.write_text("room_b persona\n", encoding="utf-8")
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room_a",
                        "dir": str(dir_a),
                        "persona": str(persona_a),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                    {
                        "name": "room_b",
                        "dir": str(dir_b),
                        "persona": str(persona_b),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                ],
                "sources": [
                    {
                        "adapter": "claude-code",
                        "room": "room_a",
                        "path": str(proj_a),
                        "watch": False,
                        "cards": True,
                    },
                    {
                        "adapter": "claude-code",
                        "room": "room_b",
                        "path": str(proj_b),
                        "watch": False,
                        "cards": True,
                    },
                ],
            },
            settings_data={
                "timezone": "Asia/Shanghai",
                "model_profiles": {
                    "cli-default": {"provider": "cli", "model": "example-cli-model"}
                },
                "card_gen": {
                    "min_new_turns": 3,
                    "min_interval_minutes": 60,
                    "min_first_session_turns": 3,
                    "model_profile": "cli-default",
                },
                "index": {"rebuild_after_cards": False},
                "last24_summary": {
                    "enabled": True,
                    "agent_name": "Summarizer",
                    "model_profile": "cli-default",
                    "max_chars": 300,
                },
            },
            base_dir=root,
        )
        msgs_a = _messages("aaaaaaaa-sess", 1, 3, source_file=str(proj_a / "a.jsonl"))
        msgs_b = _messages("bbbbbbbb-sess", 1, 3, source_file=str(proj_b / "b.jsonl"))
        self._ingest_with_nodes(msgs_a, room="room_a")
        self._ingest_with_nodes(msgs_b, room="room_b")

        class _RoomCardModel:
            name = "fake:card"

            def __init__(self, room: str) -> None:
                self.room = room

            def run(self, _prompt: str) -> str:
                if self.room == "room_b":
                    raise RuntimeError("room_b card model down")
                return "turns:1-3\nheadline:room_a card created\nshare:\nprivate:secret\ntags:test"

        with redirect_stdout(StringIO()), self.assertRaises(AutoCardsPartialError) as ctx:
            auto_generate_cards(
                self.conn,
                self._run_id(_RoomCardModel("room_a")),
                lambda _src, room: _RoomCardModel(room),
                cfg=cfg,
            )
        self.assertEqual(ctx.exception.updated_count, 1)
        self.assertEqual(ctx.exception.updated_rooms, ("room_a",))
        cards_a = (dir_a / "cards-last-24.md").read_text(encoding="utf-8")
        self.assertIn("room_a card created", cards_a)

        # Now test cli._run_auto_cards end-to-end with another session in room_a + failing room_b
        self._ingest_with_nodes(
            _messages("aaaaaaaa-sess-2", 1, 3, source_file=str(proj_a / "a2.jsonl")),
            room="room_a",
        )
        self.conn.execute("DELETE FROM model_calls")
        self.conn.commit()

        class _SummaryRunner:
            name = "fake:summary"

            def __init__(self, cwd: str) -> None:
                self.cwd = Path(cwd)

            def run(self, _prompt: str) -> str:
                (self.cwd / "submission.json").write_text(
                    json.dumps({"summary": "room_a summary updated cleanly."}, ensure_ascii=False),
                    encoding="utf-8",
                )
                return "(ok)"

        args = argparse.Namespace(
            db=Path(self.tmp.name) / "test.db",
            context_room=None,
            profile=None,
            compare_turns=False,
        )
        with redirect_stdout(StringIO()), \
             mock.patch("last24.WORKBENCH_DIR", root / "workbenches"), \
             mock.patch.object(cli, "_card_model_resolver", return_value=lambda _s, r: _RoomCardModel(r)), \
             mock.patch.object(cli, "_build_runner_for_profile", side_effect=lambda *_a, **kw: _SummaryRunner(kw["cwd"])):
            rc = cli._run_auto_cards(self.conn, args, cfg, dry_run=False)

        self.assertEqual(rc, 1)
        self.assertIn("room_a summary updated cleanly.", (dir_a / "summary-last-24.md").read_text(encoding="utf-8"))
        self.assertIn("最近24小时没有可见的新事件卡。", (dir_b / "summary-last-24.md").read_text(encoding="utf-8"))

    def test_finalize_card_updates_writes_cards_last24_even_if_index_fails(self):
        root = Path(self.tmp.name)
        dir_a = root / "room_a"
        dir_a.mkdir()
        persona = root / "room_a.md"
        persona.write_text("persona\n", encoding="utf-8")
        cfg = config.from_dicts(
            {"rooms": [{"name": "room_a", "dir": str(dir_a), "persona": str(persona), "outputs": {"cards_last24": True}}]},
            settings_data={"index": {"rebuild_after_cards": True}},
            base_dir=root,
        )
        self.conn.execute(
            "INSERT INTO cards (card_id, session_id, headline, share, private, timestamp, room) "
            "VALUES ('c#1', 's1', 'card visible before index', 'share', '', datetime('now'), 'room_a')"
        )
        self.conn.commit()
        with mock.patch("pipeline.rebuild_index", side_effect=RuntimeError("index boom")), \
             self.assertRaisesRegex(RuntimeError, "index boom"):
            finalize_card_updates(self.conn, cfg=cfg)
        self.assertIn("card visible before index", (dir_a / "cards-last-24.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
