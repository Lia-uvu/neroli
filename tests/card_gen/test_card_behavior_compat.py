"""Behavioral compatibility probes shared with the pre-tree Card snapshot."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import db  # noqa: E402
import gen_cards  # noqa: E402
import pipeline  # noqa: E402
from memory_types import Message  # noqa: E402


TIMESTAMP = "2026-08-03T12:00:00Z"


def messages(
    session_id: str,
    rounds: range,
    *,
    shared_prefix: int = 0,
    source_file: str = "",
) -> list[Message]:
    rows = []
    for round_no in rounds:
        source_uuid = (
            f"shared-{round_no}"
            if round_no <= shared_prefix
            else f"{session_id}-{round_no}"
        )
        rows.append(
            Message(
                role="user",
                speaker="user",
                text=f"round {round_no}",
                timestamp=TIMESTAMP,
                session_id=session_id,
                seq=round_no,
                round=round_no,
                label=str(round_no),
                source_uuid=source_uuid,
                source_file=source_file,
                message_seq=1,
                line_no=round_no,
            )
        )
    return rows


class FakeModel:
    name = "fake:compat"

    def __init__(self, outputs: list[str]):
        self.outputs = list(outputs)
        self.prompts: list[str] = []

    def run(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.outputs[len(self.prompts) - 1]


class CardBehaviorCompatibilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "compat.db")
        self.proj_dir = self.root / "proj"
        self.proj_dir.mkdir()
        persona = self.root / "den.md"
        persona.write_text("den persona\n", encoding="utf-8")
        self.cfg = config.from_dicts(
            {
                "rooms": [{"name": "den", "persona": str(persona)}],
                "sources": [
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(self.proj_dir),
                        "watch": False,
                        "cards": True,
                    }
                ],
            },
            base_dir=self.root,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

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

    def test_card_creation_preserves_raw_turns_and_stores_card_layers(self) -> None:
        session_id = "compat00-session"
        self._ingest_with_nodes(messages(session_id, range(1, 4)))
        before = (
            self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            self.conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0],
        )
        raw = (
            "turns:1-3\nheadline:event\nshare:shared fact\n"
            "private:room fact\ntags:alpha/beta"
        )
        model = FakeModel([raw])
        run_id = db.create_pipeline_run(self.conn, model.name, None, [])

        gen_cards.process_session_cards(
            self.conn, run_id, session_id, model, room="den", cfg=self.cfg
        )

        after = (
            self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            self.conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0],
        )
        self.assertEqual(after, before)
        card = self.conn.execute("SELECT * FROM cards").fetchone()
        self.assertEqual(
            (
                card["headline"], card["share"], card["private"],
                card["timestamp"], card["room"], card["model"], card["source"],
            ),
            ("event", "shared fact", "room fact", TIMESTAMP, "den", model.name,
             "legacy"),
        )
        self.assertEqual(
            [row["tag"] for row in self.conn.execute(
                "SELECT tag FROM card_tags ORDER BY tag"
            )],
            ["alpha", "beta"],
        )
        self.assertEqual(
            self.conn.execute("SELECT raw FROM card_raw").fetchone()[0], raw
        )

    def test_global_round_and_attempt_cooldown_gates_stay_separate(self) -> None:
        session_id = "global00-session"
        settings = {"card_gen": {"min_new_turns": 5, "min_interval_minutes": 60}}
        sf = str(self.proj_dir / f"{session_id}.jsonl")
        db.ingest_turns(self.conn, messages(session_id, range(1, 5), source_file=sf))
        with patch.object(pipeline, "load_settings", return_value=settings):
            allowed, reason = pipeline.check_card_gen_threshold(self.conn, cfg=self.cfg)
        self.assertFalse(allowed)
        self.assertIn("only 4 new rounds", reason)

        db.ingest_turns(self.conn, messages(session_id, range(5, 6), source_file=sf))
        with patch.object(pipeline, "load_settings", return_value=settings):
            allowed, reason = pipeline.check_card_gen_threshold(self.conn, cfg=self.cfg)
        self.assertTrue(allowed, reason)

        run_id = db.create_pipeline_run(self.conn, "fake:compat", None, [])
        db.record_model_call(
            self.conn, run_id, "gen_cards_attempt", "prompt", "raw", {},
            session_id=session_id,
        )
        self.conn.commit()
        with patch.object(pipeline, "load_settings", return_value=settings):
            allowed, reason = pipeline.check_card_gen_threshold(self.conn, cfg=self.cfg)
        self.assertFalse(allowed)
        self.assertIn("too soon", reason)

    def test_fork_first_card_eligibility_counts_only_delta_rounds(self) -> None:
        parent = "parent00-session"
        child = "child000-session"
        parent_sf = str(self.proj_dir / f"{parent}.jsonl")
        child_sf = str(self.proj_dir / f"{child}.jsonl")

        def force_fork(child_turns: int) -> None:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO session_forks
                (child_session_id, parent_session_id, fork_round,
                 parent_fork_round, delta_start_round, shared_turns,
                 child_turns, parent_turns, child_shared_ratio)
                VALUES (?, ?, 5, 5, 6, 5, ?, 5, ?)
                """,
                (child, parent, child_turns, 5 / child_turns),
            )
            self.conn.commit()

        db.ingest_turns(self.conn, messages(parent, range(1, 6), shared_prefix=5, source_file=parent_sf))
        db.ingest_turns(self.conn, messages(child, range(1, 7), shared_prefix=5, source_file=child_sf))
        force_fork(6)
        settings = {"card_gen": {"min_first_session_turns": 3}}

        with patch.object(pipeline, "load_settings", return_value=settings):
            selected = {sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=self.cfg)}
        self.assertNotIn(child, selected)

        db.ingest_turns(self.conn, messages(child, range(7, 9), shared_prefix=5, source_file=child_sf))
        force_fork(8)
        with patch.object(pipeline, "load_settings", return_value=settings):
            selected = {sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=self.cfg)}
        self.assertIn(child, selected)

    def test_one_card_bootstrap_keeps_the_complete_opening(self) -> None:
        model = FakeModel([
            "turns:1-2\nheadline:first\nshare:first\nprivate:\ntags:first",
            "turns:1-4\nheadline:whole\nshare:whole\nprivate:\ntags:whole",
        ])
        with patch.object(
            gen_cards,
            "_prompt_template",
            return_value="{existing_summary}\n---\n{conversation}",
        ):
            gen_cards.generate(
                messages("bootstrap-session", range(1, 5)),
                model,
                init_rounds=2,
                grow=2,
                room="den",
                cfg=self.cfg,
            )

        self.assertEqual(len(model.prompts), 2)
        self.assertIn("round 1", model.prompts[1])
        self.assertIn("round 4", model.prompts[1])

    def test_two_cards_freeze_prefix_and_refeed_from_inclusive_boundary(self) -> None:
        model = FakeModel([
            (
                "turns:1-2\nheadline:a\nshare:a\nprivate:\ntags:a\n\n"
                "turns:2-4\nheadline:b\nshare:b\nprivate:\ntags:b"
            ),
            "turns:2-6\nheadline:c\nshare:c\nprivate:\ntags:c",
        ])
        with patch.object(
            gen_cards,
            "_prompt_template",
            return_value="{existing_summary}\n---\n{conversation}",
        ):
            cards = gen_cards.generate(
                messages("freeze00-session", range(1, 7)),
                model,
                init_rounds=4,
                grow=2,
                room="den",
                cfg=self.cfg,
            )

        self.assertEqual(len(model.prompts), 2)
        self.assertNotIn("round 1\n", model.prompts[1])
        self.assertIn("round 2", model.prompts[1])
        self.assertIn("round 6", model.prompts[1])
        self.assertEqual([card["headline"] for card in cards], ["a", "c"])

    def test_single_card_mid_session_keeps_frozen_boundary_instead_of_rewinding(self) -> None:
        model = FakeModel([
            (
                "turns:1-2\nheadline:a\nshare:a\nprivate:\ntags:a\n\n"
                "turns:2-4\nheadline:b\nshare:b\nprivate:\ntags:b"
            ),
            "turns:2-6\nheadline:c\nshare:c\nprivate:\ntags:c",
            "turns:2-8\nheadline:c2\nshare:c2\nprivate:\ntags:c2",
        ])
        with patch.object(
            gen_cards,
            "_prompt_template",
            return_value="{existing_summary}\n---\n{conversation}",
        ):
            cards = gen_cards.generate(
                messages("no-rewind-session", range(1, 9)),
                model,
                init_rounds=4,
                grow=2,
                room="den",
                cfg=self.cfg,
            )

        self.assertEqual(len(model.prompts), 3)
        # Window 3 must resume from the frozen boundary (round 2), NOT rewind to round 1.
        self.assertNotIn("round 1\n", model.prompts[2])
        self.assertIn("round 2", model.prompts[2])
        self.assertIn("round 8", model.prompts[2])
        self.assertEqual([card["headline"] for card in cards], ["a", "c2"])

    def test_phone_card_attaches_claude_code_tree_nodes(self) -> None:
        session_id = "phone000-session"
        phone_file = str(self.proj_dir / "phone-20260816-0435-abcd1234.jsonl")
        self._ingest_with_nodes(messages(session_id, range(1, 3), source_file=phone_file))
        raw = "turns:1-2\nheadline:phone call\nshare:phone share\nprivate:phone priv\ntags:phone"
        model = FakeModel([raw])
        run_id = db.create_pipeline_run(self.conn, model.name, None, [])

        gen_cards.process_session_cards(
            self.conn, run_id, session_id, model, room="den", cfg=self.cfg
        )

        card = self.conn.execute("SELECT card_id, source FROM cards WHERE session_id = ?", (session_id,)).fetchone()
        self.assertIsNotNone(card)
        self.assertEqual(card["source"], "phone")
        attached = self.conn.execute(
            "SELECT node_id FROM card_nodes WHERE card_id = ? ORDER BY position",
            (card["card_id"],),
        ).fetchall()
        self.assertEqual([r["node_id"] for r in attached], [f"{session_id}-1", f"{session_id}-2"])


if __name__ == "__main__":
    unittest.main()
