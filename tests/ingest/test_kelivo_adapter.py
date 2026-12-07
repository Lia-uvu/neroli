"""Tests for src/kelivo_adapter.py."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import db  # noqa: E402
import kelivo_adapter  # noqa: E402
import loaders  # noqa: E402


def _create_kelivo_zip(dest_zip: Path) -> None:
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = Path(tmp.name)
    try:
        kc = sqlite3.connect(db_path)
        kc.executescript(
            """
            CREATE TABLE assistant_rows (id TEXT PRIMARY KEY, sort_order INTEGER, payload TEXT, updated_at INTEGER);
            CREATE TABLE conversation_rows (
                id TEXT PRIMARY KEY, title TEXT, created_at INTEGER, updated_at INTEGER,
                is_pinned INTEGER, assistant_id TEXT, truncate_index INTEGER,
                version_selections_json TEXT, summary TEXT, last_summarized_message_count INTEGER,
                chat_suggestions_json TEXT, injected_memory_hash TEXT, last_memory_extracted_order INTEGER,
                chat_model_provider TEXT, chat_model_id TEXT, extras_json TEXT
            );
            CREATE TABLE message_rows (
                id TEXT PRIMARY KEY, conversation_id TEXT, role TEXT, timestamp INTEGER,
                model_id TEXT, provider_id TEXT, total_tokens INTEGER, is_streaming INTEGER,
                reasoning_start_at INTEGER, reasoning_finished_at INTEGER, translation TEXT,
                reasoning_segments_json TEXT, group_id TEXT, version INTEGER,
                prompt_tokens INTEGER, completion_tokens INTEGER, cached_tokens INTEGER,
                duration_ms INTEGER, message_order INTEGER, updated_at INTEGER,
                sender_id TEXT, extras_json TEXT
            );
            CREATE TABLE message_part_rows (
                part_id TEXT PRIMARY KEY, conversation_id TEXT, revision_id TEXT,
                ordinal INTEGER, kind TEXT, payload TEXT, created_at INTEGER, updated_at INTEGER
            );
            """
        )
        kc.execute(
            "INSERT INTO assistant_rows VALUES (?, 0, ?, 1)",
            ("a-claude", json.dumps({"id": "a-claude", "name": "Claude"})),
        )
        kc.execute(
            "INSERT INTO assistant_rows VALUES (?, 1, ?, 1)",
            ("a-other", json.dumps({"id": "a-other", "name": "dogy"})),
        )

        # Conv 1: mixed rerolls (gpt-4o v0 vs claude v1/v2), selects v1 via version_selections_json
        kc.execute(
            "INSERT INTO conversation_rows (id, title, created_at, updated_at, assistant_id, version_selections_json) "
            "VALUES ('c1', 'Chat 1', 1771091994000000, 1771092100000000, 'a-claude', ?)",
            (json.dumps({"g-a1": 1}),),
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m1', 'c1', 'user', 1771091994000000, NULL, NULL, 'm1', 0, 0)"
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m2-gpt', 'c1', 'assistant', 1771092000000000, 'openai/gpt-4o', 'OpenRouter', 'g-a1', 0, 1)"
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m2-c1', 'c1', 'assistant', 1771092010000000, 'anthropic/claude-opus-4.6', 'OpenRouter', 'g-a1', 1, 2)"
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m2-c2', 'c1', 'assistant', 1771092020000000, 'anthropic/claude-opus-4.6', 'OpenRouter', 'g-a1', 2, 3)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p1', 'c1', 'm1', 0, 'text', 'hi claude', 1, 1)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p2', 'c1', 'm2-gpt', 0, 'text', 'hi from 4o', 1, 1)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p3', 'c1', 'm2-c1', 0, 'text', 'hi from claude v1', 1, 1)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p4', 'c1', 'm2-c2', 0, 'text', 'hi from claude v2', 1, 1)"
        )

        # Conv 2: under Claude assistant, but only qwen reply -> skipped completely
        kc.execute(
            "INSERT INTO conversation_rows (id, title, created_at, updated_at, assistant_id, version_selections_json) "
            "VALUES ('c2', 'Qwen Only', 1771093000000000, 1771093100000000, 'a-claude', '{}')"
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m3', 'c2', 'user', 1771093000000000, NULL, NULL, 'm3', 0, 0)"
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m4', 'c2', 'assistant', 1771093050000000, 'qwen/qwen3.5', 'OpenRouter', 'm4', 0, 1)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p5', 'c2', 'm3', 0, 'text', 'q?', 1, 1)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p6', 'c2', 'm4', 0, 'text', 'qwen reply', 1, 1)"
        )

        # Conv 3: other assistant -> excluded
        kc.execute(
            "INSERT INTO conversation_rows (id, title, created_at, updated_at, assistant_id, version_selections_json) "
            "VALUES ('c3', 'Other Assistant', 1771094000000000, 1771094100000000, 'a-other', '{}')"
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m5', 'c3', 'user', 1771094000000000, NULL, NULL, 'm5', 0, 0)"
        )
        kc.execute(
            "INSERT INTO message_rows (id, conversation_id, role, timestamp, model_id, provider_id, group_id, version, message_order) "
            "VALUES ('m6', 'c3', 'assistant', 1771094050000000, 'anthropic/claude-opus-4.6', 'OpenRouter', 'm6', 0, 1)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p7', 'c3', 'm5', 0, 'text', 'other u', 1, 1)"
        )
        kc.execute(
            "INSERT INTO message_part_rows VALUES ('p8', 'c3', 'm6', 0, 'text', 'other a', 1, 1)"
        )
        kc.commit()
        kc.close()

        with zipfile.ZipFile(dest_zip, "w") as zf:
            zf.write(db_path, "database/kelivo.db")
    finally:
        db_path.unlink(missing_ok=True)


class KelivoAdapterTest(unittest.TestCase):
    def test_filters_assistant_and_non_claude_models_and_ingests_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zip_path = tmp / "kelivo_backup.zip"
            _create_kelivo_zip(zip_path)

            exported = kelivo_adapter.build_kelivo_tree([zip_path], room="den")
            self.assertEqual(exported.report["conversations_seen"], 2)
            self.assertEqual(exported.report["skipped_non_claude_conversations"], 1)
            self.assertEqual(exported.report["dropped_non_claude_messages"], 2)
            self.assertEqual(exported.report["nodes"], 2)
            self.assertEqual(exported.report["observations"], 1)

            nodes = exported.envelope["nodes"]
            self.assertEqual([n["native_node_id"] for n in nodes], ["m1", "m2-c1"])
            self.assertIsNone(nodes[0]["native_parent_node_id"])
            self.assertEqual(nodes[1]["native_parent_node_id"], "m1")
            self.assertEqual(nodes[1]["message"]["content"], [{"type": "text", "text": "hi from claude v1"}])
            self.assertEqual(nodes[1]["message"]["model"], "anthropic/claude-opus-4.6")

            persona_dir = tmp / "prompts" / "personas"
            persona_dir.mkdir(parents=True, exist_ok=True)
            (persona_dir / "den.md").write_text("persona\n", encoding="utf-8")
            cfg = config.from_dicts(
                {
                    "rooms": [{"name": "den"}],
                    "sources": [{"adapter": "kelivo", "room": "den", "cards": True}],
                },
                base_dir=tmp,
            )
            batch = loaders.load_conversation_tree(exported.envelope, zip_path, cfg=cfg)
            db_file = tmp / "fragments.db"
            conn = db.connect(db_file)
            try:
                db.ingest_conversation_tree(conn, batch, project_cards=False)
                rows = conn.execute(
                    "SELECT native_node_id, role, text FROM conversation_nodes ORDER BY occurred_at"
                ).fetchall()
                self.assertEqual([(r["native_node_id"], r["role"], r["text"]) for r in rows], [
                    ("m1", "user", "hi claude"),
                    ("m2-c1", "assistant", "hi from claude v1"),
                ])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
