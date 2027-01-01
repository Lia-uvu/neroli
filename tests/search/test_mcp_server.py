"""Tests and schema snapshots for the clean 3-tool view-first MCP server."""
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
    ts: str = "2026-08-03T10:00:00Z",
    source: str = "porch",
) -> dict:
    return {
        "card_id": card_id,
        "session_id": session,
        "turns": list(turns),
        "headline": headline,
        "share": share,
        "private": private,
        "timestamp": ts,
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
                share="可以分享的礼物 蜈蚣",
                private="只有 den 能看的细节",
                turns=(1, 2),
                ts="2026-08-03T10:00:00Z",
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
                headline="过程琐事记录",
                share="琐事垫脚石",
                private="后续私密",
                turns=(3, 4),
                ts="2026-08-04T10:00:00Z",
            ),
        )
        db.insert_card(
            writable,
            _card(
                "den#3",
                room="den",
                headline="关键转折点：决定搬家",
                share="搬家与礼物定局",
                private="搬家私密原因",
                turns=(5, 6),
                ts="2026-08-05T10:00:00Z",
            ),
        )
        db.insert_card(
            writable,
            _card(
                "den#4",
                room="den",
                headline="最新收尾进展",
                share="收尾完成",
                private="",
                turns=(7, 8),
                ts="2026-08-06T10:00:00Z",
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
                turns=(9, 10),
                ts="2026-08-03T10:30:00Z",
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
            VALUES ('session', 'loft-message-1', 9, 1, NULL, NULL)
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
                ts="2026-08-07T10:00:00Z",
            ),
        )
        # Cluster hierarchy: c-root (L1) -> c-den (L2 leaf with 4 den cards); c-loft (L1 hidden for den)
        writable.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-root', '生活主干', NULL, 1)"
        )
        writable.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-den', '礼物与搬家', 'c-root', 2)"
        )
        writable.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-loft', 'LoftSecret', NULL, 1)"
        )
        for cid in ("den#1", "den#2", "den#3", "den#4"):
            writable.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'c-den', 'primary')",
                (cid,),
            )
        writable.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('loft#2', 'c-loft', 'primary')"
        )
        # Salience scores: den#3 key (Tier 1), den#2 folded filler (Tier 3), den#1 context (Tier 2), den#4 latest
        writable.executemany(
            "INSERT INTO card_salience (card_id, salience, is_key, pick_round, cluster_size, model) VALUES (?, ?, ?, ?, 4, 'test')",
            [
                ("den#1", -0.5, 0, None),
                ("den#2", -2.5, 0, None),
                ("den#3", 1.8, 1, 1),
                ("den#4", -2.1, 0, None),
            ],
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
    ) -> str | dict:
        result = mcp_server.call_tool(
            self.conn,
            default_viewer,
            name,
            arguments,
            cfg=self.cfg if cfg is None else cfg,
        )
        self.assertNotIn("structuredContent", result)
        if result.get("isError"):
            return result
        return result["content"][0]["text"]

    def test_server_connection_is_query_only(self) -> None:
        with self.assertRaises(sqlite3.OperationalError):
            self.conn.execute("DELETE FROM cards")

    def test_input_schema_snapshots_for_three_tools_and_old_tools_removed(self) -> None:
        listed = mcp_server.dispatch(
            self.conn,
            None,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            cfg=self.cfg,
        )
        tools_by_name = {tool["name"]: tool for tool in listed["result"]["tools"]}
        tools = {name: tool["inputSchema"] for name, tool in tools_by_name.items()}
        expected_schemas = {
            "neroli_recall": (
                ["viewer"],
                {
                    "viewer", "query", "tag", "since", "until", "hours", "cluster_id",
                    "rooms", "mode", "select", "max_lines", "expand", "seed",
                    "include_raw", "include_history", "history_limit",
                },
            ),
            "neroli_card": (
                ["viewer"],
                {
                    "viewer", "card_id", "card_ids", "include_raw", "raw_context_turns",
                    "context_window", "context_direction",
                },
            ),
            "neroli_cluster": (
                ["viewer"],
                {"viewer", "cluster_id", "select", "rooms", "since", "until", "expand"},
            ),
        }
        self.assertEqual(set(tools), set(expected_schemas))
        for tool_name, (req, props) in expected_schemas.items():
            schema = tools[tool_name]
            self.assertEqual(schema["required"], req, tool_name)
            self.assertEqual(set(schema["properties"]), props, tool_name)
            self.assertFalse(schema["additionalProperties"], tool_name)
            self.assertIn("oneOf", schema["properties"]["viewer"], tool_name)
            self.assertNotIn("default", schema["properties"]["viewer"], tool_name)

        # When default_viewer is configured (--viewer), viewer becomes optional with default advertised
        listed_with_default = mcp_server.dispatch(
            self.conn,
            "den",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            cfg=self.cfg,
        )
        for tool in listed_with_default["result"]["tools"]:
            schema = tool["inputSchema"]
            self.assertEqual(schema["required"], [], tool["name"])
            self.assertEqual(schema["properties"]["viewer"]["default"], "den", tool["name"])
            self.assertIn("override", schema["properties"]["viewer"]["description"], tool["name"])

        init_with_default = mcp_server.dispatch(
            self.conn,
            "den",
            {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}},
            cfg=self.cfg,
        )
        self.assertIn("defaults to 'den'", init_with_default["result"]["instructions"])

        self.assertIs(tools["neroli_recall"]["properties"]["include_raw"]["default"], False)
        self.assertIs(tools["neroli_card"]["properties"]["include_raw"]["default"], False)
        for tool_name in ("neroli_recall", "neroli_card"):
            desc = tools_by_name[tool_name]["description"].lower()
            self.assertIn("include_raw", desc, tool_name)
            self.assertIn("long", desc, tool_name)

        recall_desc = tools_by_name["neroli_recall"]["description"]
        self.assertIn("1. Scope", recall_desc)
        self.assertIn("2. Strategy", recall_desc)
        self.assertIn("3. Detail", recall_desc)
        self.assertIn("max_lines", recall_desc)
        self.assertIn("+08:00", recall_desc)
        self.assertIn("missed", recall_desc)
        self.assertIn("+08:00", tools["neroli_recall"]["properties"]["since"]["description"])

        for old_tool in ("neroli_search", "neroli_recent", "neroli_wander", "neroli_session_context"):
            res = mcp_server.call_tool(self.conn, "den", old_tool, {"viewer": "den"})
            self.assertTrue(res["isError"])
            self.assertIn("unknown Neroli tool", res["content"][0]["text"])

    def test_vertical_recall_platter_three_tiers_and_override(self) -> None:
        out = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "礼物", "expand": 1},
        )
        self.assertIsInstance(out, str)
        self.assertIn("📁 [c-den] 4/4卡", out)
        # den#3 is matched + is_key -> expanded ('== den#3 =='), den#2 folded, den#1 & den#4 stay headlines
        self.assertIn("== den#3 ==", out)
        self.assertNotIn("== den#1 ==", out)
        self.assertIn("📄 den#1", out)
        self.assertIn("… 折叠 1 张过程卡（2026-08-04~2026-08-04）", out)
        self.assertIn("★ den#3", out)
        self.assertIn("📄 den#4", out)
        self.assertNotIn("den#2", out)
        self.assertNotIn("── 原文", out)

        # Explicit strong hit overrides Tier 3 folding (searching "琐事" surfaces den#2)
        explicit_hit = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "琐事", "expand": 1},
        )
        self.assertIn("den#2", explicit_hit)

        # select='full' unfolds every card
        full_out = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "礼物", "select": "full", "expand": 1},
        )
        for cid in ("den#1", "den#2", "den#3", "den#4"):
            self.assertIn(cid, full_out)
        self.assertNotIn("折叠", full_out)

    def test_horizontal_browse_and_sample_and_history(self) -> None:
        browse = self.call(
            "neroli_recall",
            {"viewer": "den", "since": "2026-08-01", "until": "2026-08-10", "expand": 2},
        )
        self.assertIn("📁 [c-den] 4/4卡", browse)
        # Key card den#3 is expanded first in horizontal browse, followed by unclustered loft#1!
        self.assertIn("== den#3 ==", browse)
        self.assertIn("== loft#1 ==", browse)
        self.assertLess(browse.index("== den#3 =="), browse.index("== loft#1 =="))

        # Sample mode (replaces wander), deterministic seed & composable time filter
        s2 = self.call(
            "neroli_recall",
            {"viewer": "den", "select": "sample", "since": "2026-08-01", "until": "2026-08-10", "max_lines": 2, "seed": 7, "expand": 0},
        )
        s1 = self.call(
            "neroli_recall",
            {"viewer": "den", "select": "sample", "since": "2026-08-01", "until": "2026-08-10", "max_lines": 2, "seed": 7, "expand": 1},
        )
        first_cards_s1 = [ln.split()[1] for ln in s1.splitlines() if ln.startswith(("★ ", "📄 "))]
        first_cards_s2 = [ln.split()[1] for ln in s2.splitlines() if ln.startswith(("★ ", "📄 "))]
        self.assertEqual(first_cards_s1, first_cards_s2)
        self.assertEqual(sum(1 for ln in s1.splitlines() if ln.startswith("== ")), 1)

        # include_history=True respects viewer policy and emits partial-view note
        hist_den = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "蜈蚣 吸尘器", "include_history": True, "expand": 0},
        )
        self.assertIn("── 原始对话命中（1 条）──", hist_den)
        self.assertIn("吸尘器", hist_den)
        self.assertIn("注：当前视角不含其他房间原文", hist_den)

        hist_blocked = self.call(
            "neroli_recall",
            {"viewer": "workshop", "query": "蜈蚣 吸尘器", "rooms": ["den"], "include_history": True, "expand": 0},
        )
        self.assertNotIn("── 原始对话命中", hist_blocked)

    def test_card_and_cluster_tools_and_privacy(self) -> None:
        # Directory hides c-loft for den viewer
        directory = self.call("neroli_cluster", {"viewer": "den"})
        self.assertIn("📁 [c-root]", directory)
        self.assertNotIn("c-loft", directory)

        # Inspect parent and leaf cluster
        parent = self.call("neroli_cluster", {"viewer": "den", "cluster_id": "c-root"})
        self.assertIn("📁 [c-den]", parent)
        self.assertIn("== den#3 ==", parent)

        hidden_cl = mcp_server.call_tool(
            self.conn, None, "neroli_cluster", {"viewer": "den", "cluster_id": "c-loft"}, cfg=self.cfg
        )
        self.assertTrue(hidden_cl["isError"])

        # neroli_card with raw + siblings + cluster + salience
        card_out = self.call(
            "neroli_card",
            {
                "viewer": "den",
                "card_id": "den#1",
                "include_raw": True,
                "raw_context_turns": 1,
                "context_window": 6,
            },
        )
        self.assertIn("簇: [c-den]", card_out)
        self.assertIn("salience: -0.5", card_out)
        self.assertIn("家里突然出现一只蜈蚣", card_out)
        self.assertIn("用吸尘器处理了它", card_out)
        self.assertIn("── 同对话兄弟卡", card_out)
        self.assertIn("loft#1", card_out)

        # Cross-room raw request returns raw_unavailable message and switch-viewer hint
        cross_raw = self.call(
            "neroli_card",
            {"viewer": "den", "card_id": "loft#1", "include_raw": True},
        )
        self.assertIn("原文仅同房间可见", cross_raw)
        self.assertIn("switch viewer", cross_raw)
        self.assertIn("注：当前视角不含该房间原文", cross_raw)

    def test_query_degrades_on_operational_error_and_validates_inputs(self) -> None:
        real_search = mcp_server.retrieval.search

        def fail_combined(conn, view, query, **kwargs):
            if query == "礼物 吸尘器":
                raise sqlite3.OperationalError("simulated FTS grammar failure")
            return real_search(conn, view, query, **kwargs)

        with mock.patch.object(mcp_server.retrieval, "search", side_effect=fail_combined):
            res = self.call(
                "neroli_recall",
                {"viewer": "den", "query": "礼物 吸尘器", "expand": 1},
            )
        self.assertIn("⚠ Card query degraded after OperationalError", res)
        self.assertIn("den#1", res)

        bad_arg = mcp_server.call_tool(
            self.conn, "den", "neroli_recall", {"viewer": "den", "unexpected": True}
        )
        self.assertTrue(bad_arg["isError"])
        self.assertIn("unknown arguments", bad_arg["content"][0]["text"])

        reversed_range = mcp_server.call_tool(
            self.conn,
            None,
            "neroli_recall",
            {"viewer": "den", "since": "2026-08-04", "until": "2026-08-01"},
        )
        self.assertTrue(reversed_range["isError"])

        tz_norm = self.call(
            "neroli_recall",
            {
                "viewer": "den",
                "since": "2026-08-03T17:00:00+08:00",
                "until": "2026-08-03T19:00:00+08:00",
            },
        )
        self.assertIn("den#1", tz_norm)
        self.assertIn("loft#1", tz_norm)
        self.assertNotIn("den#2", tz_norm)

        with mock.patch("timefmt.load_settings", return_value={"timezone": "Asia/Shanghai"}):
            mixed_range = mcp_server.call_tool(
                self.conn,
                None,
                "neroli_recall",
                {
                    "viewer": "den",
                    "since": "2026-08-03",
                    "until": "2026-08-03T01:00:00+08:00",
                },
            )
            self.assertFalse(mixed_range.get("isError"))

            naive_time = mcp_server.call_tool(
                self.conn,
                None,
                "neroli_recall",
                {"viewer": "den", "since": "2026-08-03T01:00:00"},
            )
            self.assertTrue(naive_time["isError"])

        inherited = self.call("neroli_card", {"card_id": "den#1"}, default_viewer="den")
        self.assertIn("只有 den 能看的细节", inherited)

    def test_recall_optional_include_raw_owned_cross_room_and_validation(self) -> None:
        owned = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "蜈蚣", "expand": 1, "include_raw": True},
        )
        self.assertIn("== den#1 ==", owned)
        self.assertIn("── 原文（1 条）──", owned)
        self.assertIn("用吸尘器处理了它", owned)

        cross = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "梧桐", "expand": 1, "include_raw": True},
        )
        self.assertIn("== loft#1 ==", cross)
        self.assertIn("原文仅同房间可见", cross)
        self.assertIn("switch viewer", cross)
        self.assertIn("注：当前视角不含该房间原文", cross)

        bad_raw = mcp_server.call_tool(
            self.conn,
            "den",
            "neroli_recall",
            {"viewer": "den", "query": "蜈蚣", "include_raw": "yes"},
        )
        self.assertTrue(bad_raw["isError"])
        self.assertIn("include_raw must be a boolean", bad_raw["content"][0]["text"])

    def test_mcp_logs_card_access_for_expanded_and_read_cards(self) -> None:
        with mock.patch.dict("os.environ", {"RECALL_NO_LOG": "0"}, clear=False):
            self.call("neroli_recall", {"viewer": "den", "query": "礼物", "expand": 2})
            self.call("neroli_card", {"viewer": "den", "card_id": "den#4"})
            self.call("neroli_cluster", {"viewer": "den", "cluster_id": "c-den", "expand": 1})

        logged = [
            (r[0], r[1], r[2])
            for r in self.conn.execute(
                "SELECT card_id, viewer, source FROM card_access ORDER BY rowid"
            ).fetchall()
        ]
        # recall expand=2 (den#3, den#1) + card (den#4) + cluster expand=1 (den#3)
        self.assertEqual(
            logged,
            [
                ("den#3", "den", "search"),
                ("den#1", "den", "search"),
                ("den#4", "den", "search"),
                ("den#3", "den", "search"),
            ],
        )
        # Main MCP connection must still be query-only.
        with self.assertRaises(sqlite3.OperationalError):
            self.conn.execute("DELETE FROM card_access")

    def test_mcp_dynamic_branch_selection_does_not_force_top3(self) -> None:
        writable = db.connect(self.path)
        writable.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-noise', '杂项分支', 'c-root', 2)"
        )
        db.insert_card(
            writable,
            _card(
                "den#5",
                room="den",
                headline="另一个杂项",
                share="偶尔提到礼物但只是顺便",
                ts="2026-08-08T10:00:00Z",
            ),
        )
        writable.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('den#5', 'c-noise', 'primary')"
        )
        # Boost c-den dominance with extra exact match so c-noise stays below 0.65 * top1
        db.insert_card(
            writable,
            _card(
                "den#6",
                room="den",
                headline="礼物的最终确认",
                share="认真确认礼物细节",
                ts="2026-08-09T10:00:00Z",
            ),
        )
        writable.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('den#6', 'c-den', 'primary')"
        )
        writable.commit()
        writable.close()

        out = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "礼物", "expand": 2},
        )
        self.assertIn("📁 [c-den]", out)
        # c-noise is NOT promoted as a full timeline branch when c-den clearly dominates
        self.assertNotIn("📁 [c-noise] 1/1卡", out)
        # Expand budget (2) concentrates on c-den cards instead of wasting on c-noise
        self.assertNotIn("== den#5 ==", out)
        self.assertIn("== den#3 ==", out)

    def test_cluster_id_defaults_to_full_headlines_while_platter_opt_in_folds(self) -> None:
        # neroli_recall with cluster_id unfolds all headlines (including den#2) by default
        recall_dir = self.call(
            "neroli_recall",
            {"viewer": "den", "cluster_id": "c-den", "expand": 1},
        )
        self.assertIn("den#2", recall_dir)
        self.assertNotIn("折叠", recall_dir)
        self.assertEqual(sum(1 for ln in recall_dir.splitlines() if ln.startswith("== ")), 1)

        # Explicit select='platter' still folds den#2
        recall_platter = self.call(
            "neroli_recall",
            {"viewer": "den", "cluster_id": "c-den", "select": "platter", "expand": 1},
        )
        self.assertNotIn("den#2", recall_platter)
        self.assertIn("折叠", recall_platter)

        # neroli_cluster with cluster_id also unfolds all headlines by default
        cluster_dir = self.call(
            "neroli_cluster",
            {"viewer": "den", "cluster_id": "c-den", "expand": 1},
        )
        self.assertIn("den#2", cluster_dir)
        self.assertNotIn("折叠", cluster_dir)

        cluster_platter = self.call(
            "neroli_cluster",
            {"viewer": "den", "cluster_id": "c-den", "select": "platter", "expand": 1},
        )
        self.assertNotIn("den#2", cluster_platter)
        self.assertIn("折叠", cluster_platter)

    def test_other_branches_include_top_matching_headline_preview(self) -> None:
        writable = db.connect(self.path)
        writable.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-side', '零碎礼物', 'c-root', 2)"
        )
        db.insert_card(
            writable,
            _card(
                "den#7",
                room="den",
                headline="顺手挑了条围巾当礼物",
                share="路过买了礼物围巾",
                ts="2026-08-08T10:00:00Z",
            ),
        )
        writable.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('den#7', 'c-side', 'primary')"
        )
        # Boost c-den so c-side sits in runner-up range (0.35 <= ratio < 0.65)
        db.insert_card(
            writable,
            _card(
                "den#8",
                room="den",
                headline="礼物的第二轮确认",
                share="再次确认礼物清单",
                ts="2026-08-09T10:00:00Z",
            ),
        )
        writable.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('den#8', 'c-den', 'primary')"
        )
        writable.commit()
        writable.close()

        out = self.call(
            "neroli_recall",
            {"viewer": "den", "query": "礼物", "expand": 1},
        )
        self.assertIn("── 其他相关枝条 ──", out)
        self.assertIn("📁 [c-side] (1卡命中)", out)
        self.assertIn("↳ den#7", out)
        self.assertIn("顺手挑了条围巾当礼物", out)
        self.assertNotIn("== den#7 ==", out)

    def test_neroli_card_batch_card_ids_and_validation(self) -> None:
        with mock.patch.dict("os.environ", {"RECALL_NO_LOG": "0"}, clear=False):
            batch = self.call(
                "neroli_card",
                {"viewer": "den", "card_ids": ["den#1", "den#3", "den#1"]},
            )
        self.assertIn("== den#1 ==", batch)
        self.assertIn("== den#3 ==", batch)
        self.assertEqual(batch.count("== den#1 =="), 1)
        self.assertIn("簇: [c-den]", batch)

        logged = [
            r[0]
            for r in self.conn.execute(
                "SELECT card_id FROM card_access ORDER BY rowid"
            ).fetchall()
        ]
        self.assertEqual(logged, ["den#1", "den#3"])

        # Partial visibility returns visible cards and redacts hidden ones
        partial = self.call(
            "neroli_card",
            {"viewer": "den", "card_ids": ["den#1", "loft#2"]},
        )
        self.assertIn("== den#1 ==", partial)
        self.assertIn("== loft#2 ==", partial)
        self.assertIn("卡片不存在或当前视角不可见", partial)
        self.assertNotIn("绝对秘密", partial)

        # Validation errors
        for bad_args in (
            {"viewer": "den"},
            {"viewer": "den", "card_id": "den#1", "card_ids": ["den#3"]},
            {"viewer": "den", "card_ids": []},
            {"viewer": "den", "card_ids": [f"den#{i}" for i in range(13)]},
            {"viewer": "den", "card_ids": ["loft#2"]},
        ):
            res = mcp_server.call_tool(self.conn, "den", "neroli_card", bad_args, cfg=self.cfg)
            self.assertTrue(res["isError"], bad_args)

    def test_default_viewer_omitted_null_and_override(self) -> None:
        # Omitted viewer falls back to default_viewer
        omitted = self.call(
            "neroli_card",
            {"card_id": "den#1"},
            default_viewer="den",
        )
        self.assertIsInstance(omitted, str)
        self.assertIn("只有 den 能看的细节", omitted)

        # Explicit null viewer also falls back to default_viewer
        null_viewer = self.call(
            "neroli_card",
            {"viewer": None, "card_id": "den#1"},
            default_viewer="den",
        )
        self.assertIsInstance(null_viewer, str)
        self.assertIn("只有 den 能看的细节", null_viewer)

        # Hidden card stays invisible under default_viewer
        hidden = self.call(
            "neroli_card",
            {"card_id": "loft#2"},
            default_viewer="den",
        )
        self.assertIsInstance(hidden, dict)
        self.assertTrue(hidden["isError"])

        # Explicit viewer overrides default_viewer
        overridden = self.call(
            "neroli_card",
            {"viewer": "loft", "card_id": "loft#2"},
            default_viewer="den",
        )
        self.assertIsInstance(overridden, str)
        self.assertIn("绝对秘密", overridden)

        # Empty string viewer still fails validation rather than falling back silently
        empty_err = self.call(
            "neroli_card",
            {"viewer": "", "card_id": "den#1"},
            default_viewer="den",
        )
        self.assertIsInstance(empty_err, dict)
        self.assertTrue(empty_err["isError"])

        # Without default_viewer, omitting viewer fails
        missing_err = self.call(
            "neroli_card",
            {"card_id": "den#1"},
            default_viewer=None,
        )
        self.assertIsInstance(missing_err, dict)
        self.assertTrue(missing_err["isError"])

    def test_neroli_recall_tag_timeline_and_privacy(self) -> None:
        wconn = db.connect(self.path)
        try:
            wconn.execute("INSERT INTO card_tags (card_id, tag) VALUES ('den#1', '明年二月')")
            wconn.execute("INSERT INTO card_tags (card_id, tag) VALUES ('loft#1', '二月倒计时')")
            wconn.execute("INSERT INTO card_tags (card_id, tag) VALUES ('loft#2', '二月倒计时')")
            wconn.execute("INSERT INTO entities (entity_id, canonical_name) VALUES (99, '明年二月')")
            wconn.execute("INSERT INTO tag_entity_map (tag, entity_id) VALUES ('明年二月', 99)")
            wconn.execute("INSERT INTO tag_entity_map (tag, entity_id) VALUES ('二月倒计时', 99)")
            wconn.commit()
        finally:
            wconn.close()

        out_den = self.call("neroli_recall", {"viewer": "den", "tag": "二月倒计时", "expand": 0})
        self.assertIsInstance(out_den, str)
        self.assertIn("🏷 [二月倒计时]", out_den)
        self.assertIn("den#1", out_den)
        self.assertIn("loft#1", out_den)
        self.assertNotIn("loft#2", out_den)


if __name__ == "__main__":
    unittest.main()
