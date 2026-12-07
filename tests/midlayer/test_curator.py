"""夜间 curator 阶段3 的落盘与 prompt 注入回归（不调模型）。

守：输出解析、digest 落库/落盘、{tree-view} 与 persona 注入、无新卡跳过。
用假的 model_factory 跑通 run_curation 的解析→落盘链路，Config 打到临时目录，
绝不写真实 agent room，也绝不碰 data/fragments.db。
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import curator  # noqa: E402
import db  # noqa: E402

FENCED = """好的，我看完了。

```json
{
  "digest": "要点一\\n要点二"
}
```
"""


def _tmp_conn():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    return db.connect(Path(tmp.name)), Path(tmp.name)


def _test_cfg(rooms_root: Path, settings_data: dict | None = None) -> config.Config:
    personas = rooms_root / "_personas"
    personas.mkdir(parents=True, exist_ok=True)
    specs = []
    for name in ("room", "other-room"):
        p = personas / f"{name}.md"
        p.write_text("I am Claude, Amy's long-term coding collaborator.\n", encoding="utf-8")
        specs.append(
            {
                "name": name,
                "dir": str(rooms_root / name),
                "persona": str(p),
                "outputs": {"midlayer": True},
            }
        )
    return config.from_dicts(
        {"rooms": specs},
        settings_data=settings_data or {"midlayer": {"enabled": True}},
        base_dir=rooms_root,
    )


class ParseTest(unittest.TestCase):
    def test_fenced_json(self):
        p = curator._parse_output(FENCED)
        self.assertEqual(p["digest"], "要点一\n要点二")

    def test_bare_braces(self):
        p = curator._parse_output('prefix {"digest": "x"} suffix')
        self.assertEqual(p["digest"], "x")

    def test_garbage_is_empty(self):
        self.assertEqual(curator._parse_output("no json here"), {})

    def test_digest_limit_prefers_paragraphs(self):
        # CJK 1 字≈1 token：每段 23 token，宽限线 50*1.1=55 → 留两段裁第三段
        text = "第一段" + "这" * 20 + "\n\n" + "第二段" + "这" * 20 + "\n\n" + "第三段" + "这" * 20
        limited = curator._limit_digest(text, max_tokens=50)
        self.assertIn("第一段", limited)
        self.assertIn("第二段", limited)
        self.assertNotIn("第三段", limited)


class WritebackTest(unittest.TestCase):
    def test_write_digest(self):
        conn, path = _tmp_conn()
        rooms = Path(tempfile.mkdtemp())
        cfg = _test_cfg(rooms)
        try:
            p = curator._parse_output(FENCED)
            curator._write_digest(conn, "room", "2026-07-02", p["digest"], "cli:codex", cfg=cfg)
            conn.commit()

            digest_md = (rooms / "room" / "digest.md").read_text(encoding="utf-8")
            self.assertIn("要点一", digest_md)
            self.assertIn("更新至 2026-07-02", digest_md)
            self.assertEqual(
                conn.execute("SELECT body FROM digests WHERE room='room'").fetchone()["body"],
                "要点一\n要点二",
            )
        finally:
            conn.close()
            path.unlink(missing_ok=True)


class RunCurationRenderTest(unittest.TestCase):
    """run_curation 的写盘与 prompt 注入（不调真实模型，export_workbench 打桩）。"""

    def _run(self, raw: str, night: str = "2026-07-02"):
        conn, path = _tmp_conn()
        conn.execute(
            "INSERT INTO cards (card_id, session_id, share, timestamp, room) "
            "VALUES ('t#1', 's1', 'Amy chose the repository license.', ?, 'room')",
            (f"{night}T12:00:00+00:00",),
        )
        rooms = Path(tempfile.mkdtemp())
        cfg = _test_cfg(rooms)
        wb = Path(tempfile.mkdtemp())
        (wb / "tree-view.md").write_text(
            "# 记忆树全景（2026-07-02｜视角：room）\n"
            "## [c0001] recall-pipeline/开源（6卡，2026-06~07-02）\n"
            "  🔥 [c0002] recall-pipeline/开源（6卡，高峰07-02）\n"
            "    ★ 07-02 Amy chose the repository license. (t#1)\n",
            encoding="utf-8",
        )
        prompts = []

        class FakeModel:
            name = "fake"

            def run(self, prompt):
                prompts.append(prompt)
                return raw

        with mock.patch("curator.curate_rooms", return_value=["room"]), \
             mock.patch("curator.export_workbench", return_value=wb), \
             mock.patch("curator.cleanup_old_workbenches", return_value=[]):
            res = curator.run_curation(
                conn, lambda cwd: FakeModel(), night=night, cfg=cfg
            )
        conn.close()
        path.unlink(missing_ok=True)
        return res, rooms / "room", prompts

    def test_digest_written(self):
        raw = '```json\n{"digest": "要点A（07-02）"}\n```'
        res, room_dir, _ = self._run(raw)
        digest_md = (room_dir / "digest.md").read_text(encoding="utf-8")
        self.assertIn("要点A", digest_md)
        self.assertIn("> 夜间 curator 根据当前记忆树重写\n", digest_md)
        self.assertEqual(res[0]["room"], "room")
        self.assertFalse(res[0]["submitted"])

    def test_no_fresh_cards_skips_room(self):
        conn, path = _tmp_conn()
        rooms = Path(tempfile.mkdtemp())
        cfg = _test_cfg(rooms)
        try:
            with mock.patch("curator.curate_rooms", return_value=["room"]), \
                 mock.patch("curator.export_workbench", side_effect=AssertionError("不该导出工作台")), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]):
                res = curator.run_curation(
                    conn, lambda cwd: self.fail("不该调模型"), night="2026-07-02", cfg=cfg
                )
            self.assertEqual(res, [{"room": "room", "skipped": "no-fresh-cards"}])
        finally:
            conn.close()
            path.unlink(missing_ok=True)

    def test_freshness_uses_last_successful_digest_not_failed_snapshot(self):
        conn, path = _tmp_conn()
        try:
            conn.execute(
                "INSERT INTO digests (night, room, body) VALUES ('2026-07-04', 'room', 'ok')"
            )
            conn.execute(
                "INSERT INTO tree_snapshots (night, cluster_id) VALUES "
                "('2026-07-05', 'c1'), ('2026-07-06', 'c1')"
            )
            conn.execute(
                "INSERT INTO cards (card_id, session_id, share, timestamp, room) "
                "VALUES ('retry#1', 's1', 'missed last night', "
                "'2026-07-05T12:00:00+00:00', 'room')"
            )
            conn.commit()

            self.assertEqual(curator.fresh_card_count(conn, "room", "2026-07-07"), 1)
            conn.execute("DELETE FROM digests")
            conn.commit()
            self.assertEqual(curator.fresh_card_count(conn, "room", "2026-07-07"), 1)
        finally:
            conn.close()
            path.unlink(missing_ok=True)

    def test_room_persona_and_tree_view_are_injected(self):
        raw = '```json\n{"digest": "d"}\n```'
        _res, _room_dir, prompts = self._run(raw)
        self.assertEqual(len(prompts), 1)
        self.assertIn("I am Claude, Amy's long-term coding collaborator.", prompts[0])
        self.assertIn("记忆树全景", prompts[0])
        self.assertIn("Amy chose the repository license.", prompts[0])
        self.assertNotIn("{room-context}", prompts[0])
        self.assertNotIn("{agent-persona}", prompts[0])
        self.assertNotIn("{tree-view}", prompts[0])
        self.assertNotIn("{digest-max}", prompts[0])

    def test_read_persona_text_strips_file_includes_and_empty_tags(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            persona = tmp / "AGENTS.md"
            persona.write_text(
                "I am Fern, email me@example.com or ping @amy in prose.\n\n"
                "<yard>\n@[../shed/YARD.md](../shed/YARD.md)\n</yard>\n\n"
                "<kept_memory>\n@kept.md\n</kept_memory>\n\n"
                "<digest>\n@./digest.md\n</digest>\n",
                encoding="utf-8",
            )
            cleaned = config.read_persona_text(persona)
            self.assertIn("me@example.com", cleaned)
            self.assertIn("@amy", cleaned)
            self.assertNotIn("YARD.md", cleaned)
            self.assertNotIn("kept.md", cleaned)
            self.assertNotIn("digest.md", cleaned)
            self.assertNotIn("<yard>", cleaned)
            self.assertNotIn("<kept_memory>", cleaned)
            self.assertNotIn("<digest>", cleaned)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_curator_context_injection_and_digest_rejection(self):
        rooms_root = Path(tempfile.mkdtemp())
        room_dir = rooms_root / "room"
        room_dir.mkdir(parents=True, exist_ok=True)
        (room_dir / "AGENTS.md").write_text(
            "Pure persona.\n\n<kept_memory>\n@[kept.md](kept.md)\n</kept_memory>\n",
            encoding="utf-8",
        )
        (room_dir / "kept.md").write_text("Manual kept memory.", encoding="utf-8")
        (room_dir / "digest.md").write_text("OLD DIGEST MUST NOT APPEAR", encoding="utf-8")

        with self.assertRaises(ValueError):
            config.from_dicts(
                {
                    "rooms": [
                        {
                            "name": "room",
                            "dir": str(room_dir),
                            "persona": str(room_dir / "AGENTS.md"),
                            "curator_context": ["kept.md", "digest.md"],
                            "outputs": {"midlayer": True},
                        }
                    ]
                },
                settings_data={"midlayer": {"enabled": True}},
                base_dir=rooms_root,
            )

        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(room_dir),
                        "persona": str(room_dir / "AGENTS.md"),
                        "curator_context": ["kept.md", "summary-last-24.md"],
                        "outputs": {"midlayer": True},
                    }
                ]
            },
            settings_data={"midlayer": {"enabled": True}},
            base_dir=rooms_root,
        )
        conn, db_path = _tmp_conn()
        wb = rooms_root / "wb"
        wb.mkdir()
        (wb / "tree-view.md").write_text("# tree\n", encoding="utf-8")
        prompts: list[str] = []

        class _CaptureRunner:
            name = "fake"

            def run(self, prompt: str) -> str:
                prompts.append(prompt)
                return '```json\n{"digest": "clean digest"}\n```'

        try:
            conn.execute(
                "INSERT INTO cards (card_id, session_id, share, timestamp, room) "
                "VALUES ('c#1', 's1', 'something happened', '2026-07-02T12:00:00+00:00', 'room')"
            )
            conn.commit()
            with mock.patch("curator.curate_rooms", return_value=["room"]), \
                 mock.patch("curator.export_workbench", return_value=wb), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]):
                curator.run_curation(conn, lambda _cwd: _CaptureRunner(), night="2026-07-02", cfg=cfg)
            self.assertEqual(len(prompts), 1)
            self.assertIn("Pure persona.", prompts[0])
            self.assertIn("### kept.md\n\nManual kept memory.", prompts[0])
            self.assertNotIn("@[kept.md]", prompts[0])
            self.assertNotIn("summary-last-24.md", prompts[0])
            self.assertNotIn("OLD DIGEST MUST NOT APPEAR", prompts[0])
        finally:
            conn.close()
            db_path.unlink(missing_ok=True)
            shutil.rmtree(rooms_root, ignore_errors=True)

    def test_split_placeholders_dedup_and_fallbacks(self):
        rooms_root = Path(tempfile.mkdtemp())
        room_dir = rooms_root / "room"
        room_dir.mkdir(parents=True, exist_ok=True)
        struct_file = rooms_root / "YARDS.md"
        struct_file.write_text("Yard layout text.\n", encoding="utf-8")
        (room_dir / "AGENTS.md").write_text(
            "Pure persona.\n\n@kept.md\n",
            encoding="utf-8",
        )
        (room_dir / "MEMORY.md").write_text("Long-term memory.", encoding="utf-8")
        (room_dir / "kept.md").write_text(
            "Manual kept with literal {tree-view}.", encoding="utf-8"
        )
        (room_dir / "summary-last-24.md").write_text(
            "Recent 24h summary.", encoding="utf-8"
        )
        (room_dir / "digest.md").write_text("OLD DIGEST MUST NOT APPEAR", encoding="utf-8")

        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(room_dir),
                        "persona": str(room_dir / "AGENTS.md"),
                        "curator_context": [
                            str(struct_file),
                            "MEMORY.md",
                            "kept.md",
                            "summary-last-24.md",
                        ],
                        "outputs": {"midlayer": True},
                    }
                ]
            },
            settings_data={
                "midlayer": {"enabled": True, "structure_file": str(struct_file)}
            },
            base_dir=rooms_root,
        )
        wb = rooms_root / "wb"
        wb.mkdir()
        (wb / "tree-view.md").write_text("# TREE_CONTENT\n", encoding="utf-8")
        split_tmpl = (
            "P:[{agent-persona}]\n"
            "S:[{structure}]\n"
            "L:[{long-term}]\n"
            "R:[{summary-last-24}]\n"
            "T:[{tree-view}]"
        )
        try:
            with mock.patch("curator._prompt_template", return_value=split_tmpl):
                rendered = curator._fill_prompt("room", "2026-07-02", wb, cfg=cfg)
            self.assertIn("P:[Pure persona.]", rendered)
            self.assertIn("S:[Yard layout text.]", rendered)
            self.assertIn(
                "L:[### MEMORY.md\n\nLong-term memory.\n\n"
                "### kept.md\n\nManual kept with literal {tree-view}.]",
                rendered,
            )
            self.assertIn("R:[Recent 24h summary.]", rendered)
            self.assertIn("T:[# TREE_CONTENT]", rendered)
            self.assertNotIn("OLD DIGEST MUST NOT APPEAR", rendered)
            self.assertEqual(rendered.count("Yard layout text."), 1)
            self.assertEqual(rendered.count("Recent 24h summary."), 1)

            bare_cfg = config.from_dicts(
                {
                    "rooms": [
                        {
                            "name": "room",
                            "dir": str(rooms_root / "bare"),
                            "persona": str(room_dir / "AGENTS.md"),
                            "outputs": {"midlayer": True},
                        }
                    ]
                },
                settings_data={
                    "midlayer": {
                        "enabled": True,
                        "structure_file": str(rooms_root / "missing-yards.md"),
                    }
                },
                base_dir=rooms_root,
            )
            with mock.patch("curator._prompt_template", return_value=split_tmpl):
                fallback_rendered = curator._fill_prompt(
                    "room", "2026-07-02", wb, cfg=bare_cfg
                )
            self.assertIn("S:[（无）]", fallback_rendered)
            self.assertIn("L:[（无）]", fallback_rendered)
            self.assertIn("R:[（无）]", fallback_rendered)
        finally:
            shutil.rmtree(rooms_root, ignore_errors=True)

    def test_per_room_midlayer_model_override_and_validation(self):
        import argparse
        import cli  # noqa: E402

        rooms_root = Path(tempfile.mkdtemp())
        personas = rooms_root / "_personas"
        personas.mkdir(parents=True, exist_ok=True)
        for name in ("room", "other-room"):
            (personas / f"{name}.md").write_text(
                f"persona for {name}\n", encoding="utf-8"
            )
        settings = {
            "timezone": "Asia/Shanghai",
            "model_profiles": {
                "cli-default": {"provider": "cli", "model": "example-cli-model"},
                "cli-fast": {"provider": "cli", "model": "example-fast-model"},
                "cli-explicit": {"provider": "cli", "model": "example-explicit-model"},
            },
            "midlayer": {
                "enabled": True,
                "model_profile": "cli-default",
            },
        }
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(rooms_root / "room"),
                        "persona": str(personas / "room.md"),
                        "midlayer_model": "cli-fast",
                        "outputs": {"midlayer": True},
                    },
                    {
                        "name": "other-room",
                        "dir": str(rooms_root / "other-room"),
                        "persona": str(personas / "other-room.md"),
                        "outputs": {"midlayer": True},
                    },
                ]
            },
            settings,
            base_dir=rooms_root,
        )
        self.assertEqual(cfg.room("room").midlayer_model, "cli-fast")
        self.assertIsNone(cfg.room("other-room").midlayer_model)

        with self.assertRaises(ValueError):
            config.from_dicts(
                {
                    "rooms": [
                        {
                            "name": "room",
                            "dir": str(rooms_root / "room"),
                            "persona": str(personas / "room.md"),
                            "midlayer_model": "nonexistent-profile",
                            "outputs": {"midlayer": True},
                        }
                    ]
                },
                settings,
                base_dir=rooms_root,
            )

        conn, path = _tmp_conn()
        wb = Path(tempfile.mkdtemp())
        (wb / "tree-view.md").write_text("# tree\n", encoding="utf-8")
        try:
            conn.execute(
                "INSERT INTO cards (card_id, session_id, share, timestamp, room) VALUES "
                "('r1#1', 's1', 'fact 1', '2026-07-02T12:00:00+00:00', 'room'), "
                "('r2#1', 's2', 'fact 2', '2026-07-02T12:00:00+00:00', 'other-room')"
            )
            conn.commit()

            seen_rooms: list[str | None] = []

            class _FakeRunner:
                name = "fake"

                def run(self, _prompt: str) -> str:
                    return '```json\n{"digest": "ok"}\n```'

            def _factory(cwd: str, *, room: str | None = None):
                seen_rooms.append(room)
                return _FakeRunner()

            with mock.patch("curator.export_workbench", return_value=wb), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]):
                curator.run_curation(conn, _factory, night="2026-07-02", cfg=cfg)
            self.assertEqual(seen_rooms, ["room", "other-room"])

            seen_profiles: list[str] = []

            def _fake_build(profile, *_args, **_kwargs):
                seen_profiles.append(profile.name)
                return _FakeRunner()

            args = argparse.Namespace(night="2026-07-02", profile=None, db=path)
            with mock.patch("treesnap.snapshot", return_value=None), \
                 mock.patch("curator.export_workbench", return_value=wb), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]), \
                 mock.patch.object(cli, "_build_runner_for_profile", side_effect=_fake_build):
                cli._run_curate_stage(conn, args, cfg, full=True)
            self.assertEqual(seen_profiles, ["cli-fast", "cli-default"])

            seen_profiles.clear()
            args_explicit = argparse.Namespace(
                night="2026-07-02", profile="cli-explicit", db=path
            )
            with mock.patch("treesnap.snapshot", return_value=None), \
                 mock.patch("curator.export_workbench", return_value=wb), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]), \
                 mock.patch.object(cli, "_build_runner_for_profile", side_effect=_fake_build):
                cli._run_curate_stage(conn, args_explicit, cfg, full=True)
            self.assertEqual(seen_profiles, ["cli-explicit", "cli-explicit"])
        finally:
            conn.close()
            path.unlink(missing_ok=True)

    def test_room_failure_does_not_block_other_rooms(self):
        rooms_root = Path(tempfile.mkdtemp())
        personas = rooms_root / "personas"
        personas.mkdir()
        (personas / "room.md").write_text("room persona", encoding="utf-8")
        (personas / "other-room.md").write_text("other persona", encoding="utf-8")
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(rooms_root / "room"),
                        "persona": str(personas / "room.md"),
                        "outputs": {"midlayer": True},
                    },
                    {
                        "name": "other-room",
                        "dir": str(rooms_root / "other-room"),
                        "persona": str(personas / "other-room.md"),
                        "outputs": {"midlayer": True},
                    },
                ]
            },
            settings_data={"midlayer": {"enabled": True, "digest_max_tokens": 1000}},
            base_dir=rooms_root,
        )
        conn, path = _tmp_conn()
        wb = rooms_root / "wb"
        wb.mkdir()
        (wb / "tree-view.md").write_text("# tree\n", encoding="utf-8")
        try:
            conn.execute(
                "INSERT INTO cards (card_id, session_id, share, timestamp, room) VALUES "
                "('r1#1', 's1', 'fact 1', '2026-07-02T12:00:00+00:00', 'room'), "
                "('r2#1', 's2', 'fact 2', '2026-07-02T12:00:00+00:00', 'other-room')"
            )
            conn.commit()

            class _PartialRunner:
                name = "fake"

                def __init__(self, room: str) -> None:
                    self.room = room

                def run(self, _prompt: str) -> str:
                    if self.room == "room":
                        raise RuntimeError("curator room boom")
                    return '```json\n{"digest": "other-room digest ok"}\n```'

            with mock.patch("curator.export_workbench", return_value=wb), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]), \
                 self.assertRaises(curator.CurationError) as ctx:
                curator.run_curation(
                    conn,
                    lambda _cwd, *, room=None: _PartialRunner(room or ""),
                    night="2026-07-02",
                    cfg=cfg,
                )
            self.assertEqual(len(ctx.exception.results), 1)
            self.assertEqual(ctx.exception.results[0]["room"], "other-room")
            self.assertEqual(len(ctx.exception.failures), 1)
            self.assertEqual(ctx.exception.failures[0][0], "room")
            self.assertIn(
                "other-room digest ok",
                (rooms_root / "other-room" / "digest.md").read_text(encoding="utf-8"),
            )
            self.assertFalse((rooms_root / "room" / "digest.md").exists())
            err_row = conn.execute(
                "SELECT step FROM model_calls WHERE session_id='room' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(err_row["step"], "curate:room:error")
        finally:
            conn.close()
            path.unlink(missing_ok=True)
            shutil.rmtree(rooms_root, ignore_errors=True)


class CurateQueueTest(unittest.TestCase):
    def test_export_import_and_mixed_cli_curate_queue(self):
        import argparse
        import json
        import card_queue  # noqa: E402
        import cli  # noqa: E402

        rooms_root = Path(tempfile.mkdtemp())
        personas = rooms_root / "_personas"
        personas.mkdir(parents=True, exist_ok=True)
        for name in ("room", "other-room"):
            (personas / f"{name}.md").write_text(f"persona for {name}\n", encoding="utf-8")

        qdir = rooms_root / "curate-queue" / "other-room"
        settings = {
            "timezone": "Asia/Shanghai",
            "model_profiles": {
                "cli-sync": {"provider": "cli", "model": "example-cli-model"},
                "queue-other": {
                    "provider": "queue",
                    "model": "gemini-app",
                    "queue_dir": str(qdir),
                },
            },
            "midlayer": {
                "enabled": True,
                "model_profile": "cli-sync",
                "digest_max_tokens": 1000,
            },
        }
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(rooms_root / "room"),
                        "persona": str(personas / "room.md"),
                        "outputs": {"midlayer": True},
                    },
                    {
                        "name": "other-room",
                        "dir": str(rooms_root / "other-room"),
                        "persona": str(personas / "other-room.md"),
                        "midlayer_model": "queue-other",
                        "outputs": {"midlayer": True},
                    },
                ]
            },
            settings,
            base_dir=rooms_root,
        )
        conn, path = _tmp_conn()
        wb_sync = rooms_root / "wb-sync"
        wb_sync.mkdir()
        (wb_sync / "tree-view.md").write_text("# sync tree\n", encoding="utf-8")
        wb_queue = rooms_root / "wb-queue"
        wb_queue.mkdir()
        (wb_queue / "tree-view.md").write_text("# queue tree\n", encoding="utf-8")
        try:
            # Skip when no fresh cards exist
            skip_res = curator.export_curate_job(
                conn, "other-room", "2026-07-02", cfg.model_profile("queue-other"),
                db_path=path, cfg=cfg,
            )
            self.assertEqual(skip_res, {"room": "other-room", "skipped": "no-fresh-cards"})

            conn.execute(
                "INSERT INTO cards (card_id, session_id, share, timestamp, room) VALUES "
                "('r1#1', 's1', 'sync fact', '2026-07-02T12:00:00+00:00', 'room'), "
                "('r2#1', 's2', 'queue fact', '2026-07-02T12:00:00+00:00', 'other-room')"
            )
            conn.commit()

            seen_profiles: list[str] = []

            class _FakeSyncRunner:
                name = "fake-sync"

                def run(self, _prompt: str) -> str:
                    return '```json\n{"digest": "sync room digest"}\n```'

            def _fake_build(profile, *_args, **_kwargs):
                seen_profiles.append(profile.name)
                return _FakeSyncRunner()

            def _fake_export(_conn, room_name, _night, _db_path=None, **_kwargs):
                return wb_queue if room_name == "other-room" else wb_sync

            args = argparse.Namespace(night="2026-07-02", profile=None, db=path)
            with mock.patch("treesnap.snapshot", return_value=None), \
                 mock.patch("curator.export_workbench", side_effect=_fake_export), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]), \
                 mock.patch.object(cli, "_build_runner_for_profile", side_effect=_fake_build):
                rc = cli._run_curate_stage(conn, args, cfg, full=True)
            self.assertEqual(rc, 0)
            self.assertEqual(seen_profiles, ["cli-sync"])
            self.assertIn(
                "sync room digest",
                (rooms_root / "room" / "digest.md").read_text(encoding="utf-8"),
            )

            job_id = "2026-07-02-other-room"
            meta_path = qdir / f"{job_id}.meta.json"
            prompt_path = qdir / f"{job_id}.prompt.md"
            result_path = qdir / f"{job_id}.json"
            self.assertTrue(meta_path.is_file())
            self.assertTrue(prompt_path.is_file())
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["kind"], "curate")
            self.assertEqual(meta["room"], "other-room")
            self.assertEqual(meta["workbench_dir"], str(wb_queue))
            prompt_text = prompt_path.read_text(encoding="utf-8")
            self.assertIn(str(wb_queue), prompt_text)
            self.assertIn(str(result_path), prompt_text)

            # Invalid result: records error, does not write digest.md, keeps queue files
            result_path.write_text('{"digest": ""}', encoding="utf-8")
            self.assertFalse(card_queue.has_completed_jobs(cfg=cfg))
            card_res = card_queue.import_card_jobs(conn, cfg=cfg, no_index=True)
            self.assertEqual(card_res, {"imported": [], "stale": [], "failed": []})

            bad_res = curator.import_curate_jobs(conn, cfg=cfg)
            self.assertEqual(bad_res["imported"], [])
            self.assertEqual(len(bad_res["failed"]), 1)
            self.assertTrue(meta_path.is_file())
            self.assertFalse((rooms_root / "other-room" / "digest.md").exists())
            err_row = conn.execute(
                "SELECT step FROM model_calls WHERE session_id='other-room' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(err_row["step"], "curate:other-room:error")

            # Valid result with optional feedback: writes digest.md + digests row + reports/curator-feedback.md and unlinks queue files
            result_path.write_text(
                '```json\n{"digest": "queue room digest", "feedback": "cold 枝条看不出日期范围"}\n```',
                encoding="utf-8",
            )
            good_res = curator.import_curate_jobs(conn, cfg=cfg)
            self.assertEqual(len(good_res["imported"]), 1)
            self.assertEqual(good_res["failed"], [])
            self.assertGreater(good_res["imported"][0]["feedback_chars"], 0)
            self.assertFalse(meta_path.exists())
            self.assertFalse(prompt_path.exists())
            self.assertFalse(result_path.exists())
            digest_text = (rooms_root / "other-room" / "digest.md").read_text(encoding="utf-8")
            self.assertIn("queue room digest", digest_text)
            self.assertNotIn("cold 枝条", digest_text)
            fb_text = (rooms_root / "reports" / "curator-feedback.md").read_text(encoding="utf-8")
            self.assertIn("2026-07-02 · other-room", fb_text)
            self.assertIn("cold 枝条看不出日期范围", fb_text)
            row = conn.execute(
                "SELECT body, model FROM digests WHERE room='other-room' AND night='2026-07-02'"
            ).fetchone()
            self.assertEqual(row["body"], "queue room digest")
            self.assertEqual(row["model"], "queue:gemini-app")
        finally:
            conn.close()
            path.unlink(missing_ok=True)
            shutil.rmtree(rooms_root, ignore_errors=True)


class FeedbackTest(unittest.TestCase):
    def test_run_curation_writes_feedback_only_when_non_empty(self):
        conn, path = _tmp_conn()
        rooms = Path(tempfile.mkdtemp())
        cfg = _test_cfg(rooms)
        wb = Path(tempfile.mkdtemp())
        (wb / "tree-view.md").write_text("# tree\n", encoding="utf-8")
        try:
            conn.execute(
                "INSERT INTO cards (card_id, session_id, share, timestamp, room) "
                "VALUES ('t#1', 's1', 'card', '2026-07-02T12:00:00+00:00', 'room')"
            )
            conn.commit()

            class _ModelNoFb:
                name = "fake"

                def run(self, _prompt):
                    return '{"digest": "d1", "feedback": "   "}'

            with mock.patch("curator.curate_rooms", return_value=["room"]), \
                 mock.patch("curator.export_workbench", return_value=wb), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]):
                res1 = curator.run_curation(conn, lambda _cwd: _ModelNoFb(), night="2026-07-02", cfg=cfg)
            self.assertNotIn("feedback_chars", res1[0])
            self.assertFalse((rooms / "reports" / "curator-feedback.md").exists())

            conn.execute(
                "INSERT INTO cards (card_id, session_id, share, timestamp, room) "
                "VALUES ('t#2', 's2', 'card2', '2026-07-03T12:00:00+00:00', 'room')"
            )
            conn.commit()

            class _ModelWithFb:
                name = "fake"

                def run(self, _prompt):
                    (wb / "submission.json").write_text(
                        json.dumps(
                            {
                                "digest": "d2",
                                "feedback": "recall --cluster 希望能直接带出首尾日期",
                            },
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    return ""

            with mock.patch("curator.curate_rooms", return_value=["room"]), \
                 mock.patch("curator.export_workbench", return_value=wb), \
                 mock.patch("curator.cleanup_old_workbenches", return_value=[]):
                res2 = curator.run_curation(conn, lambda _cwd: _ModelWithFb(), night="2026-07-03", cfg=cfg)
            self.assertGreater(res2[0]["feedback_chars"], 0)
            fb_file = rooms / "reports" / "curator-feedback.md"
            self.assertTrue(fb_file.is_file())
            fb_text = fb_file.read_text(encoding="utf-8")
            self.assertIn("2026-07-03 · room", fb_text)
            self.assertIn("recall --cluster 希望能直接带出首尾日期", fb_text)
            self.assertNotIn("recall --cluster", (rooms / "room" / "digest.md").read_text(encoding="utf-8"))
        finally:
            conn.close()
            path.unlink(missing_ok=True)
            shutil.rmtree(rooms, ignore_errors=True)
            shutil.rmtree(wb, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
