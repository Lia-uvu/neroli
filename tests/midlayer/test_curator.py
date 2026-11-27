"""夜间 curator 阶段3 的落盘与 prompt 注入回归（不调模型）。

守：输出解析、digest 落库/落盘、{tree-view} 与 persona 注入、无新卡跳过。
用假的 model_factory 跑通 run_curation 的解析→落盘链路，Config 打到临时目录，
绝不写真实 agent room，也绝不碰 data/fragments.db。
"""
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
        self.assertNotIn("{agent-persona}", prompts[0])
        self.assertNotIn("{tree-view}", prompts[0])
        self.assertNotIn("{digest-max}", prompts[0])


if __name__ == "__main__":
    unittest.main()
