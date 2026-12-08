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
    def test_enforces_character_limit_with_10pct_slack(self):
        self.assertEqual(summarycheck.check({"summary": "这" * 700}), [])
        self.assertEqual(summarycheck.check({"summary": "这" * 770}), [])
        errors = summarycheck.check({"summary": "这" * 771})
        self.assertEqual(len(errors), 1)
        self.assertIn("超出 1 字", errors[0])

        self.assertEqual(summarycheck.check({"summary": "这" * 603}, max_chars=600), [])
        self.assertEqual(summarycheck.check({"summary": "这" * 660}, max_chars=600), [])
        errors_600 = summarycheck.check({"summary": "这" * 661}, max_chars=600)
        self.assertEqual(len(errors_600), 1)
        self.assertIn("超出 1 字", errors_600[0])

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
            queue_prompt = last24.fill_prompt(
                "room", cards_text="- 12:00 test card", cfg=self.cfg, mode="queue"
            )
        self.assertIn("room persona", prompt)
        self.assertIn("你住在room", prompt)
        self.assertIn("room/ — sample room", prompt)
        self.assertIn("- 12:00 test card", prompt)
        self.assertIn("700 字", prompt)
        self.assertIn("./recall", prompt)
        self.assertIn("./submit", prompt)
        self.assertNotIn("唯一 prompt 源", prompt)
        self.assertNotIn("{agent-persona}", prompt)
        self.assertNotIn("{room}", prompt)
        self.assertNotIn("{structure}", prompt)
        self.assertNotIn("{time}", prompt)
        self.assertNotIn("{cards-last-24}", prompt)
        self.assertNotIn("{username}", prompt)
        self.assertNotIn("{execution-instructions}", prompt)

        self.assertIn("700 字", queue_prompt)
        self.assertIn("无需调用本地工具", queue_prompt)
        self.assertIn('{"summary":', queue_prompt)
        self.assertNotIn("./recall", queue_prompt)
        self.assertNotIn("./submit", queue_prompt)
        self.assertNotIn("{username}", queue_prompt)
        self.assertNotIn("{execution-instructions}", queue_prompt)

    def test_structure_file_setting_overrides_default(self):
        custom = self.root / "YARDS.md"
        custom.write_text("custom yard overview\n", encoding="utf-8")
        persona = self.root / "persona.md"
        persona.write_text("room persona\n", encoding="utf-8")
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(self.room_dir),
                        "persona": str(persona),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    }
                ]
            },
            settings_data={
                "timezone": "Asia/Shanghai",
                "last24_summary": {
                    "enabled": True,
                    "max_chars": 700,
                    "structure_file": str(custom),
                },
            },
            base_dir=self.root,
        )
        prompt = last24.fill_prompt("room", cards_text="- 12:00 test", cfg=cfg)
        self.assertIn("custom yard overview", prompt)

    def test_prompt_replaces_template_username_only(self):
        persona = self.root / "persona_u.md"
        persona.write_text("persona literal {username}\n", encoding="utf-8")
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(self.room_dir),
                        "persona": str(persona),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    }
                ]
            },
            settings_data={
                "timezone": "Asia/Shanghai",
                "user": {"name": "Alice"},
                "last24_summary": {"enabled": True, "max_chars": 700},
            },
            base_dir=self.root,
        )
        prompt = last24.fill_prompt(
            "room",
            cards_text="- 12:00 card literal {username}",
            cfg=cfg,
        )
        self.assertIn("用第三人称指代Alice。", prompt)
        self.assertIn("persona literal {username}", prompt)
        self.assertIn("card literal {username}", prompt)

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
                    json.dumps({"summary": "太" * 771}), encoding="utf-8")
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

    def test_room_failure_does_not_block_other_rooms(self):
        from unittest import mock

        import cli
        import argparse

        other_dir = self.root / "other"
        other_dir.mkdir()
        other_persona = self.root / "other.md"
        other_persona.write_text("other persona\n", encoding="utf-8")
        settings = {
            "timezone": "Asia/Shanghai",
            "model_profiles": {
                "cli-default": {"provider": "cli", "model": "example-cli-model"},
                "api-bad": {"provider": "api", "model": "example-api-model", "api_key_env": "DUMMY"},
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
                        "name": "room",
                        "dir": str(self.room_dir),
                        "persona": str(self.persona),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                    {
                        "name": "other",
                        "dir": str(other_dir),
                        "persona": str(other_persona),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                ]
            },
            settings,
            base_dir=self.root,
        )
        self.conn.execute(
            "INSERT INTO cards (card_id, session_id, headline, share, private, timestamp, room) "
            "VALUES ('b#1', 's2', 'Other room event', 'other share', '', datetime('now'), 'other')"
        )
        self.conn.commit()
        (self.room_dir / "summary-last-24.md").write_text("previous room summary\n", encoding="utf-8")

        class _PartialModel:
            name = "fake"

            def __init__(self, cwd: str, room: str) -> None:
                self.cwd = Path(cwd)
                self.room = room

            def run(self, _prompt: str) -> str:
                if self.room == "room":
                    raise RuntimeError("room model crashed")
                (self.cwd / "submission.json").write_text(
                    json.dumps({"summary": "Other room summary succeeded."}, ensure_ascii=False),
                    encoding="utf-8",
                )
                return "(ok)"

        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches), \
             self.assertRaises(last24.Last24SummaryError) as ctx:
            last24.run_summaries(
                self.conn,
                lambda cwd, *, room=None: _PartialModel(cwd, room or ""),
                db_path=self.db_path,
                cfg=cfg,
            )
        self.assertEqual(len(ctx.exception.results), 1)
        self.assertEqual(ctx.exception.results[0]["room"], "other")
        self.assertEqual(len(ctx.exception.failures), 1)
        self.assertEqual(ctx.exception.failures[0][0], "room")
        self.assertEqual((self.room_dir / "summary-last-24.md").read_text(encoding="utf-8"), "previous room summary\n")
        self.assertIn("Other room summary succeeded.", (other_dir / "summary-last-24.md").read_text(encoding="utf-8"))
        err_row = self.conn.execute(
            "SELECT step FROM model_calls WHERE session_id='room' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(err_row["step"], "last24:room:error")

        # Also check cli.run_last24_summary when room 1 has non-cli last24_model and room 2 is valid cli
        cfg_bad_prof = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(self.room_dir),
                        "persona": str(self.persona),
                        "last24_model": "api-bad",
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                    {
                        "name": "other",
                        "dir": str(other_dir),
                        "persona": str(other_persona),
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                ]
            },
            settings,
            base_dir=self.root,
        )
        (other_dir / "summary-last-24.md").unlink()
        args = argparse.Namespace(db=self.db_path, profile=None, summarize_last24=False, summarize=False)
        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches), \
             mock.patch.object(cli, "_build_runner_for_profile", side_effect=lambda *_a, **kw: _PartialModel(kw["cwd"], "other")), \
             self.assertRaises(last24.Last24SummaryError):
            cli.run_last24_summary(self.conn, args, cfg=cfg_bad_prof)
        self.assertIn("Other room summary succeeded.", (other_dir / "summary-last-24.md").read_text(encoding="utf-8"))

    def test_rebuild_context_returns_only_changed_rooms(self):
        changed_first = context.rebuild_context(self.conn, cfg=self.cfg)
        self.assertEqual(changed_first, ["room"])
        changed_second = context.rebuild_context(self.conn, cfg=self.cfg)
        self.assertEqual(changed_second, [])

        self.conn.execute(
            "INSERT INTO cards "
            "(card_id, session_id, headline, share, private, timestamp, room) "
            "VALUES ('a#2', 's2', 'New card appeared', 'new event', '', "
            "datetime('now', '+1 second'), 'room')"
        )
        self.conn.commit()
        changed_third = context.rebuild_context(self.conn, cfg=self.cfg)
        self.assertEqual(changed_third, ["room"])

    def test_queue_export_import_and_isolation(self):
        import argparse
        import io
        from contextlib import redirect_stdout
        from unittest import mock

        import card_queue
        import cli
        import curator

        qdir = self.root / "last24-queue" / "room"
        other_dir = self.root / "other"
        other_dir.mkdir()
        other_persona = self.root / "other.md"
        other_persona.write_text("other persona\n", encoding="utf-8")

        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(self.room_dir),
                        "persona": str(self.persona),
                        "last24_model": "gemini-last24",
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                    {
                        "name": "other",
                        "dir": str(other_dir),
                        "persona": str(other_persona),
                        "last24_model": "cli-sync",
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                ]
            },
            settings_data={
                "timezone": "Asia/Shanghai",
                "model_profiles": {
                    "gemini-last24": {
                        "provider": "queue",
                        "model": "gemini-app",
                        "queue_dir": str(qdir),
                    },
                    "cli-sync": {
                        "provider": "cli",
                        "model": "gpt-5.6-sol",
                    },
                },
                "last24_summary": {
                    "enabled": True,
                    "agent_name": "Summarizer",
                    "model_profile": "cli-sync",
                    "max_chars": 700,
                },
            },
            base_dir=self.root,
        )
        self.conn.execute(
            "INSERT INTO cards "
            "(card_id, session_id, headline, share, private, timestamp, room) "
            "VALUES ('b#1', 's2', 'Other room event', 'other share', '', "
            "datetime('now'), 'other')"
        )
        self.conn.commit()

        class _FakeSyncRunner:
            name = "fake-sync"

            def __init__(self, cwd: str) -> None:
                self.cwd = Path(cwd)

            def run(self, _prompt: str) -> str:
                (self.cwd / "submission.json").write_text(
                    json.dumps({"summary": "CLI sync summary for other."}, ensure_ascii=False),
                    encoding="utf-8",
                )
                return "(ok)"

        seen_profiles: list[str] = []

        def _fake_build(profile, *_args, **kwargs):
            seen_profiles.append(profile.name)
            return _FakeSyncRunner(kwargs["cwd"])

        args = argparse.Namespace(
            db=self.db_path,
            profile=None,
            provider=None,
            queue_dir=None,
            summarize_last24=True,
            summarize=True,
        )
        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches), \
             mock.patch.object(cli, "_build_runner_for_profile", side_effect=_fake_build):
            results = cli.run_last24_summary(self.conn, args, cfg=cfg)

        self.assertEqual(seen_profiles, ["cli-sync"])
        self.assertIn("CLI sync summary for other.", (other_dir / "summary-last-24.md").read_text(encoding="utf-8"))
        queued = [r for r in results if r.get("queued")]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["job_id"], "last24-room")

        meta_path = qdir / "last24-room.meta.json"
        prompt_path = qdir / "last24-room.prompt.md"
        result_path = qdir / "last24-room.json"
        self.assertTrue(meta_path.is_file())
        self.assertTrue(prompt_path.is_file())
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["kind"], "last24")
        self.assertEqual(meta["room"], "room")
        self.assertEqual(meta["workbench_dir"], str(self.workbenches / "room"))
        prompt_text = prompt_path.read_text(encoding="utf-8")
        self.assertIn("migration done", prompt_text)
        self.assertIn("other share", prompt_text)
        self.assertNotIn(str(self.workbenches / "room"), prompt_text)
        self.assertNotIn(str(result_path), prompt_text)
        self.assertNotIn("./recall", prompt_text)
        self.assertNotIn("./submit", prompt_text)

        # Repeated export overwrites the same fixed job_id rather than piling up jobs
        prof = cfg.model_profile("gemini-last24")
        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            second_export = last24.export_last24_job(self.conn, "room", prof, db_path=self.db_path, cfg=cfg)
        self.assertEqual(second_export["job_id"], "last24-room")
        self.assertEqual(len(list(qdir.glob("*.meta.json"))), 1)

        # enqueue_changed_rooms only enqueues queue-backed enabled rooms
        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            enqueued = last24.enqueue_changed_rooms(
                self.conn, ["other", "room", "missing"], db_path=self.db_path, cfg=cfg
            )
        self.assertEqual([item["room"] for item in enqueued], ["room"])

        # Invalid result: first two attempts bounce back for retry; third exhausts retries and fails
        self.assertFalse(card_queue.has_completed_jobs(cfg=cfg))
        self.assertEqual(
            card_queue.import_card_jobs(conn=self.conn, cfg=cfg, no_index=True),
            {"imported": [], "stale": [], "failed": []},
        )
        self.assertEqual(curator.import_curate_jobs(self.conn, cfg=cfg), {"imported": [], "failed": []})

        result_path.write_text('{"summary": ""}', encoding="utf-8")
        retry1 = last24.import_last24_jobs(self.conn, cfg=cfg)
        self.assertEqual(retry1["imported"], [])
        self.assertEqual(retry1["failed"], [])
        self.assertEqual(len(retry1["retried"]), 1)
        self.assertEqual(retry1["retried"][0]["attempt"], 1)
        self.assertFalse(result_path.exists())
        self.assertTrue(meta_path.is_file())
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["retry_count"], 1)
        prompt_after_1 = prompt_path.read_text(encoding="utf-8")
        self.assertEqual(prompt_after_1.count(last24._RETRY_MARKER), 1)
        self.assertIn("第 1/2 次自动重试", prompt_after_1)
        self.assertFalse((self.room_dir / "summary-last-24.md").exists())

        result_path.write_text(json.dumps({"summary": "超" * 771}, ensure_ascii=False), encoding="utf-8")
        retry2 = last24.import_last24_jobs(self.conn, cfg=cfg)
        self.assertEqual(retry2["imported"], [])
        self.assertEqual(retry2["failed"], [])
        self.assertEqual(len(retry2["retried"]), 1)
        self.assertEqual(retry2["retried"][0]["attempt"], 2)
        self.assertFalse(result_path.exists())
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["retry_count"], 2)
        prompt_after_2 = prompt_path.read_text(encoding="utf-8")
        self.assertEqual(prompt_after_2.count(last24._RETRY_MARKER), 1)
        self.assertIn("第 2/2 次自动重试", prompt_after_2)

        result_path.write_text('{"summary": ""}', encoding="utf-8")
        bad_res = last24.import_last24_jobs(self.conn, cfg=cfg)
        self.assertEqual(bad_res["imported"], [])
        self.assertEqual(bad_res["retried"], [])
        self.assertEqual(len(bad_res["failed"]), 1)
        self.assertTrue(meta_path.is_file())
        self.assertTrue(result_path.is_file())
        self.assertFalse((self.room_dir / "summary-last-24.md").exists())
        err_row = self.conn.execute(
            "SELECT step FROM model_calls WHERE session_id='room' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(err_row["step"], "last24:room:error")

        # Valid result via CLI `last24 --import-jobs`
        result_path.write_text(
            '```json\n{"summary": "队列生成的最近24小时小结。"}\n```',
            encoding="utf-8",
        )
        buf = io.StringIO()
        with mock.patch("config.load", return_value=cfg), redirect_stdout(buf):
            rc = cli.run(["last24", "--db", str(self.db_path), "--import-jobs"])
        self.assertEqual(rc, 0)
        self.assertIn("imported last24-room [room]", buf.getvalue())
        self.assertFalse(meta_path.exists())
        self.assertFalse(prompt_path.exists())
        self.assertFalse(result_path.exists())
        self.assertIn(
            "队列生成的最近24小时小结。",
            (self.room_dir / "summary-last-24.md").read_text(encoding="utf-8"),
        )

        # 0 recent cards writes fallback directly and removes any pending queue files
        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            last24.export_last24_job(self.conn, "room", prof, db_path=self.db_path, cfg=cfg)
        self.assertTrue(meta_path.is_file())
        self.conn.execute("DELETE FROM cards")
        self.conn.commit()
        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            empty_res = last24.export_last24_job(self.conn, "room", prof, db_path=self.db_path, cfg=cfg)
        self.assertFalse(empty_res["queued"])
        self.assertFalse(meta_path.exists())
        self.assertFalse(prompt_path.exists())
        self.assertIn(
            "最近24小时没有可见的新事件卡。",
            (self.room_dir / "summary-last-24.md").read_text(encoding="utf-8"),
        )

    def test_include_body_respects_private_visibility_and_queue_omits_local_tools(self):
        from unittest import mock

        qdir = self.root / "last24-queue-vis" / "room"
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(self.room_dir),
                        "persona": str(self.persona),
                        "last24_model": "gemini-last24",
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    },
                    {
                        "name": "other",
                        "outputs": {"cards_last24": False, "last24_summary": False},
                    },
                ]
            },
            settings_data={
                "timezone": "Asia/Shanghai",
                "model_profiles": {
                    "gemini-last24": {
                        "provider": "queue",
                        "model": "gemini-app",
                        "queue_dir": str(qdir),
                    }
                },
                "last24_summary": {
                    "enabled": True,
                    "agent_name": "Summarizer",
                    "model_profile": "gemini-last24",
                    "max_chars": 300,
                },
            },
            base_dir=self.root,
        )
        self.conn.execute("UPDATE cards SET private = 'own secret line' WHERE card_id = 'a#1'")
        self.conn.execute(
            "INSERT INTO cards "
            "(card_id, session_id, headline, share, private, timestamp, room) "
            "VALUES ('b#1', 's2', 'Other room headline', 'cross room shared body', "
            "'cross room secret DO NOT LEAK', datetime('now', '+1 second'), 'other')"
        )
        self.conn.execute(
            "INSERT INTO cards "
            "(card_id, session_id, headline, share, private, timestamp, room) "
            "VALUES ('c#1', 's3', 'Other private only', '', 'hidden other private', "
            "datetime('now', '+2 seconds'), 'other')"
        )
        self.conn.commit()

        headline_only = context.render_cards_last_24(self.conn, "room", cfg=cfg)
        self.assertIn("--card ID", headline_only)
        self.assertNotIn("migration done", headline_only)
        self.assertNotIn("own secret line", headline_only)
        self.assertNotIn("cross room shared body", headline_only)

        with_body = context.render_cards_last_24(self.conn, "room", cfg=cfg, include_body=True)
        self.assertNotIn("--card ID", with_body)
        self.assertIn("migration done", with_body)
        self.assertIn("own secret line", with_body)
        self.assertIn("cross room shared body", with_body)
        self.assertNotIn("cross room secret DO NOT LEAK", with_body)
        self.assertNotIn("Other private only", with_body)
        self.assertNotIn("hidden other private", with_body)

        prof = cfg.model_profile("gemini-last24")
        with mock.patch.object(last24, "WORKBENCH_DIR", self.workbenches):
            res = last24.export_last24_job(self.conn, "room", prof, db_path=self.db_path, cfg=cfg)
        prompt_text = Path(res["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("migration done", prompt_text)
        self.assertIn("own secret line", prompt_text)
        self.assertIn("cross room shared body", prompt_text)
        self.assertNotIn("cross room secret DO NOT LEAK", prompt_text)
        self.assertNotIn("hidden other private", prompt_text)
        self.assertNotIn("./recall", prompt_text)
        self.assertNotIn("./submit", prompt_text)
        self.assertNotIn("<queue_output>", prompt_text)
        self.assertNotIn(str(self.workbenches), prompt_text)


if __name__ == "__main__":
    unittest.main()
