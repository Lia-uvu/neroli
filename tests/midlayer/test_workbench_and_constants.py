"""Tests for the view.db-free workbench and thinned cross-room constants."""
from __future__ import annotations

import json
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


class WorkbenchAndConstantsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "fragments.db"
        self.conn = db.connect(self.db_path)

        personas = self.root / "prompts" / "personas"
        personas.mkdir(parents=True)
        for room in ("den", "loft"):
            (personas / f"{room}.md").write_text(f"{room} persona\n", encoding="utf-8")

        self.den_dir = self.root / "den"
        self.loft_dir = self.root / "loft"
        self.den_dir.mkdir()
        self.loft_dir.mkdir()
        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "den",
                        "dir": str(self.den_dir),
                        "outputs": {
                            "cards_last24": True,
                            "last24_summary": True,
                            "midlayer": True,
                        },
                    },
                    {
                        "name": "loft",
                        "dir": str(self.loft_dir),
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
                    "constants_max_items": 3,
                    "constants_max_chars": 220,
                },
            },
            base_dir=self.root,
        )

        db.insert_card(
            self.conn,
            {
                "card_id": "den#1",
                "session_id": "s1",
                "turns": [1, 1],
                "headline": "den coffee",
                "share": "shared coffee preference",
                "private": "den secret whisper",
                "timestamp": "2026-08-03T10:00:00Z",
                "room": "den",
                "tags": ["coffee"],
            },
        )
        db.insert_card(
            self.conn,
            {
                "card_id": "loft#1",
                "session_id": "s2",
                "turns": [1, 1],
                "headline": "loft tea",
                "share": "shared tea note",
                "private": "loft private thought",
                "timestamp": "2026-08-03T11:00:00Z",
                "room": "loft",
                "tags": ["tea"],
            },
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_workbench_recall_is_readonly_against_main_db_with_no_view_db(self) -> None:
        curator_dir = self.root / "curator_wb"
        last24_dir = self.root / "last24_wb"
        (self.den_dir / "cards-last-24.md").write_text("# cards\n", encoding="utf-8")

        with mock.patch.object(curator, "CURATOR_DIR", curator_dir), \
             mock.patch.object(last24, "WORKBENCH_DIR", last24_dir):
            dest_c = curator.export_workbench(
                self.conn, "den", "2026-08-03", self.db_path, cfg=self.cfg
            )
            dest_l = last24.export_workbench(
                self.conn, "den", self.db_path, cfg=self.cfg
            )

        self.assertFalse((dest_c / "view.db").exists())
        self.assertFalse((dest_l / "view.db").exists())
        self.assertIn("--readonly", (dest_c / "recall").read_text(encoding="utf-8"))
        self.assertIn("--viewer den", (dest_c / "recall").read_text(encoding="utf-8"))

        # Run ./recall wrapper as a subprocess to verify read-only main-DB access and isolation.
        proc_own = subprocess.run(
            [str(dest_c / "recall"), "--card", "den#1"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_own.returncode, 0, proc_own.stderr)
        self.assertIn("den secret whisper", proc_own.stdout)

        proc_other = subprocess.run(
            [str(dest_c / "recall"), "--card", "loft#1"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_other.returncode, 0, proc_other.stderr)
        self.assertIn("shared tea note", proc_other.stdout)
        self.assertNotIn("loft private thought", proc_other.stdout)

        # Read-only recall wrapper must never write card_access rows.
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM card_access").fetchone()[0],
            0,
        )

    def test_shared_constant_cross_room_edit_and_sync_and_budget_cap(self) -> None:
        # den adds 1 shared constant; loft updates it and adds another shared constant.
        curator._apply_constants_ops(
            self.conn,
            "den",
            [
                {"op": "add", "content": "User lives in Main", "shared": True},
                {"op": "add", "content": "den private only", "shared": False},
            ],
        )
        self.conn.commit()

        shared_id = self.conn.execute(
            "SELECT constant_id FROM constants WHERE shared = 1"
        ).fetchone()["constant_id"]
        den_priv_id = self.conn.execute(
            "SELECT constant_id FROM constants WHERE shared = 0 AND room = 'den'"
        ).fetchone()["constant_id"]

        # loft can update den-created shared=1 constant, but CANNOT modify den's private constant.
        res_loft = curator._apply_constants_ops(
            self.conn,
            "loft",
            [
                {"op": "update", "constant_id": shared_id, "content": "User lives in Main (updated)"},
                {"op": "update", "constant_id": den_priv_id, "content": "hijacked"},
                {"op": "retire", "constant_id": den_priv_id},
            ],
        )
        self.conn.commit()
        self.assertEqual(res_loft["update"], 1)
        self.assertEqual(res_loft["retire"], 0)
        self.assertEqual(res_loft["skipped"], 2)
        self.assertTrue(res_loft["shared_changed"])

        # run_curation where only loft has a fresh card on 2026-08-03 (den has no fresh card on 08-04):
        # verify loft adding/updating a shared constant re-renders den/constants.md too!
        self.conn.execute(
            "INSERT INTO digests (night, room, body) VALUES ('2026-08-03', 'den', 'ok')"
        )
        self.conn.execute(
            "INSERT INTO cards (card_id, session_id, share, private, timestamp, room) "
            "VALUES ('loft#new', 's3', '', 'new loft private', '2026-08-04T12:00:00Z', 'loft')"
        )
        self.conn.commit()

        wb = self.root / "wb"
        wb.mkdir()
        (wb / "constants.json").write_text(
            json.dumps(curator._room_constants(self.conn, "loft")),
            encoding="utf-8",
        )
        (wb / "tree-report.md").write_text("今晚有新卡的线：\n（无）\n", encoding="utf-8")
        (wb / "tree-full-picture.md").write_text("来路\n", encoding="utf-8")

        class FakeModel:
            name = "fake"

            def run(self, _prompt):
                return json.dumps(
                    {
                        "digest": "loft digest",
                        "constants": [
                            {"op": "add", "content": "Shared Fact 2", "shared": True},
                            {"op": "add", "content": "Shared Fact 3", "shared": True},
                            {"op": "add", "content": "Shared Fact 4", "shared": True},
                        ],
                    },
                    ensure_ascii=False,
                )

        with mock.patch("curator.export_workbench", return_value=wb), \
             mock.patch("curator.cleanup_old_workbenches", return_value=[]):
            results = curator.run_curation(
                self.conn, lambda _cwd: FakeModel(), night="2026-08-04", cfg=self.cfg
            )

        self.assertEqual(results[0]["room"], "den")
        self.assertEqual(results[0]["skipped"], "no-fresh-cards")
        den_constants = (self.den_dir / "constants.md").read_text(encoding="utf-8")
        self.assertIn("User lives in Main (updated)", den_constants)
        self.assertIn("Shared Fact 2", den_constants)
        # Budget max_items=3, total items=5 -> excess 2 items truncated with notice
        self.assertIn("超额", den_constants)


if __name__ == "__main__":
    unittest.main()
