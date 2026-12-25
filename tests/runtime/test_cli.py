"""Tests for cli.py subcommands and legacy flag compatibility."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import cli  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.den_dir = self.root / "den"
        self.loft_dir = self.root / "loft"
        self.den_dir.mkdir()
        self.loft_dir.mkdir()
        self.proj_dir = self.root / "proj-den"
        self.proj_dir.mkdir()
        personas = self.root / "prompts" / "personas"
        personas.mkdir(parents=True)
        (personas / "den.md").write_text("den persona\n", encoding="utf-8")
        (personas / "loft.md").write_text("loft persona\n", encoding="utf-8")

        config_dir = self.root / "config"
        config_dir.mkdir()
        self.rooms_file = config_dir / "rooms.json"
        self.settings_file = config_dir / "settings.json"
        self.rooms_file.write_text(
            json.dumps(
                {
                    "rooms": [
                        {
                            "name": "den",
                            "dir": str(self.den_dir),
                            "outputs": {"cards_last24": True, "midlayer": True},
                        },
                        {"name": "loft", "dir": str(self.loft_dir)},
                    ],
                    "sources": [
                        {"adapter": "porch", "rooms": ["den", "loft"], "cards": True},
                        {
                            "adapter": "claude-code",
                            "room": "den",
                            "path": str(self.proj_dir),
                            "watch": True,
                            "cards": True,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.settings_file.write_text(
            json.dumps({"watcher": {"ingest_debounce_seconds": 7}, "card_gen": {"model": "gpt-5.5"}}),
            encoding="utf-8",
        )
        self.cfg = config.load(self.rooms_file, self.settings_file, base_dir=self.root)
        self.db_path = self.root / "fragments.db"
        db.connect(self.db_path).close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_out(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.run(argv)
        return rc, buf.getvalue()

    def test_config_subcommands_validate_rooms_sources_and_setting(self) -> None:
        rc, out = self._run_out(
            [
                "config", "validate",
                "--rooms-file", str(self.rooms_file),
                "--settings-file", str(self.settings_file),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertIn("2 rooms (den, loft)", out)

        rc, rooms_out = self._run_out(
            [
                "config", "rooms", "--with-dir",
                "--rooms-file", str(self.rooms_file),
                "--settings-file", str(self.settings_file),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            rooms_out.strip().splitlines(),
            [f"den\t{self.den_dir}", f"loft\t{self.loft_dir}"],
        )

        rc, src_out = self._run_out(
            [
                "config", "sources", "--adapter", "claude-code", "--watch",
                "--rooms-file", str(self.rooms_file),
                "--settings-file", str(self.settings_file),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(src_out.strip(), str(self.proj_dir))

        rc, set_out = self._run_out(
            [
                "config", "setting", "watcher.ingest_debounce_seconds",
                "--rooms-file", str(self.rooms_file),
                "--settings-file", str(self.settings_file),
            ]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(set_out.strip(), "7")

    def test_ingest_subcommand_and_legacy_ingest_only_never_reconcile_deleted_files(self) -> None:
        tree_file = self.root / "porch-tree.json"
        tree_file.write_text(
            json.dumps(
                {
                    "format": "neroli-conversation-tree-v1",
                    "source": "porch",
                    "room": "den",
                    "nodes": [
                        {
                            "native_node_id": "n1",
                            "native_parent_node_id": None,
                            "occurred_at": "2026-08-03T10:00:00Z",
                            "kind": "message",
                            "source_type": "message",
                            "message": {"role": "user", "content": [{"type": "text", "text": "porch hello"}]},
                        }
                    ],
                    "observations": [
                        {
                            "native_context_id": "ctx-1",
                            "kind": "cursor",
                            "observed_at": "2026-08-03T10:01:00Z",
                            "native_node_id": "n1",
                            "payload": {},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        with mock.patch("config.load", return_value=self.cfg), \
             mock.patch("cli.reconcile_deleted_files") as rec_mock:
            rc1, _ = self._run_out(["--db", str(self.db_path), "--ingest-only", str(tree_file)])
            self.assertEqual(rc1, 0)
            rec_mock.assert_not_called()

            # Subcommand ingest also skips reconcile unless --reconcile-deleted is explicit
            rc2, _ = self._run_out(["ingest", "--db", str(self.db_path), str(tree_file)])
            self.assertEqual(rc2, 0)
            rec_mock.assert_not_called()

        # Legacy & subcommand history projections share policy/View behavior
        with mock.patch("config.load", return_value=self.cfg):
            rc_hist, hist_out = self._run_out(
                ["history", "render", "--db", str(self.db_path), "--viewer", "loft", "--room", "den"]
            )
            self.assertEqual(rc_hist, 0)
            self.assertEqual(json.loads(hist_out)["nodes"], [])

            rc_leg, leg_out = self._run_out(
                ["--db", str(self.db_path), "--render-history", "--history-room", "den"]
            )
            self.assertEqual(rc_leg, 0)
            self.assertEqual(len(json.loads(leg_out)["nodes"]), 1)

    def test_no_stale_model_or_agent_names_in_cli(self) -> None:
        text = (ROOT / "src" / "cli.py").read_text(encoding="utf-8")
        for stale in ("gpt-5.4-mini", "gpt-5.6-sol", "Terra"):
            self.assertNotIn(stale, text)


if __name__ == "__main__":
    unittest.main()
