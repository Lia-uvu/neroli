"""Last-24 cards rename and verified summary workbench."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import context  # noqa: E402
import db  # noqa: E402
import last24  # noqa: E402
import summarycheck  # noqa: E402


class SummaryCheckTest(unittest.TestCase):
    def test_enforces_exact_character_limit(self):
        self.assertEqual(summarycheck.check({"summary": "这" * 700}), [])
        errors = summarycheck.check({"summary": "这" * 701})
        self.assertEqual(len(errors), 1)
        self.assertIn("超出 1 字", errors[0])

    def test_only_accepts_nonempty_summary(self):
        self.assertTrue(summarycheck.check({"summary": ""}))
        self.assertTrue(summarycheck.check({"summary": "ok", "extra": 1}))


class Last24RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "test.db"
        self.conn = db.connect(self.db_path)
        self.room_dir = self.root / "room"
        self.room_dir.mkdir()
        self.persona = self.root / "room.md"
        self.persona.write_text("room persona\n", encoding="utf-8")
        self.workbenches = self.root / "workbenches"
        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(self.room_dir),
                        "persona": str(self.persona),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    }
                ]
            },
            settings_data={
                "timezone": "Asia/Shanghai",
                "last24_summary": {
                    "enabled": True,
                    "agent_name": "Summarizer",
                    "max_chars": 700,
                },
            },
            base_dir=self.root,
        )
        self.conn.execute(
            "INSERT INTO cards "
            "(card_id, session_id, headline, share, private, timestamp, room) "
            "VALUES ('a#1', 's1', 'Amy finished the migration', 'migration done', '', "
            "datetime('now'), 'room')"
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_export_has_cards_recall_and_submit(self):
        from unittest import mock

        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            context.rebuild_context(self.conn, cfg=self.cfg)
            dest = last24.export_workbench(self.conn, "room", self.db_path, cfg=self.cfg)
        self.assertTrue((self.room_dir / "cards-last-24.md").exists())
        self.assertIn("Amy finished", (dest / "cards-last-24.md").read_text())
        self.assertTrue((dest / "recall").stat().st_mode & 0o100)
        self.assertTrue((dest / "submit").stat().st_mode & 0o100)
        self.assertFalse((dest / "view.db").exists())

    def test_prompt_injects_agent_timezone_and_character_budget(self):
        from unittest import mock

        structure_file = self.root / "structure.md"
        structure_file.write_text("room/ — sample room\n", encoding="utf-8")
        with mock.patch.object(last24, "STRUCTURE_FILE", structure_file):
            prompt = last24.fill_prompt("room", cards_text="- 12:00 test card", cfg=self.cfg)
        self.assertIn("room persona", prompt)
        self.assertIn("你住在room", prompt)
        self.assertIn("room/ — sample room", prompt)
        self.assertIn("- 12:00 test card", prompt)
        self.assertIn("700 字", prompt)
        self.assertNotIn("唯一 prompt 源", prompt)
        self.assertNotIn("{agent-persona}", prompt)
        self.assertNotIn("{room}", prompt)
        self.assertNotIn("{structure}", prompt)
        self.assertNotIn("{time}", prompt)
        self.assertNotIn("{cards-last-24}", prompt)

    def test_valid_submission_is_rechecked_and_written(self):
        from unittest import mock

        class FakeModel:
            name = "fake"

            def __init__(self, cwd):
                self.cwd = Path(cwd)

            def run(self, prompt):
                self.assert_prompt = prompt
                (self.cwd / "submission.json").write_text(
                    json.dumps({"summary": "Amy 已完成迁移，当前没有遗留步骤。"},
                               ensure_ascii=False),
                    encoding="utf-8",
                )
                return "(success artifact)"

        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            context.rebuild_context(self.conn, cfg=self.cfg)
            results = last24.run_summaries(
                self.conn, lambda cwd: FakeModel(cwd), db_path=self.db_path, cfg=self.cfg
            )
        self.assertEqual(results[0]["summary_chars"], 19)
        body = (self.room_dir / "summary-last-24.md").read_text(encoding="utf-8")
        self.assertIn("Summarizer 根据事件卡整理", body)
        self.assertNotIn("结果通过提交门复验", body)
        self.assertIn("当前没有遗留步骤", body)

    def test_invalid_artifact_and_stdout_are_hard_failure(self):
        from unittest import mock

        class FakeModel:
            name = "fake"

            def __init__(self, cwd):
                self.cwd = Path(cwd)

            def run(self, _prompt):
                (self.cwd / "submission.json").write_text(
                    json.dumps({"summary": "太" * 701}), encoding="utf-8")
                return "done"

        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            context.rebuild_context(self.conn, cfg=self.cfg)
            with self.assertRaisesRegex(RuntimeError, "no valid submission"):
                last24.run_summaries(
                    self.conn, lambda cwd: FakeModel(cwd), db_path=self.db_path, cfg=self.cfg
                )

    def test_per_room_last24_max_chars_override(self):
        studio_dir = Path(self.tmp.name) / "studio"
        studio_dir.mkdir(parents=True)
        personas = Path(self.tmp.name) / "prompts" / "personas"
        personas.mkdir(parents=True, exist_ok=True)
        (personas / "den.md").write_text("den persona", encoding="utf-8")
        (personas / "studio.md").write_text("studio persona", encoding="utf-8")
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "den",
                        "dir": str(self.room_dir),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                    {
                        "name": "studio",
                        "dir": str(studio_dir),
                        "last24_max_chars": 600,
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                ]
            },
            {
                "timezone": "Asia/Shanghai",
                "last24_summary": {
                    "enabled": True,
                    "agent_name": "Summarizer",
                    "max_chars": 300,
                },
            },
            base_dir=Path(self.tmp.name),
        )
        self.assertEqual(last24.max_chars("den", cfg=cfg), 300)
        self.assertEqual(last24.max_chars("studio", cfg=cfg), 600)
        self.assertIn("600", last24.fill_prompt("studio", cfg=cfg))
        self.assertIn("300", last24.fill_prompt("den", cfg=cfg))
        self.assertIn("studio persona", last24.fill_prompt("studio", cfg=cfg))
        self.assertIn("den persona", last24.fill_prompt("den", cfg=cfg))

    def test_per_room_last24_model_override_and_validation(self):
        studio_dir = Path(self.tmp.name) / "studio2"
        studio_dir.mkdir(parents=True)
        personas = Path(self.tmp.name) / "prompts" / "personas"
        personas.mkdir(parents=True, exist_ok=True)
        (personas / "den.md").write_text("den persona", encoding="utf-8")
        (personas / "studio.md").write_text("studio persona", encoding="utf-8")
        settings = {
            "timezone": "Asia/Shanghai",
            "model_profiles": {
                "cli-default": {"provider": "cli", "model": "example-cli-model"},
                "cli-fast": {"provider": "cli", "model": "example-fast-model"},
            },
            "last24_summary": {
                "enabled": True,
                "agent_name": "Summarizer",
                "model_profile": "cli-default",
                "max_chars": 300,
            },
        }
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "den",
                        "dir": str(self.room_dir),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                    {
                        "name": "studio",
                        "dir": str(studio_dir),
                        "last24_model": "cli-fast",
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                ]
            },
            settings,
            base_dir=Path(self.tmp.name),
        )
        self.assertIsNone(cfg.room("den").last24_model)
        self.assertEqual(cfg.room("studio").last24_model, "cli-fast")

        with self.assertRaises(ValueError):
            config.from_dicts(
                {
                    "rooms": [
                        {
                            "name": "studio",
                            "dir": str(studio_dir),
                            "last24_model": "nonexistent-profile",
                            "outputs": {"cards_last24": True, "last24_summary": True},
                        }
                    ]
                },
                settings,
                base_dir=Path(self.tmp.name),
            )

        seen_rooms: list[str | None] = []

        class _FakeRunner:
            def run(self, _prompt: str) -> str:
                return '```json\n{"summary": "ok"}\n```'

        def _factory(cwd: str, *, room: str | None = None):
            seen_rooms.append(room)
            return _FakeRunner()

        last24.run_summaries(self.conn, _factory, viewer="studio", db_path=self.db_path, cfg=cfg)
        self.assertEqual(seen_rooms, ["studio"])


if __name__ == "__main__":
    unittest.main()
