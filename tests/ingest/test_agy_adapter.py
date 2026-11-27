"""Tests for Antigravity (agy) transcript adapter and tree ingestion."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import db  # noqa: E402
import loaders  # noqa: E402
from agy_adapter import discover_agy_transcripts, export_agy_tree  # noqa: E402


class AgyAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.agy_home = self.root / "antigravity"
        self.studio_dir = self.root / "studio"
        self.other_dir = self.root / "other-workspace"
        self.studio_dir.mkdir(parents=True)
        self.other_dir.mkdir(parents=True)
        (self.root / "prompts" / "personas").mkdir(parents=True)
        (self.root / "prompts" / "personas" / "studio.md").write_text(
            "studio persona", encoding="utf-8"
        )
        self._init_summary_db()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _init_summary_db(self) -> None:
        self.agy_home.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.agy_home / "conversation_summaries.db")
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                workspace_uris TEXT NOT NULL,
                parent_conversation_id TEXT NOT NULL DEFAULT '',
                nesting_depth INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT ''
            )
            """
        )
        rows = [
            ("conv-st-1", json.dumps([f"file://{self.studio_dir}"]), "", 0, ""),
            ("conv-st-sub", json.dumps([f"file://{self.studio_dir}"]), "conv-st-1", 1, ""),
            (
                "conv-st-cli",
                json.dumps([f"file://{self.studio_dir}"]),
                "",
                0,
                "CORTEX_TRAJECTORY_SOURCE_CLI",
            ),
            ("conv-other", json.dumps([f"file://{self.other_dir}"]), "", 0, ""),
        ]
        conn.executemany(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)", rows
        )
        conn.commit()
        conn.close()

        for cid in ("conv-st-1", "conv-st-sub", "conv-st-cli", "conv-other"):
            log_dir = self.agy_home / "brain" / cid / ".system_generated" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            steps = [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-11-23T10:00:00Z",
                    "content": f"hello from {cid}",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-11-23T10:00:05Z",
                    "thinking": "internal thought",
                    "tool_calls": [{"name": "read_file"}],
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-11-23T10:00:06Z",
                    "content": "tool output ignored",
                },
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-11-23T10:00:10Z",
                    "content": f"reply in {cid}",
                },
                {
                    "step_index": 4,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "created_at": "2026-11-23T10:00:11Z",
                    "content": "system notice ignored",
                },
                {
                    "step_index": 5,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "RUNNING",
                    "created_at": "2026-11-23T10:00:12Z",
                    "content": "partial streaming reply ignored",
                },
            ]
            (log_dir / "transcript_full.jsonl").write_text(
                "\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n",
                encoding="utf-8",
            )

    def test_discover_filters_workspace_subagents_and_headless_cli(self) -> None:
        found = discover_agy_transcripts(self.agy_home, self.studio_dir)
        self.assertEqual([cid for cid, _ in found], ["conv-st-1"])

    def test_export_and_ingest_idempotent_tree_and_turns(self) -> None:
        found = discover_agy_transcripts(self.agy_home, self.studio_dir)
        envelope = export_agy_tree(found, room="studio")
        self.assertEqual(envelope["format"], "neroli-conversation-tree-v1")
        self.assertEqual(envelope["source"], "agy")
        self.assertEqual(envelope["room"], "studio")
        self.assertEqual(
            [(n["native_node_id"], n["native_parent_node_id"], n["message"]["role"]) for n in envelope["nodes"]],
            [
                ("conv-st-1:0", None, "user"),
                ("conv-st-1:3", "conv-st-1:0", "assistant"),
            ],
        )
        self.assertEqual(len(envelope["observations"]), 1)
        self.assertEqual(envelope["observations"][0]["native_node_id"], "conv-st-1:3")

        cfg = config.from_dicts(
            {
                "rooms": [{"name": "studio", "dir": str(self.studio_dir)}],
                "sources": [
                    {
                        "adapter": "agy",
                        "room": "studio",
                        "path": str(self.agy_home),
                        "cards": True,
                        "card_model": "deepseek-api",
                    }
                ],
            },
            {
                "model_profiles": {
                    "deepseek-api": {
                        "provider": "api",
                        "base_url": "https://api.deepseek.com/v1",
                        "api_key_env": "DEEPSEEK_API_KEY",
                        "model": "deepseek-chat",
                    }
                },
                "card_gen": {"model_profile": "deepseek-api"},
            },
            base_dir=self.root,
        )
        batch = loaders.load_conversation_tree(envelope, Path("agy-studio.json"), cfg=cfg)
        conn = db.connect(self.root / "test.db")
        try:
            changed = db.ingest_conversation_tree(conn, batch)
            self.assertEqual(len(changed), 1)
            self.assertEqual(
                conn.execute("SELECT revision FROM change_watermarks WHERE name='nodes'").fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM conversation_nodes_fts").fetchone()[0],
                2,
            )
            # Replay must be idempotent
            changed_again = db.ingest_conversation_tree(conn, batch)
            self.assertEqual(changed_again, [])
            self.assertEqual(
                conn.execute("SELECT revision FROM change_watermarks WHERE name='nodes'").fetchone()[0],
                2,
            )
            turns_count = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
            self.assertEqual(turns_count, 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
