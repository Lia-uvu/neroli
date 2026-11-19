"""Tests and schema snapshots for the thin view-first MCP server."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import db  # noqa: E402
import mcp_server  # noqa: E402


def _card(
    card_id: str,
    *,
    room: str,
    headline: str,
    share: str = "",
    private: str = "",
    session: str = "session",
    turns: tuple[int, int] = (1, 2),
    source: str = "porch",
) -> dict:
    return {
        "card_id": card_id,
        "session_id": session,
        "turns": list(turns),
        "headline": headline,
        "share": share,
        "private": private,
        "timestamp": "2026-08-03T10:00:00Z",
        "room": room,
        "tags": [],
        "source": source,
    }


class NeroliMcpServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.path = root / "mcp.db"
        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {"name": "den"},
                    {"name": "loft"},
                    {"name": "workshop"},
                ]
            },
            base_dir=root,
        )
        writable = db.connect(self.path)
        db.insert_card(
            writable,
            _card(
                "den#1",
                room="den",
                headline="本房的礼物",
                share="可以分享的礼物",
                private="只有 den 能看的细节",
                turns=(1, 2),
            ),
        )
        writable.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, parent_node_id,
             occurred_at, kind, source_type, role, text, message_json)
            VALUES ('den-history-user', 'porch', 'den', 'history-user', NULL,
                    '2026-10-24T00:45:00Z', 'message', 'message', 'user',
                    '家里突然出现一只蜈蚣', '{}')
            """
        )
        writable.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, parent_node_id,
             occurred_at, kind, source_type, role, text, message_json)
            VALUES ('den-history-assistant', 'porch', 'den', 'history-assistant',
                    'den-history-user', '2026-10-24T00:46:00Z', 'message',
                    'message', 'assistant', '用吸尘器处理了它', '{}')
            """
        )
        writable.execute(
            """
            INSERT INTO conversation_observations
            (observation_id, source, room, native_context_id, kind, observed_at,
             node_id, native_node_id, payload_json)
            VALUES ('den-history-observation', 'porch', 'den', 'den-context',
                    'cursor', '2026-10-24T00:47:00Z', 'den-history-assistant',
                    'history-assistant', '{}')
            """
        )
        writable.execute(
            "INSERT INTO card_nodes (card_id, node_id, position) VALUES ('den#1', 'den-history-assistant', 1)"
        )
        db.insert_card(
            writable,
            _card(
                "den#2",
                room="den",
                headline="本房后来",
                share="后续",
                private="后续私密",
                turns=(3, 4),
            ),
        )
        db.insert_card(
            writable,
            _card(
                "loft#1",
                room="loft",
                headline="他房可见卡",
                share="公开的梧桐",
                private="隐藏的秘密",
                session="session",
                turns=(5, 6),
            ),
        )
        writable.execute(
            """
            INSERT INTO messages
            (source_uuid, role, speaker, text, timestamp, source)
            VALUES ('loft-message-1', 'user', 'Lia', 'loft 原始对话',
                    '2026-08-03T10:00:00Z', 'test')
            """
        )
        writable.execute(
            """
            INSERT INTO turns
            (session_id, source_uuid, round, message_seq, source_file, line_no)
            VALUES ('session', 'loft-message-1', 5, 1, NULL, NULL)
            """
        )
        db.insert_card(
            writable,
            _card(
                "loft#2",
                room="loft",
                headline="他房不可见卡",
                private="绝对秘密",
                session="other",
            ),
        )
        writable.commit()
        writable.close()
        self.conn = mcp_server.connect_readonly(self.path)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def call(
        self,
        name: str,
        arguments: dict,
        *,
        default_viewer: str | None = None,
        cfg: config.Config | None = None,
    ) -> dict:
        result = mcp_server.call_tool(
            self.conn,
            default_viewer,
            name,
            arguments,
            cfg=self.cfg if cfg is None else cfg,
        )
        if result.get("isError"):
            return result
        text_payload = json.loads(result["content"][0]["text"])
        self.assertEqual(result["structuredContent"], text_payload)
        return result["structuredContent"]

    def test_server_connection_is_query_only(self) -> None:
        with self.assertRaises(sqlite3.OperationalError):
            self.conn.execute("DELETE FROM cards")

    def test_input_schema_snapshots_for_all_six_tools(self) -> None:
        listed = mcp_server.dispatch(
            self.conn,
            "den",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            cfg=self.cfg,
        )
        tools = {tool["name"]: tool["inputSchema"] for tool in listed["result"]["tools"]}
        expected_schemas = {
            "neroli_recall": (
                ["viewer", "query"],
                {
                    "viewer", "query", "mode", "limit", "history_limit", "rooms",
                    "with_trajectory", "history_room", "since", "until", "expand",
                },
            ),
            "neroli_search": (
                ["viewer", "query"],
                {
                    "viewer", "query", "mode", "limit", "since", "until",
                    "rooms", "expand", "with_trajectory",
                },
            ),
            "neroli_card": (
                ["viewer", "card_id"],
                {
                    "viewer", "card_id", "include_raw",
                    "include_turns", "raw_context_turns",
                },
            ),
            "neroli_session_context": (
                ["viewer", "card_id"],
                {"viewer", "card_id", "limit", "direction", "expand"},
            ),
            "neroli_wander": (
                ["viewer"],
                {"viewer", "limit", "seed", "expand"},
            ),
            "neroli_recent": (
                ["viewer"],
                {"viewer", "since", "until", "hours", "rooms", "limit", "expand"},
            ),
        }
        self.assertEqual(set(tools), set(expected_schemas))
        for tool_name, (req, props) in expected_schemas.items():
            schema = tools[tool_name]
            self.assertEqual(schema["required"], req, tool_name)
            self.assertEqual(set(schema["properties"]), props, tool_name)
            self.assertFalse(schema["additionalProperties"], tool_name)
            self.assertIn("oneOf", schema["properties"]["viewer"], tool_name)

    def test_output_schema_snapshots_for_all_six_tools(self) -> None:
        recall_out = self.call(
            "neroli_recall",
            {"viewer": "*", "query": "蜈蚣", "with_trajectory": True, "expand": 0},
        )
        self.assertEqual(
            set(recall_out),
            {"query", "viewer", "routes", "card_search", "history_search", "notes", "trajectory"},
        )
        self.assertEqual(
            set(recall_out["card_search"]),
            {
                "query", "mode", "count", "search_mode", "warning",
                "query_terms", "match_counts", "cards", "expanded_cards",
            },
        )
        self.assertEqual(
            set(recall_out["history_search"]),
            {"view", "rooms", "count", "has_more", "contexts"},
        )

        search_out = self.call(
            "neroli_search",
            {"viewer": "den", "query": "礼物", "with_trajectory": True, "expand": 1},
        )
        self.assertEqual(
            set(search_out),
            {
                "query", "mode", "count", "search_mode", "warning",
                "query_terms", "match_counts", "cards", "expanded_cards",
                "trajectory", "notes",
            },
        )

        card_out = self.call(
            "neroli_card",
            {"viewer": "den", "card_id": "den#1", "include_raw": True, "raw_context_turns": 1},
        )
        self.assertEqual(
            set(card_out),
            {
                "card_id", "session_id", "timestamp", "local_time", "room",
                "headline", "share", "private", "tags", "turn_start", "turn_end",
                "source", "truncated_fields", "raw", "raw_truncated", "notes",
            },
        )
        self.assertEqual(
            [item["text"] for item in card_out["raw"]],
            ["家里突然出现一只蜈蚣", "用吸尘器处理了它"],
        )

        ctx_out = self.call("neroli_session_context", {"viewer": "den", "card_id": "den#2"})
        self.assertEqual(
            set(ctx_out),
            {"card_id", "direction", "total_cards", "window_start", "selected_index", "cards", "expanded_cards", "notes"},
        )

        wander_out = self.call("neroli_wander", {"viewer": "den", "limit": 1, "seed": 7})
        self.assertEqual(set(wander_out), {"count", "cards", "expanded_cards", "notes"})

        recent_out = self.call("neroli_recent", {"viewer": "den", "limit": 5})
        self.assertEqual(set(recent_out), {"count", "cards", "expanded_cards", "notes"})

    def test_viewer_variants_unknown_viewer_notes_and_raw_access(self) -> None:
        # List viewer covers both den and loft private fields
        both = self.call("neroli_card", {"viewer": ["den", "loft"], "card_id": "loft#1"})
        self.assertEqual(both["private"], "隐藏的秘密")
        self.assertEqual(both["notes"], [])

        # Unknown / unregistered viewer gets share-only + explicit note
        outsider = self.call("neroli_card", {"viewer": "stranger", "card_id": "loft#1"})
        self.assertEqual(outsider["share"], "公开的梧桐")
        self.assertEqual(outsider["private"], "")
        self.assertTrue(any("不是已注册房间" in n for n in outsider["notes"]))

        hidden = mcp_server.call_tool(
            self.conn, None, "neroli_card", {"viewer": "den", "card_id": "loft#2"}, cfg=self.cfg
        )
        self.assertTrue(hidden["isError"])

        # Cross-room raw request returns raw=None, raw_unavailable, and switch-viewer hint
        cross_raw = self.call(
            "neroli_card",
            {"viewer": "den", "card_id": "loft#1", "include_raw": True, "include_turns": True},
        )
        self.assertIsNone(cross_raw["raw"])
        self.assertIsNone(cross_raw["turns"])
        self.assertIn("switch viewer", cross_raw["raw_unavailable"])
        self.assertTrue(any("当前视角不含该房间原文" in n for n in cross_raw["notes"]))

        # Deprecated include_turns alias still populates both raw and turns for room owner
        with_alias = self.call(
            "neroli_card",
            {"viewer": "loft", "card_id": "loft#1", "include_turns": True},
        )
        self.assertEqual(with_alias["turns"][0]["text"], "loft 原始对话")
        self.assertEqual(with_alias["raw"][0]["text"], "loft 原始对话")

    def test_session_context_cross_room_returns_shared_siblings(self) -> None:
        context = self.call(
            "neroli_session_context",
            {"viewer": "den", "card_id": "den#2", "limit": 5},
        )
        self.assertEqual(
            [item["card_id"] for item in context["cards"]],
            ["den#1", "den#2", "loft#1"],
        )
        loft_expanded = next(c for c in context["expanded_cards"] if c["card_id"] == "loft#1")
        self.assertEqual(loft_expanded["share"], "公开的梧桐")
        self.assertEqual(loft_expanded["private"], "")

    def test_recall_view_policy_ignores_history_room_and_emits_notes(self) -> None:
        own_recall = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "蜈蚣 吸尘器", "expand": 0},
        )
        self.assertEqual(own_recall["history_search"]["count"], 1)
        self.assertIn("吸尘器", own_recall["history_search"]["contexts"][0]["snippet"])
        # Partial view (den only out of den/loft/workshop) includes gentle hint
        self.assertTrue(any("当前视角不含其他房间原文" in n for n in own_recall["notes"]))

        # Full view omits the partial-view note
        full_recall = self.call(
            "neroli_recall",
            {"viewer": "*", "query": "蜈蚣 吸尘器", "expand": 0},
        )
        self.assertEqual(full_recall["notes"], [])

        # Passing deprecated history_room does NOT grant workshop access to den history
        bypass_attempt = self.call(
            "neroli_recall",
            {
                "viewer": "workshop",
                "query": "蜈蚣 吸尘器",
                "history_room": "den",
                "rooms": ["den"],
                "expand": 0,
            },
        )
        self.assertEqual(bypass_attempt["history_search"]["count"], 0)
        self.assertTrue(any("history_room" in n for n in bypass_attempt["notes"]))

    def test_card_search_degrades_to_terms_and_reports_why(self) -> None:
        real_search = mcp_server.retrieval.search

        def fail_combined(conn, view, query, **kwargs):
            if query == "礼物 吸尘器":
                raise sqlite3.OperationalError("simulated FTS grammar failure")
            return real_search(conn, view, query, **kwargs)

        with mock.patch.object(mcp_server.retrieval, "search", side_effect=fail_combined):
            result = self.call(
                "neroli_search",
                {"viewer": "den", "query": "礼物 吸尘器", "expand": 0},
            )
        self.assertEqual(result["search_mode"], "term_fallback")
        self.assertIn("OperationalError", result["warning"])
        self.assertIn("den#1", [item["card_id"] for item in result["cards"]])
        self.assertEqual(result["match_counts"]["term_fallback"], len(result["cards"]))

    def test_wander_seed_and_recent_rooms_and_hours(self) -> None:
        w1 = self.call("neroli_wander", {"viewer": "den", "limit": 2, "seed": 11, "expand": 2})
        w2 = self.call("neroli_wander", {"viewer": "den", "limit": 2, "seed": 11, "expand": 0})
        self.assertEqual([c["card_id"] for c in w1["cards"]], [c["card_id"] for c in w2["cards"]])
        self.assertEqual(len(w1["expanded_cards"]), 2)

        rec = self.call(
            "neroli_recent",
            {
                "viewer": "den",
                "since": "2026-08-01",
                "until": "2026-08-04",
                "rooms": ["loft"],
                "limit": 10,
                "expand": 1,
            },
        )
        self.assertEqual(rec["count"], 1)
        self.assertEqual(rec["cards"][0]["card_id"], "loft#1")

    def test_invalid_arguments_and_time_normalization_and_startup_viewer(self) -> None:
        unknown_arg = mcp_server.call_tool(
            self.conn, "den", "neroli_search", {"viewer": "den", "query": "x", "unexpected": True}
        )
        self.assertTrue(unknown_arg["isError"])
        self.assertIn("unknown arguments", unknown_arg["content"][0]["text"])

        reversed_range = mcp_server.call_tool(
            self.conn,
            None,
            "neroli_search",
            {"viewer": "den", "query": "礼物", "since": "2026-08-04", "until": "2026-08-01"},
        )
        self.assertTrue(reversed_range["isError"])
        self.assertIn("since must not be later", reversed_range["content"][0]["text"])

        tz_norm = self.call(
            "neroli_recent",
            {
                "viewer": "den",
                "since": "2026-08-03T17:00:00+08:00",
                "until": "2026-08-03T19:00:00+08:00",
                "limit": 10,
                "expand": 0,
            },
        )
        self.assertEqual(tz_norm["count"], 3)

        inherited = self.call("neroli_card", {"card_id": "den#1"}, default_viewer="den")
        self.assertEqual(inherited["private"], "只有 den 能看的细节")
        overridden = self.call(
            "neroli_card", {"viewer": "loft", "card_id": "loft#1"}, default_viewer="den"
        )
        self.assertEqual(overridden["private"], "隐藏的秘密")
        missing = mcp_server.call_tool(self.conn, None, "neroli_card", {"card_id": "den#1"})
        self.assertTrue(missing["isError"])
        self.assertIn("viewer must be", missing["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
