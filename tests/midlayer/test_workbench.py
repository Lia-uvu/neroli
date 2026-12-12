"""Tests for the view.db-free curator workbench and tolerant ./recall CLI."""
from __future__ import annotations

import subprocess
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
import last24  # noqa: E402


class WorkbenchAndRecallToleranceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "fragments.db"
        self.conn = db.connect(self.db_path)

        personas = self.root / "prompts" / "personas"
        personas.mkdir(parents=True)
        for room in ("room", "other-room"):
            (personas / f"{room}.md").write_text(f"{room} persona\n", encoding="utf-8")

        self.room_dir = self.root / "room"
        self.other_dir = self.root / "other-room"
        self.room_dir.mkdir()
        self.other_dir.mkdir()
        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "room",
                        "dir": str(self.room_dir),
                        "outputs": {
                            "cards_last24": True,
                            "last24_summary": True,
                            "midlayer": True,
                        },
                    },
                    {
                        "name": "other-room",
                        "dir": str(self.other_dir),
                        "outputs": {
                            "cards_last24": True,
                            "midlayer": True,
                        },
                    },
                ]
            },
            settings_data={
                "timezone": "UTC",
                "midlayer": {
                    "enabled": True,
                    "digest_max_tokens": 500,
                },
            },
            base_dir=self.root,
        )

        db.insert_card(
            self.conn,
            {
                "card_id": "room#1",
                "session_id": "s1",
                "turns": [1, 1],
                "headline": "room coffee",
                "share": "shared coffee preference",
                "private": "room secret whisper",
                "timestamp": "2026-08-03T10:00:00Z",
                "room": "room",
                "tags": ["coffee"],
            },
        )
        db.insert_card(
            self.conn,
            {
                "card_id": "other#1",
                "session_id": "s2",
                "turns": [1, 1],
                "headline": "other tea",
                "share": "shared tea note",
                "private": "other private thought",
                "timestamp": "2026-08-03T11:00:00Z",
                "room": "other-room",
                "tags": ["tea"],
            },
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_workbench_recall_is_readonly_and_tolerant(self) -> None:
        curator_dir = self.root / "curator_wb"
        last24_dir = self.root / "last24_wb"
        (self.room_dir / "cards-last-24.md").write_text("# cards\n", encoding="utf-8")

        with mock.patch.object(curator, "CURATOR_DIR", curator_dir), \
             mock.patch.object(last24, "WORKBENCH_DIR", last24_dir):
            dest_c = curator.export_workbench(
                self.conn, "room", "2026-08-03", self.db_path, cfg=self.cfg
            )
            dest_l = last24.export_workbench(
                self.conn, "room", self.db_path, cfg=self.cfg
            )

        self.assertFalse((dest_c / "view.db").exists())
        self.assertFalse((dest_c / "constants.json").exists())
        self.assertTrue((dest_c / "tree-view.md").exists())
        self.assertFalse((dest_l / "view.db").exists())
        self.assertIn("--readonly", (dest_c / "recall").read_text(encoding="utf-8"))
        self.assertIn("--viewer room", (dest_c / "recall").read_text(encoding="utf-8"))

        # Multi-card lookup + privacy isolation + zero card_access writes
        proc_multi = subprocess.run(
            [str(dest_c / "recall"), "--card", "room#1", "other#1"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_multi.returncode, 0, proc_multi.stderr)
        self.assertIn("room secret whisper", proc_multi.stdout)
        self.assertIn("shared tea note", proc_multi.stdout)
        self.assertNotIn("other private thought", proc_multi.stdout)

        # Unquoted multi-word search query
        proc_query = subprocess.run(
            [str(dest_c / "recall"), "coffee", "preference", "--mode", "keyword"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_query.returncode, 0, proc_query.stderr)
        self.assertIn("room#1", proc_query.stdout)

        # Stale/missing cluster ID gives actionable guidance
        proc_cluster = subprocess.run(
            [str(dest_c / "recall"), "--cluster", "c9999"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_cluster.returncode, 0, proc_cluster.stderr)
        self.assertIn("./recall --top", proc_cluster.stdout)

        # Read-only recall wrapper must never write card_access rows.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM card_access").fetchone()[0],
            0,
        )

    def test_render_recall_guide_single_source_and_curator_injection(self) -> None:
        import workbench

        cli_guide = workbench.render_recall_guide("cli")
        mcp_guide = workbench.render_recall_guide("mcp", viewer_hint="viewer defaults to 'den'")

        for expected in ("其他相关枝条", "--cluster", "--select platter", "--raw", "--card"):
            self.assertIn(expected, cli_guide)
        for expected in ("其他相关枝条", "neroli_recall", "neroli_card", "neroli_cluster", "viewer defaults to 'den'"):
            self.assertIn(expected, mcp_guide)

        with self.assertRaises(ValueError):
            workbench.render_recall_guide("unknown")

        dest = curator.export_workbench(self.conn, "room", "2026-10-05", self.db_path, cfg=self.cfg)
        filled = curator._fill_prompt("room", "2026-10-05", dest, cfg=self.cfg)
        self.assertNotIn("{recall-tools}", filled)
        self.assertNotIn("{recall_tools}", filled)
        self.assertIn("其他相关枝条", filled)
        self.assertIn("./recall --cluster <ID>", filled)


if __name__ == "__main__":
    unittest.main()
