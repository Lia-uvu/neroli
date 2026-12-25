"""First-card session eligibility, including explicit source-file exemptions."""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import db  # noqa: E402
import pipeline  # noqa: E402
from memory_types import Message  # noqa: E402


class SessionEligibilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.conn = db.connect(self.root / "test.db")
        self.proj_dir = self.root / ".claude" / "projects" / "-tmp-room"
        self.proj_dir.mkdir(parents=True)
        persona = self.root / "den.md"
        persona.write_text("den persona\n", encoding="utf-8")
        self.cfg = config.from_dicts(
            {
                "rooms": [{"name": "den", "persona": str(persona)}],
                "sources": [
                    {"adapter": "porch", "rooms": ["den"], "cards": True},
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(self.proj_dir),
                        "watch": False,
                        "cards": True,
                    },
                ],
            },
            base_dir=self.root,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _ingest(self, session_id: str, rounds: int, source_file: str) -> None:
        ts = datetime.now(timezone.utc).isoformat()
        messages = [
            Message(
                role="user", speaker="user", text=f"round {rnd}", timestamp=ts,
                session_id=session_id, seq=rnd, round=rnd, label=str(rnd),
                source_uuid=f"{session_id}-{rnd}", source_file=source_file,
                message_seq=1, line_no=rnd,
            )
            for rnd in range(1, rounds + 1)
        ]
        db.ingest_turns(self.conn, messages)

    def _ingest_tree_branch(self, session_id: str, source: str, room: str) -> None:
        user_id = f"node:{session_id}"
        asst_id = f"node:{session_id}:a"
        self.conn.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, parent_node_id,
             occurred_at, kind, source_type, role, text, message_json)
            VALUES (?, ?, ?, ?, NULL, '2026-08-03T12:00:00Z',
                    'message', 'message', 'user', 'hi', '{}'),
                   (?, ?, ?, ?, ?, '2026-08-03T12:00:01Z',
                    'message', 'message', 'assistant', 'hello', '{}')
            """,
            (user_id, source, room, user_id, asst_id, source, room, asst_id, user_id),
        )
        self.conn.execute(
            """
            INSERT INTO messages (source_uuid, role, speaker, text, timestamp, source)
            VALUES (?, 'user', 'User', 'hi', '2026-08-03T12:00:00Z', ?),
                   (?, 'assistant', 'Assistant', 'hello', '2026-08-03T12:00:01Z', ?)
            """,
            (user_id, source, asst_id, source),
        )
        self.conn.execute(
            """
            INSERT INTO turns (session_id, source_uuid, round, message_seq, source_file, line_no, is_context)
            VALUES (?, ?, 1, 1, NULL, 1, 0),
                   (?, ?, 1, 2, NULL, 2, 0)
            """,
            (session_id, user_id, session_id, asst_id),
        )
        self.conn.execute(
            """
            INSERT INTO conversation_card_branches
            (session_id, source, room, anchor_node_id)
            VALUES (?, ?, ?, ?)
            """,
            (session_id, source, room, user_id),
        )
        self.conn.commit()

    def test_phone_source_bypasses_first_session_turn_minimum(self) -> None:
        self._ingest("normal-short", 2, str(self.proj_dir / "session.jsonl"))
        self._ingest("normal-long", 3, str(self.proj_dir / "long.jsonl"))
        self._ingest("phone-short", 1, str(self.proj_dir / "phone-20260719-1722-deadbeef.jsonl"))
        settings = {
            "card_gen": {
                "min_first_session_turns": 3,
                "min_first_session_turns_exempt_source_globs": ["*/phone-*.jsonl"],
            }
        }

        with patch.object(pipeline, "load_settings", return_value=settings):
            session_ids = {
                sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=self.cfg)
            }

        self.assertEqual(session_ids, {"normal-long", "phone-short"})

    def test_source_exemption_is_opt_in(self) -> None:
        self._ingest("phone-short", 1, str(self.proj_dir / "phone-20260719-1722-deadbeef.jsonl"))

        with patch.object(
            pipeline,
            "load_settings",
            return_value={"card_gen": {"min_first_session_turns": 3}},
        ):
            session_ids = {
                sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=self.cfg)
            }

        self.assertNotIn("phone-short", session_ids)

    def test_source_policies_apply_distinct_first_card_thresholds(self) -> None:
        self._ingest_tree_branch("porch-short", "porch", "den")
        self._ingest(
            "claude-short", 2,
            "/Users/test/.claude/projects/-tmp-room/session.jsonl",
        )
        settings = {
            "card_gen": {
                "min_first_session_turns": 3,
                "source_policies": {
                    "porch": {"enabled": True, "min_first_session_turns": 1},
                    "claude-code": {"enabled": True, "min_first_session_turns": 3},
                },
            }
        }
        with patch.object(pipeline, "load_settings", return_value=settings):
            selected = {
                sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=self.cfg)
            }
        self.assertIn("porch-short", selected)
        self.assertNotIn("claude-short", selected)

    def test_source_config_min_first_session_turns_overrides_global(self) -> None:
        self._ingest_tree_branch("porch-short", "porch", "den")
        self._ingest("claude-short", 2, str(self.proj_dir / "short.jsonl"))
        cfg = config.from_dicts(
            {
                "rooms": [{"name": "den", "persona": str(self.root / "den.md")}],
                "sources": [
                    {
                        "adapter": "porch",
                        "rooms": ["den"],
                        "cards": True,
                        "min_first_session_turns": 0,
                    },
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(self.proj_dir),
                        "watch": False,
                        "cards": True,
                        "min_first_session_turns": 3,
                    },
                ],
            },
            settings_data={"card_gen": {"min_first_session_turns": 3}},
            base_dir=self.root,
        )
        selected = {sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=cfg)}
        self.assertIn("porch-short", selected)
        self.assertNotIn("claude-short", selected)

    def test_file_source_min_first_session_turns_zero_bypasses_sql_floor(self) -> None:
        self._ingest("claude-one", 1, str(self.proj_dir / "one.jsonl"))
        cfg = config.from_dicts(
            {
                "rooms": [{"name": "den", "persona": str(self.root / "den.md")}],
                "sources": [
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(self.proj_dir),
                        "watch": False,
                        "cards": True,
                        "min_first_session_turns": 0,
                    },
                ],
            },
            settings_data={"card_gen": {"min_first_session_turns": 3}},
            base_dir=self.root,
        )
        selected = {sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=cfg)}
        self.assertEqual(selected, {"claude-one"})

    def test_source_round_gates_are_independent(self) -> None:
        self._ingest_tree_branch("porch-one", "porch", "den")
        self._ingest(
            "claude-four", 4,
            str(self.proj_dir / "session.jsonl"),
        )
        settings = {
            "card_gen": {
                "source_policies": {
                    "porch": {"min_new_turns": 1, "min_interval_minutes": 10},
                    "claude-code": {"min_new_turns": 5, "min_interval_minutes": 60},
                }
            }
        }
        with patch.object(pipeline, "load_settings", return_value=settings):
            self.assertTrue(
                pipeline.check_card_gen_threshold(self.conn, "porch", cfg=self.cfg)[0]
            )
            self.assertFalse(
                pipeline.check_card_gen_threshold(self.conn, "claude-code", cfg=self.cfg)[0]
            )

    def test_phone_journal_is_distinct_from_claude_code_source(self) -> None:
        self._ingest(
            "phone-session", 3,
            "/Users/test/.claude/projects/-tmp-room/phone-20260810-abcd.jsonl",
        )
        self._ingest(
            "claude-session", 3,
            "/Users/test/.claude/projects/-tmp-room/session.jsonl",
        )
        self.assertEqual(db.source_for_session(self.conn, "phone-session", cfg=self.cfg), "phone")
        self.assertEqual(
            db.source_for_session(self.conn, "claude-session", cfg=self.cfg), "claude-code"
        )

    def test_uncovered_rounds_before_last_success_and_idle_tail_flush(self) -> None:
        # Round 1-2 arrive before another session's gen_cards success; round 3-5 arrive after.
        self._ingest("session-b", 2, str(self.proj_dir / "b.jsonl"))
        run_id = db.create_pipeline_run(self.conn, "fake:test", None, [])
        db.record_model_call(
            self.conn, run_id, "gen_cards", "prompt", "1 cards", [],
            session_id="session-a",
        )
        self.conn.execute(
            "UPDATE model_calls SET created_at = '2026-07-01 00:00:00'"
        )
        self.conn.execute(
            "UPDATE turns SET created_at = '2026-07-01 00:00:00' WHERE session_id = 'session-b'"
        )
        self.conn.commit()
        self._ingest("session-b", 5, str(self.proj_dir / "b.jsonl"))
        settings = {
            "card_gen": {
                "min_new_turns": 5,
                "min_interval_minutes": 60,
                "min_first_session_turns": 3,
            }
        }
        with patch.object(pipeline, "load_settings", return_value=settings):
            ok, reason = pipeline.check_card_gen_threshold(self.conn, cfg=self.cfg)
        self.assertTrue(ok, reason)
        self.assertIn("5 new rounds", reason)

        # A 3-round session idle for > 60 minutes flushes even if < min_new_turns (5).
        self.conn.execute("DELETE FROM turns WHERE round > 3")
        self.conn.execute("UPDATE turns SET created_at = '2026-07-01 00:05:00'")
        self.conn.commit()
        with patch.object(pipeline, "load_settings", return_value=settings):
            ok, reason = pipeline.check_card_gen_threshold(self.conn, cfg=self.cfg)
        self.assertTrue(ok, reason)
        self.assertIn("flushed after", reason)

    def test_missing_room_raises_without_default_fallback(self) -> None:
        self._ingest("orphan-session", 3, "/outside/unconfigured/session.jsonl")
        with patch.object(
            pipeline,
            "load_settings",
            return_value={"card_gen": {"min_first_session_turns": 3}},
        ), self.assertRaisesRegex(ValueError, "cannot resolve room"):
            pipeline.sessions_needing_update(self.conn, cfg=self.cfg)

    def test_sessions_needing_update_orders_by_message_timestamp_not_ingest_time(self) -> None:
        # Both legacy JSONL and tree branch sessions should rank newer conversation timestamps first,
        # even when an older conversation was ingested later (newer turns.created_at).
        self._ingest_tree_branch("tree-newer", "porch", "den")
        self._ingest_tree_branch("tree-older", "porch", "den")
        self._ingest("file-newer", 3, str(self.proj_dir / "newer.jsonl"))
        self._ingest("file-older", 3, str(self.proj_dir / "older.jsonl"))

        # Give *-newer earlier created_at (ingested first) and later occurred_at/timestamp.
        self.conn.execute(
            "UPDATE conversation_nodes SET occurred_at = '2026-11-21T20:00:00Z', created_at = '2026-11-22 01:00:00' WHERE node_id LIKE 'node:tree-newer%'"
        )
        self.conn.execute(
            "UPDATE conversation_nodes SET occurred_at = '2026-09-01T10:00:00Z', created_at = '2026-11-22 01:05:00' WHERE node_id LIKE 'node:tree-older%'"
        )
        self.conn.execute(
            "UPDATE messages SET timestamp = '2026-11-21T20:00:00Z' WHERE source_uuid LIKE 'node:tree-newer%' OR source_uuid LIKE 'file-newer-%'"
        )
        self.conn.execute(
            "UPDATE messages SET timestamp = '2026-09-01T10:00:00Z' WHERE source_uuid LIKE 'node:tree-older%' OR source_uuid LIKE 'file-older-%'"
        )
        self.conn.execute(
            "UPDATE turns SET created_at = '2026-11-22 01:00:00' WHERE session_id IN ('tree-newer', 'file-newer')"
        )
        self.conn.execute(
            "UPDATE turns SET created_at = '2026-11-22 01:05:00' WHERE session_id IN ('tree-older', 'file-older')"
        )
        self.conn.commit()

        cfg = config.from_dicts(
            {
                "rooms": [{"name": "den", "persona": str(self.root / "den.md")}],
                "sources": [
                    {"adapter": "porch", "rooms": ["den"], "cards": True, "min_first_session_turns": 0},
                    {
                        "adapter": "claude-code",
                        "room": "den",
                        "path": str(self.proj_dir),
                        "watch": False,
                        "cards": True,
                        "min_first_session_turns": 3,
                    },
                ],
            },
            settings_data={"card_gen": {"min_first_session_turns": 3}},
            base_dir=self.root,
        )
        ordered = [sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=cfg)]
        self.assertEqual(set(ordered), {"tree-newer", "file-newer", "tree-older", "file-older"})
        self.assertLess(ordered.index("tree-newer"), ordered.index("tree-older"))
        self.assertLess(ordered.index("file-newer"), ordered.index("file-older"))
        self.assertEqual(set(ordered[:2]), {"tree-newer", "file-newer"})


if __name__ == "__main__":
    unittest.main()
