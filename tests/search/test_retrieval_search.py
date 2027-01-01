"""View-first regression tests for ``src/retrieval.py``."""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import retrieval  # noqa: E402
from memory_types import Message  # noqa: E402
from policy import View, parse_view  # noqa: E402


def _tmp_conn():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    return db.connect(Path(tmp.name)), Path(tmp.name)


def _card(
    card_id,
    headline="",
    share="",
    private="",
    room="roomA",
    ts="2026-07-01T12:00:00+00:00",
    session="s1",
    turns=(1, 2),
    tags=(),
    source="claude-code",
):
    return {
        "card_id": card_id,
        "session_id": session,
        "turns": list(turns),
        "headline": headline,
        "share": share,
        "private": private,
        "timestamp": ts,
        "room": room,
        "tags": list(tags),
        "source": source,
    }


class QueryExprTest(unittest.TestCase):
    def test_compound_word_expands_to_subwords(self):
        exprs, flat = db._jieba_query_exprs("生日礼物")
        self.assertEqual(len(exprs), 1)
        for tok in ('"生日礼物"', '"生日"', '"礼物"'):
            self.assertIn(tok, exprs[0])
        self.assertGreater(len(flat), 1)

    def test_punctuation_only_dropped(self):
        exprs, flat = db._jieba_query_exprs("，。！？")
        self.assertEqual(exprs, [])
        self.assertEqual(flat, [])


class SearchAndPolicyTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _tmp_conn()
        self.view_a = parse_view("roomA")
        self.view_b = parse_view("roomB")
        db.insert_card(
            self.conn,
            _card("a#1", headline="朋友的生日", share="我们聊了生日和礼物怎么挑", turns=(1, 2)),
        )
        db.insert_card(
            self.conn,
            _card("a#2", headline="下午的采购", share="挑了一个礼物", turns=(3, 4)),
        )
        db.insert_card(
            self.conn,
            _card("a#3", headline="失眠的一晚", share="翻来覆去睡不着", session="s2", tags=("爷爷生日",)),
        )
        db.insert_card(
            self.conn,
            _card("b#1", headline="别房的私事", private="秘密计划", share="", room="roomB", session="s3"),
        )
        db.insert_card(
            self.conn,
            _card(
                "b#2",
                headline="别房的日常",
                share="有 share 的卡",
                private="梧桐树下的约定",
                room="roomB",
                session="s3",
                turns=(5, 6),
            ),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.path.unlink(missing_ok=True)

    def test_public_functions_reject_non_view_or_none(self):
        for bad_view in (None, "roomA", ["roomA"]):
            with self.assertRaises(TypeError):
                retrieval.search(self.conn, bad_view, "礼物")  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                retrieval.card(self.conn, bad_view, "a#1")  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                retrieval.card_siblings(self.conn, bad_view, "a#1")  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                retrieval.communities(self.conn, bad_view)  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                retrieval.trajectory(self.conn, bad_view, ["a#1"])  # type: ignore[arg-type]

    def test_and_hits_rank_before_or_fill(self):
        hits = retrieval.search(self.conn, self.view_a, "生日礼物")
        ids = [h.card_id for h in hits]
        self.assertEqual(ids[0], "a#1")
        self.assertIn("a#2", ids)

    def test_multiword_query_survives_compound_or_expansion(self):
        db.insert_card(
            self.conn,
            _card("a#4", headline="尘盒里的蜈蚣", share="用吸尘器处理了", turns=(5, 6)),
        )
        self.conn.commit()
        hits = retrieval.search(self.conn, self.view_a, "蜈蚣 吸尘器")
        self.assertEqual(hits[0].card_id, "a#4")

    def test_body_hit_carries_snippet_reason(self):
        hits = retrieval.search(self.conn, self.view_a, "礼物")
        h = next(x for x in hits if x.card_id == "a#1")
        self.assertIn("礼物", h.why)

    def test_tag_hit_labeled_with_tag(self):
        hits = retrieval.search(self.conn, self.view_a, "生日礼物")
        why = {h.card_id: h.why for h in hits}
        self.assertIn("a#3", why)
        self.assertTrue(why["a#3"].startswith("tag:"), why["a#3"])
        self.assertIn("爷爷生日", why["a#3"])

    def test_private_not_matched_cross_room(self):
        self.assertNotIn("b#2", [h.card_id for h in retrieval.search(self.conn, self.view_a, "梧桐")])
        self.assertIn("b#2", [h.card_id for h in retrieval.search(self.conn, self.view_b, "梧桐")])
        self.assertNotIn("b#1", [h.card_id for h in retrieval.search(self.conn, self.view_a, "秘密")])

    def test_rooms_filter_narrows_without_widening_visibility(self):
        hits = retrieval.search(
            self.conn, self.view_a, "日常", rooms=["roomB"]
        )
        self.assertEqual([h.card_id for h in hits], ["b#2"])
        detail = retrieval.card(self.conn, self.view_a, "b#2")
        self.assertIsNotNone(detail)
        self.assertEqual(detail.private, "")
        # Shareless roomB card stays hidden even when explicitly filtered by rooms=["roomB"]
        self.assertEqual(
            retrieval.search(self.conn, self.view_a, "秘密", rooms=["roomB"]),
            [],
        )

    def test_cli_time_filters_by_room_and_rooms_without_widening_visibility(self):
        out_a = io.StringIO()
        with mock.patch("sys.stdout", out_a):
            retrieval._main(
                [
                    "--db",
                    str(self.path),
                    "--viewer",
                    "roomA",
                    "--readonly",
                    "--time",
                    "2026-07-01",
                    "2026-07-01",
                    "--room",
                    "roomA",
                ]
            )
        text_a = out_a.getvalue()
        self.assertIn("a#1", text_a)
        self.assertIn("a#2", text_a)
        self.assertIn("a#3", text_a)
        self.assertNotIn("b#1", text_a)
        self.assertNotIn("b#2", text_a)

        out_b = io.StringIO()
        with mock.patch("sys.stdout", out_b):
            retrieval._main(
                [
                    "--db",
                    str(self.path),
                    "--viewer",
                    "roomA",
                    "--readonly",
                    "--time",
                    "2026-07-01",
                    "2026-07-01",
                    "--room",
                    "roomB",
                ]
            )
        text_b = out_b.getvalue()
        self.assertIn("b#2", text_b)
        self.assertNotIn("b#1", text_b)
        self.assertNotIn("a#1", text_b)

        out_both = io.StringIO()
        with mock.patch("sys.stdout", out_both):
            retrieval._main(
                [
                    "--db",
                    str(self.path),
                    "--viewer",
                    "roomA",
                    "--readonly",
                    "--time",
                    "2026-07-01",
                    "2026-07-01",
                    "--rooms",
                    "roomA,roomB",
                ]
            )
        text_both = out_both.getvalue()
        self.assertIn("a#1", text_both)
        self.assertIn("b#2", text_both)
        self.assertNotIn("b#1", text_both)

    def test_cli_and_timeline_normalize_offset_and_local_date_bounds(self):
        # 2026-12-31 01:00+08:00 == 2026-12-30T17:00:00Z (local midnight boundary)
        db.insert_card(
            self.conn,
            _card("tz#early", room="roomA", headline="凌晨一点本地卡", ts="2026-12-30T17:00:00Z"),
        )
        # 2026-12-31 14:13+08:00 == 2026-12-31T06:13:00Z (inside 12:00..19:00+08:00)
        db.insert_card(
            self.conn,
            _card("tz#mid", room="roomA", headline="下午两点本地卡", ts="2026-12-31T06:13:00Z"),
        )
        # 2026-12-31 20:07+08:00 == 2026-12-31T12:07:00Z (outside 12:00..19:00+08:00)
        db.insert_card(
            self.conn,
            _card("tz#late", room="roomA", headline="晚上八点本地卡", ts="2026-12-31T12:07:00Z"),
        )
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) "
            "VALUES ('c-tz', '时区', NULL, 1)"
        )
        for cid in ("tz#early", "tz#mid", "tz#late"):
            self.conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'c-tz', 'primary')",
                (cid,),
            )
        self.conn.commit()

        with mock.patch("timefmt.load_settings", return_value={"timezone": "Asia/Shanghai"}):
            out_offset = io.StringIO()
            with mock.patch("sys.stdout", out_offset):
                retrieval._main(
                    [
                        "--db",
                        str(self.path),
                        "--viewer",
                        "roomA",
                        "--readonly",
                        "--time",
                        "2026-12-31T12:00:00+08:00",
                        "2026-12-31T19:00:00+08:00",
                        "--room",
                        "roomA",
                    ]
                )
            text_offset = out_offset.getvalue()
            self.assertIn("tz#mid", text_offset)
            self.assertNotIn("tz#early", text_offset)
            self.assertNotIn("tz#late", text_offset)

            out_day = io.StringIO()
            with mock.patch("sys.stdout", out_day):
                retrieval._main(
                    [
                        "--db",
                        str(self.path),
                        "--viewer",
                        "roomA",
                        "--readonly",
                        "--time",
                        "2026-12-31",
                        "2026-12-31",
                        "--room",
                        "roomA",
                    ]
                )
            text_day = out_day.getvalue()
            self.assertIn("tz#early", text_day)
            self.assertIn("tz#mid", text_day)
            self.assertIn("tz#late", text_day)

            tl_hits = retrieval.timeline(
                self.conn,
                self.view_a,
                "c-tz",
                since="2026-12-31T12:00:00+08:00",
                until="2026-12-31T19:00:00+08:00",
            )
            self.assertEqual([h.card_id for h in tl_hits], ["tz#mid"])


class TrajectoryAndCommunitiesTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _tmp_conn()

    def tearDown(self):
        self.conn.close()
        self.path.unlink(missing_ok=True)

    def add_node(self, node_id, parent_node_id=None, *, source="porch", room="roomA", text="node"):
        self.conn.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, parent_node_id,
             occurred_at, kind, source_type, role, text, message_json)
            VALUES (?, ?, ?, ?, ?, '2026-07-01T00:00:00Z', 'message', 'message', 'user', ?, '{}')
            """,
            (node_id, source, room, node_id, parent_node_id, text),
        )

    def add_tree_card(self, card_id, session_id, node_ids, headline, *, turns=(1, 1), source="porch", room="roomA", share=None):
        db.insert_card(
            self.conn,
            _card(
                card_id,
                headline=headline,
                share=headline if share is None else share,
                private=f"priv-{card_id}",
                room=room,
                session=session_id,
                turns=turns,
                source=source,
            ),
        )
        for pos, nid in enumerate(node_ids, start=1):
            self.conn.execute(
                "INSERT INTO card_nodes (card_id, node_id, position) VALUES (?, ?, ?)",
                (card_id, nid, pos),
            )

    def test_unified_pool_trajectory_ignores_card_branches_and_handles_all_sources(self):
        # Root -> child_short (hit), Root -> child_long (also separate off-hit sibling), Separate root
        self.add_node("root-a", None, source="claude-code", text="root secret text")
        self.add_node("short-a", "root-a", source="porch", text="needle short text")
        self.add_node("sibling-a", "root-a", source="claude-code", text="off path text")
        self.add_node("root-b", None, source="legacy", text="other root text")

        self.add_tree_card("a#root", "s-a", ["root-a"], "needle root", turns=(1, 1), source="claude-code")
        self.add_tree_card("a#short", "s-short", ["short-a"], "needle short", turns=(2, 2), source="porch")
        self.add_tree_card("a#off", "s-off", ["sibling-a"], "off branch", turns=(2, 2), source="claude-code")
        self.add_tree_card("b#1", "s-b", ["root-b"], "needle legacy", turns=(1, 1), source="legacy")
        self.conn.commit()

        hits = retrieval.search(self.conn, parse_view("roomA"), "needle")
        traj = retrieval.trajectory(
            self.conn, parse_view("roomA"), [h.card_id for h in hits]
        )
        self.assertIsNotNone(traj)
        self.assertEqual(traj.root_node_id, "root-a")
        self.assertEqual(traj.tree_hit_count, 2)
        self.assertEqual([c.card_id for c in traj.cards], ["a#root", "a#short"])
        self.assertEqual([n.node_id for n in traj.nodes], ["root-a", "short-a"])
        self.assertEqual(traj.nodes[0].text, "root secret text")

        # Non-owning viewer still gets R1 trajectory cards but private and node text stay redacted
        other_traj = retrieval.trajectory(
            self.conn, parse_view("roomB"), [h.card_id for h in hits]
        )
        self.assertIsNotNone(other_traj)
        self.assertEqual([c.private for c in other_traj.cards], ["", ""])
        self.assertEqual([n.text for n in other_traj.nodes], ["", ""])

    def test_legacy_hit_without_node_membership_returns_none(self):
        db.insert_card(self.conn, _card("legacy#1", headline="needle", share="needle", source="legacy"))
        self.conn.commit()
        hits = retrieval.search(self.conn, parse_view("roomA"), "needle")
        self.assertIsNone(
            retrieval.trajectory(self.conn, parse_view("roomA"), [h.card_id for h in hits])
        )

    def test_communities_filter_counts_and_hide_zero_visible_clusters(self):
        self.add_node("n1")
        self.add_tree_card("a#1", "s1", ["n1"], "roomA card", room="roomA", share="")
        db.insert_card(
            self.conn,
            _card("b#priv", headline="roomB secret", share="", private="hidden", room="roomB", session="s2"),
        )
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('cA', 'Alpha', NULL, 1)"
        )
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('cB', 'Beta', NULL, 1)"
        )
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('a#1', 'cA', 'primary')")
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('b#priv', 'cB', 'primary')")
        self.conn.commit()

        vis_a = retrieval.communities(self.conn, parse_view("roomA"))
        self.assertEqual([c.cluster_id for c in vis_a], ["cA"])
        vis_all = retrieval.communities(self.conn, View.ALL)
        self.assertEqual({c.cluster_id for c in vis_all}, {"cA", "cB"})

    def test_cli_requires_viewer_and_removes_branch_flag(self):
        self.add_node("node-a")
        self.add_node("node-child", "node-a")
        self.add_tree_card("a#1", "tree-a", ["node-a"], "opening context", turns=(1, 1))
        self.add_tree_card("a#2", "tree-a", ["node-child"], "needle hit", turns=(2, 2))
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-tree', 'Needle Branch', NULL, 1)"
        )
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('a#1', 'c-tree', 'primary')")
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('a#2', 'c-tree', 'primary')")
        self.conn.commit()

        # Inside a registered room directory, cwd longest-prefix inference supplies --viewer
        import config
        with tempfile.TemporaryDirectory() as tmp_root:
            base = Path(tmp_root)
            outer_dir = base / "yard"
            inner_dir = outer_dir / "sub"
            nested_cwd = inner_dir / "notes"
            nested_cwd.mkdir(parents=True)
            cfg = config.from_dicts(
                {
                    "rooms": [
                        {"name": "outer", "dir": str(outer_dir)},
                        {"name": "roomA", "dir": str(inner_dir)},
                    ]
                },
                base_dir=base,
            )
            with mock.patch("config.load", return_value=cfg), \
                 mock.patch.dict("os.environ", {"NEROLI_VIEWER": ""}, clear=False), \
                 mock.patch.object(retrieval.Path, "cwd", return_value=nested_cwd):
                self.assertEqual(retrieval._infer_viewer_from_cwd(), "roomA")
                self.assertIsNone(retrieval._infer_viewer_from_cwd(base))
                cwd_out = io.StringIO()
                with mock.patch("sys.stdout", cwd_out):
                    retrieval._main(
                        ["--db", str(self.path), "--readonly", "needle", "--expand", "1"]
                    )
                self.assertIn("a#2", cwd_out.getvalue())

        # --branch CLI flag was removed in favor of dynamic cluster platters
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                retrieval._main(
                    ["--db", str(self.path), "--viewer", "roomA", "--readonly", "needle", "--branch"]
                )

        # CLI --cluster renders cluster platter + expanded card and respects --readonly
        cl_out = io.StringIO()
        with mock.patch("sys.stdout", cl_out):
            retrieval._main(
                ["--db", str(self.path), "--viewer", "roomA", "--readonly", "--cluster", "c-tree", "--expand", "1"]
            )
        self.assertIn("📁 [c-tree] 2卡", cl_out.getvalue())
        self.assertIn("== a#1 ==", cl_out.getvalue())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM card_access").fetchone()[0], 0)

        # Omitting --viewer / NEROLI_VIEWER outside registered rooms defaults to share-only with a notice
        self.add_tree_card("a#priv", "tree-priv", ["node-a"], "needle priv", share="", turns=(3, 3))
        self.conn.commit()
        with tempfile.TemporaryDirectory() as non_room_dir, \
             mock.patch.dict("os.environ", {"NEROLI_VIEWER": ""}, clear=False), \
             mock.patch.object(retrieval.Path, "cwd", return_value=Path(non_room_dir)):
            share_out = io.StringIO()
            share_err = io.StringIO()
            with mock.patch("sys.stdout", share_out), mock.patch("sys.stderr", share_err):
                retrieval._main(["--db", str(self.path), "--readonly", "needle", "--expand", "1"])
            self.assertIn("仅看各房 share", share_err.getvalue())
            self.assertIn("a#2", share_out.getvalue())
            self.assertNotIn("a#priv", share_out.getvalue())
            self.assertNotIn("priv-a#2", share_out.getvalue())

    def test_stopwords_filtered_dynamic_branch_and_cli_mcp_parity(self):
        import mcp_server

        self.add_node("n-m1")
        self.add_node("n-m2", "n-m1")
        self.add_node("n-m3", "n-m1")
        self.add_node("n-m4", "n-m1")
        self.add_node("n-s1")
        self.add_tree_card("m#1", "sm", ["n-m1"], "开场背景", share="今天去医院挂号", turns=(1, 1))
        self.add_tree_card("m#2", "sm", ["n-m2"], "无关琐事", share="上次顺便买了水", turns=(2, 2))
        self.add_tree_card("m#3", "sm", ["n-m3"], "关键诊断", share="医院检查抽血结果很关键", turns=(3, 3))
        self.add_tree_card("m#4", "sm", ["n-m4"], "后续跟进", share="回家休息观察", turns=(4, 4))
        self.add_tree_card("s#1", "ss", ["n-s1"], "随口一提", share="上次聊到别的计划", turns=(1, 1))
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-main', '医院检查', NULL, 1)"
        )
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-side', '零碎杂项', NULL, 1)"
        )
        for cid in ("m#1", "m#2", "m#3", "m#4"):
            self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'c-main', 'primary')", (cid,))
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('s#1', 'c-side', 'primary')")
        self.conn.executemany(
            "INSERT INTO card_salience (card_id, salience, is_key, pick_round, cluster_size, model) VALUES (?, ?, ?, ?, 4, 'test')",
            [
                ("m#1", -0.4, 0, None),
                ("m#2", -2.5, 0, None),
                ("m#3", 2.0, 1, 1),
                ("m#4", -2.0, 0, None),
            ],
        )
        self.conn.commit()

        # Stopwords ("上次", "怎么", "的") must not surface unrelated c-side, and weak/non-matching m#2 stays folded
        cli_buf = io.StringIO()
        with mock.patch("sys.stdout", cli_buf):
            retrieval._main(
                ["--db", str(self.path), "--viewer", "roomA", "--readonly", "上次 怎么 去 医院 的", "--expand", "2"]
            )
        cli_text = cli_buf.getvalue()
        self.assertIn("📁 [c-main]", cli_text)
        self.assertNotIn("📁 [c-side]", cli_text)
        self.assertIn("… 折叠 1 张过程卡", cli_text)
        self.assertNotIn("m#2", cli_text)
        self.assertIn("== m#3 ==", cli_text)
        self.assertIn("== m#1 ==", cli_text)

        # CLI and MCP return the exact same text
        mcp_res = mcp_server.call_tool(
            self.conn,
            "roomA",
            "neroli_recall",
            {"viewer": "roomA", "query": "上次 怎么 去 医院 的", "expand": 2},
        )
        self.assertEqual(mcp_res["content"][0]["text"], cli_text.rstrip("\n"))


class CardRawAndSiblingsTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _tmp_conn()
        # Session A with conversation_nodes + card_nodes for R1..R3
        for idx in (1, 2, 3):
            parent = f"n-{idx - 1}" if idx > 1 else None
            self.conn.execute(
                """
                INSERT INTO conversation_nodes
                (node_id, source, room, native_node_id, parent_node_id,
                 occurred_at, kind, source_type, role, text, message_json)
                VALUES (?, 'porch', 'roomA', ?, ?, ?, 'message', 'message', 'user', ?, '{}')
                """,
                (f"n-{idx}", f"n-{idx}", parent, f"2026-07-01T00:0{idx}:00Z", f"node text {idx}"),
            )
        db.insert_card(self.conn, _card("a#0", headline="开场", turns=(0, 0)))
        db.insert_card(self.conn, _card("a#1", headline="前半场", share="public share", turns=(1, 2)))
        db.insert_card(self.conn, _card("a#2", headline="后半场", turns=(3, 4)))
        self.conn.execute("INSERT INTO card_nodes (card_id, node_id, position) VALUES ('a#1', 'n-2', 1)")
        db.insert_card(
            self.conn,
            _card("b#1", headline="他房无share", share="", room="roomB", session="s3", turns=(1, 2)),
        )
        db.insert_card(
            self.conn,
            _card("b#2", headline="他房有share", share="s", room="roomB", session="s3", turns=(3, 4)),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.path.unlink(missing_ok=True)

    def test_raw_nodes_and_context_turns_and_cross_room_denial(self):
        view_a = parse_view("roomA")
        view_b = parse_view("roomB")
        d = retrieval.card(self.conn, view_a, "a#1", include_raw=True, raw_context_turns=1)
        self.assertIsNotNone(d)
        self.assertEqual([r.text for r in d.raw], ["node text 1", "node text 2", "node text 3"])

        # Cross-room requester sees share but raw is None with raw_unavailable hint
        cross = retrieval.card(self.conn, view_b, "a#1", include_raw=True)
        self.assertIsNotNone(cross)
        self.assertIsNone(cross.raw)
        self.assertIn("switch viewer", cross.raw_unavailable)

    def test_turn_order_and_before_limits_and_cross_room_siblings(self):
        view_a = parse_view("roomA")
        sibs = retrieval.card_siblings(self.conn, view_a, "a#2", direction="around", limit=None)
        self.assertEqual([s.card_id for s in sibs], ["a#0", "a#1", "a#2"])

        latest = retrieval.card_siblings(self.conn, view_a, "a#2", direction="before", limit=1)
        self.assertEqual([s.card_id for s in latest], ["a#1"])
        all_prev = retrieval.card_siblings(self.conn, view_a, "a#2", direction="before", limit=None)
        self.assertEqual([s.card_id for s in all_prev], ["a#0", "a#1"])

        with self.assertRaises(ValueError):
            retrieval.card_siblings(self.conn, view_a, "a#2", direction="before", limit=0)

        cross_sibs = retrieval.card_siblings(self.conn, view_a, "b#2", direction="around")
        self.assertEqual([s.card_id for s in cross_sibs], ["b#2"])
        self.assertIsNone(retrieval.card_siblings(self.conn, view_a, "b#1"))

    def test_card_before_expand_logs_access_unless_readonly(self):
        stdout = io.StringIO()
        with mock.patch("sys.stdout", stdout):
            retrieval._main(
                ["--db", str(self.path), "--card", "a#2", "--before", "all", "--expand", "1", "--viewer", "roomA"]
            )
        output = stdout.getvalue()
        self.assertIn("📄 a#0", output)
        self.assertIn("📄 a#1", output)
        self.assertIn("== a#1 ==", output)
        self.assertNotIn("== a#0 ==", output)
        logged = [
            r["card_id"]
            for r in self.conn.execute("SELECT card_id FROM card_access ORDER BY rowid").fetchall()
        ]
        self.assertEqual(logged, ["a#2", "a#1"])

    def test_multi_card_around_and_before(self):
        around_out = io.StringIO()
        with mock.patch("sys.stdout", around_out):
            retrieval._main(
                ["--db", str(self.path), "--card", "a#1", "b#2", "missing#1", "--around", "--viewer", "roomA", "--readonly"]
            )
        around_text = around_out.getvalue()
        self.assertIn("== a#1 ==", around_text)
        self.assertIn("── 同对话兄弟卡（3 张） ──", around_text)
        self.assertIn("→ 📄 a#1", around_text)
        self.assertIn("== b#2 ==", around_text)
        self.assertIn("── 同对话兄弟卡（1 张） ──", around_text)
        self.assertIn("→ 📄 b#2", around_text)
        self.assertNotIn("b#1", around_text)
        self.assertIn("not found: missing#1", around_text)

        before_out = io.StringIO()
        with mock.patch("sys.stdout", before_out):
            retrieval._main(
                ["--db", str(self.path), "--card", "a#2", "b#2", "--before", "1", "--expand", "1", "--viewer", "roomA", "--readonly"]
            )
        before_text = before_out.getvalue()
        self.assertIn("── 此前卡片（最近 1 张，找到 1 张；远→近） ──", before_text)
        self.assertIn("== a#1 ==", before_text)
        self.assertIn("── 此前卡片（最近 1 张，找到 0 张；远→近） ──", before_text)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM card_access").fetchone()[0], 0)


class WanderAndRecentTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _tmp_conn()
        db.insert_card(self.conn, _card("old#1", headline="翻过的旧卡", ts="2026-01-01T10:00:00+00:00"))
        db.insert_card(self.conn, _card("old#2", headline="没翻过的旧卡", ts="2026-01-02T10:00:00+00:00"))
        db.insert_card(self.conn, _card("old#3", headline="另一没翻旧卡", ts="2026-01-03T10:00:00+00:00"))
        db.insert_card(self.conn, _card("new#1", headline="昨天的新卡", ts="2126-01-01T10:00:00+00:00"))
        db.insert_card(self.conn, _card("b#1", headline="B房新卡", share="ok", room="roomB", ts="2126-01-01T10:00:00+00:00"))
        for _ in range(2):
            self.conn.execute(
                "INSERT INTO card_access (card_id, viewer, source, ts) VALUES ('old#1','roomA','search','2026-07-01T00:00:00+00:00')"
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.path.unlink(missing_ok=True)

    def test_cold_first_seed_determinism_and_recent_rooms(self):
        view_a = parse_view("roomA")
        res1 = retrieval.recall_platter(
            self.conn, view_a, select="sample", max_lines=10, seed=42, expand=0
        )
        res2 = retrieval.recall_platter(
            self.conn, view_a, select="sample", max_lines=10, seed=42, expand=0
        )
        hits_1 = res1["cards"]
        hits_2 = res2["cards"]
        self.assertEqual([h["card_id"] for h in hits_1], [h["card_id"] for h in hits_2])
        self.assertNotIn("new#1", [h["card_id"] for h in hits_1])
        self.assertEqual(hits_1[-1]["card_id"], "old#1")
        why = {h["card_id"]: h["why"] for h in hits_1}
        self.assertEqual(why["old#2"], "还没翻过")
        self.assertEqual(why["old#1"], "翻过 2 次")

        browse_b = retrieval.recall_platter(
            self.conn, view_a, since="2125-01-01", rooms=["roomB"], expand=0
        )
        self.assertEqual(browse_b["total_cards"], 1)
        self.assertEqual(browse_b["lines"][0]["timeline"][0]["card_id"], "b#1")


class PackedVectorHybridAndPlatterGuardTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _tmp_conn()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.tmp_dir.name)
        db.insert_card(
            self.conn,
            _card("a#1", headline="咖啡店日常", share="喝美式和聊天", private="roomA secret", room="roomA"),
        )
        db.insert_card(
            self.conn,
            _card("b#1", headline="跨房笔记", share="普通记录", private="星云密语", room="roomB", session="s2"),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.path.unlink(missing_ok=True)
        self.tmp_dir.cleanup()

    def test_packed_npz_respects_full_vector_and_auto_rrf(self):
        import json
        import embedding

        cfg_patch = {"embedding": {"backend": "api", "model": "BAAI/bge-m3"}}
        with mock.patch("config.load_settings", return_value=cfg_patch), \
             mock.patch.object(embedding, "CACHE_DIR", self.cache_dir):
            # Populate disk json caches first (full for a#1, both full & share for b#1)
            embedding._cache_key("api", "BAAI/bge-m3", "咖啡店日常\n喝美式和聊天\nroomA secret").write_text(
                json.dumps([0.9, 0.1]), encoding="utf-8"
            )
            embedding._cache_key("api", "BAAI/bge-m3", "跨房笔记\n普通记录\n星云密语").write_text(
                json.dumps([1.0, 0.0]), encoding="utf-8"  # FULL_VECTOR blocked for roomA
            )
            embedding._cache_key("api", "BAAI/bge-m3", "跨房笔记\n普通记录").write_text(
                json.dumps([0.0, 1.0]), encoding="utf-8"  # share vector orthogonal to query [1, 0]
            )
            packed = embedding.pack_vector_index(self.conn)
            self.assertEqual(packed["full_count"], 2)
            self.assertEqual(packed["share_count"], 1)

            with mock.patch.object(embedding, "get_embedding", return_value=[1.0, 0.0]):
                sem_a = retrieval.search(self.conn, parse_view("roomA"), "密语", mode="semantic", limit=5)
                self.assertEqual(sem_a[0].card_id, "a#1")
                b_hit_for_a = next(h for h in sem_a if h.card_id == "b#1")
                self.assertLess(b_hit_for_a.score, 0.2)

                sem_b = retrieval.search(self.conn, parse_view("roomB"), "密语", mode="semantic", limit=5)
                self.assertEqual(sem_b[0].card_id, "b#1")
                self.assertGreater(sem_b[0].score, 0.99)

                # Hybrid auto fuses exact keyword + semantic cleanly
                diag = retrieval.SearchDiagnostics()
                auto_hits = retrieval.search(
                    self.conn, parse_view("roomA"), "美式", mode="auto", limit=5, diagnostics=diag
                )
                self.assertEqual(auto_hits[0].card_id, "a#1")
                self.assertGreaterEqual(diag.semantic_count, 1)

    def test_new_platter_apis_reject_non_view(self):
        for bad in (None, "roomA", ["roomA"]):
            with self.assertRaises(TypeError):
                retrieval.recall_platter(self.conn, bad)  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                retrieval.cluster_view(self.conn, bad)  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                retrieval.card_metadata(self.conn, bad, "a#1")  # type: ignore[arg-type]

    def test_recall_platter_and_cli_optional_include_raw(self):
        self.conn.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, parent_node_id,
             occurred_at, kind, source_type, role, text, message_json)
            VALUES ('n-a1', 'porch', 'roomA', 'n-a1', NULL,
                    '2026-07-01T12:00:00Z', 'message', 'message', 'user',
                    '美式加冰原文', '{}')
            """
        )
        self.conn.execute(
            "INSERT INTO card_nodes (card_id, node_id, position) VALUES ('a#1', 'n-a1', 1)"
        )
        self.conn.commit()

        view_a = parse_view("roomA")
        view_b = parse_view("roomB")

        default_out = retrieval.recall_platter(self.conn, view_a, query="美式", expand=1)
        self.assertEqual([c.card_id for c in default_out["expanded_cards"]], ["a#1"])
        self.assertIsNone(default_out["expanded_cards"][0].raw)
        self.assertIsNone(default_out["expanded_cards"][0].raw_unavailable)

        owned_raw = retrieval.recall_platter(
            self.conn, view_a, query="美式", expand=1, include_raw=True
        )
        self.assertEqual(
            [t.text for t in owned_raw["expanded_cards"][0].raw],
            ["美式加冰原文"],
        )

        cross_raw = retrieval.recall_platter(
            self.conn, view_b, query="美式", expand=1, include_raw=True
        )
        self.assertIsNone(cross_raw["expanded_cards"][0].raw)
        self.assertIn("switch viewer", cross_raw["expanded_cards"][0].raw_unavailable)

        out_no_raw = io.StringIO()
        with mock.patch("sys.stdout", out_no_raw):
            retrieval._main(
                ["--db", str(self.path), "--viewer", "roomA", "--readonly", "美式", "--expand", "1"]
            )
        self.assertNotIn("── 原文", out_no_raw.getvalue())
        self.assertNotIn("美式加冰原文", out_no_raw.getvalue())

        out_with_raw = io.StringIO()
        with mock.patch("sys.stdout", out_with_raw):
            retrieval._main(
                ["--db", str(self.path), "--viewer", "roomA", "--readonly", "美式", "--expand", "1", "--raw"]
            )
        self.assertIn("── 原文", out_with_raw.getvalue())
        self.assertIn("美式加冰原文", out_with_raw.getvalue())

    def test_private_key_scope_respects_viewer_in_metadata_platter_and_cluster_view(self):
        conn, path = _tmp_conn()
        try:
            conn.execute(
                "INSERT INTO clusters (cluster_id, summary, level) VALUES ('cl_priv', '情绪记录', 1)"
            )
            for i in range(1, 6):
                cid = f"p#{i}"
                is_priv_key = (i == 2)
                is_share_key = (i == 4)
                db.insert_card(
                    conn,
                    _card(
                        cid,
                        headline=f"记录 {i}",
                        share=f"公开摘要 {i}",
                        private="私密情绪危机细节" if is_priv_key else "",
                        room="roomA",
                        ts=f"2026-12-0{i}T10:00:00+00:00",
                        session="s_priv",
                    ),
                )
                conn.execute(
                    "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'cl_priv', 'primary')",
                    (cid,),
                )
                if is_priv_key:
                    conn.execute(
                        "INSERT INTO card_salience (card_id, salience, is_key, key_scope, pick_round, cluster_size) VALUES (?, 3.2, 1, 'private', 1, 5)",
                        (cid,),
                    )
                elif is_share_key:
                    conn.execute(
                        "INSERT INTO card_salience (card_id, salience, is_key, key_scope, pick_round, cluster_size) VALUES (?, 2.0, 1, 'share', 2, 5)",
                        (cid,),
                    )
                else:
                    conn.execute(
                        "INSERT INTO card_salience (card_id, salience, is_key, key_scope, pick_round, cluster_size) VALUES (?, -2.5, 0, 'share', NULL, 5)",
                        (cid,),
                    )
            conn.commit()

            view_owner = parse_view("roomA")
            view_other = parse_view("roomB")

            # card_metadata: owner and * see is_key=True; roomB sees is_key=False
            meta_owner = retrieval.card_metadata(conn, view_owner, "p#2")["salience"]
            meta_all = retrieval.card_metadata(conn, View.ALL, "p#2")["salience"]
            meta_other = retrieval.card_metadata(conn, view_other, "p#2")["salience"]
            self.assertTrue(meta_owner["is_key"])
            self.assertEqual(meta_owner["pick_round"], 1)
            self.assertTrue(meta_all["is_key"])
            self.assertFalse(meta_other["is_key"])
            self.assertIsNone(meta_other["pick_round"])

            # recall_platter (browse): owner sees key_count=2 and p#2 un-folded + is_key=True;
            # roomB sees key_count=1 and p#2 folded with p#1..p#3
            pl_owner = retrieval.recall_platter(
                conn, view_owner, cluster_id="cl_priv", select="platter", expand=1
            )
            line_owner = pl_owner["lines"][0]
            self.assertEqual(line_owner["key_count"], 2)
            p2_owner = next(
                it for it in line_owner["timeline"] if it.get("card_id") == "p#2"
            )
            self.assertTrue(p2_owner["is_key"])
            self.assertEqual([c.card_id for c in pl_owner["expanded_cards"]], ["p#2"])

            pl_other = retrieval.recall_platter(
                conn, view_other, cluster_id="cl_priv", select="platter", expand=1
            )
            line_other = pl_other["lines"][0]
            self.assertEqual(line_other["key_count"], 1)
            self.assertFalse(
                any(it.get("card_id") == "p#2" for it in line_other["timeline"])
            )
            self.assertEqual([c.card_id for c in pl_other["expanded_cards"]], ["p#4"])

            # cluster_view: roomB expands p#4 (share key) instead of p#2 (private key)
            cv_other = retrieval.cluster_view(
                conn, view_other, cluster_id="cl_priv", select="platter", expand=1
            )
            self.assertEqual([c.card_id for c in cv_other["expanded_cards"]], ["p#4"])
        finally:
            conn.close()
            path.unlink(missing_ok=True)


class TagTimelineAndSynonymTest(unittest.TestCase):
    def setUp(self):
        self.conn, self.path = _tmp_conn()
        self.view_a = parse_view("roomA")
        self.view_b = parse_view("roomB")

        db.insert_card(
            self.conn,
            _card(
                "a#1",
                headline="十月聊起明年二月期限",
                share="公开线：二月期限临近",
                room="roomA",
                ts="2026-10-05T10:00:00+08:00",
                tags=("二月期限",),
            ),
        )
        db.insert_card(
            self.conn,
            _card(
                "a#2",
                headline="十一月算起二月倒计时",
                private="roomA 专属焦虑",
                share="",
                room="roomA",
                ts="2026-11-12T10:00:00+08:00",
                tags=("二月倒计时",),
            ),
        )
        db.insert_card(
            self.conn,
            _card(
                "b#1",
                headline="roomB 也提到明年二月",
                share="跨房可见的明年二月讨论",
                room="roomB",
                ts="2026-12-01T10:00:00+08:00",
                tags=("明年二月",),
            ),
        )
        db.insert_card(
            self.conn,
            _card(
                "b#priv",
                headline="roomB 私密明年二月",
                private="秘密",
                share="",
                room="roomB",
                ts="2026-12-05T10:00:00+08:00",
                tags=("明年二月",),
            ),
        )
        db.insert_card(
            self.conn,
            _card(
                "a#3",
                headline="未映射的一次性标签卡",
                share="聊到冬至饺子",
                room="roomA",
                ts="2026-12-10T10:00:00+08:00",
                tags=("冬至饺子",),
            ),
        )
        self.conn.execute(
            "INSERT INTO entities (entity_id, canonical_name) VALUES (1, '明年二月')"
        )
        for t in ("明年二月", "二月倒计时", "二月期限"):
            self.conn.execute(
                "INSERT INTO tag_entity_map (tag, entity_id) VALUES (?, 1)",
                (t,),
            )
        self.conn.execute("INSERT INTO clusters (cluster_id, summary, level) VALUES ('c1', '簇一', 0)")
        self.conn.execute("INSERT INTO clusters (cluster_id, summary, level) VALUES ('c2', '簇二', 0)")
        self.conn.execute("INSERT INTO clusters (cluster_id, summary, level) VALUES ('c3', '簇三', 0)")
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('a#1', 'c1', 'primary')")
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('a#2', 'c2', 'primary')")
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('b#1', 'c3', 'primary')")
        self.conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('b#priv', 'c3', 'primary')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.path.unlink(missing_ok=True)

    def test_resolve_tag_terms_exact_and_fallback(self):
        tags, canonicals, fb = retrieval.resolve_tag_terms(self.conn, "二月倒计时")
        self.assertEqual(tags, ["二月倒计时", "二月期限", "明年二月"])
        self.assertEqual(canonicals, ["明年二月"])
        self.assertFalse(fb)

        tags_unmapped, _, fb_unmapped = retrieval.resolve_tag_terms(self.conn, "冬至饺子")
        self.assertEqual(tags_unmapped, ["冬至饺子"])
        self.assertFalse(fb_unmapped)

        tags_fb, _, fb_flag = retrieval.resolve_tag_terms(self.conn, "饺子")
        self.assertEqual(tags_fb, ["冬至饺子"])
        self.assertTrue(fb_flag)

    def test_tag_retriever_expands_entity_synonyms(self):
        hits = retrieval.search(self.conn, self.view_a, "二月期限", mode="keyword")
        cids = [h.card_id for h in hits]
        self.assertIn("a#1", cids)
        self.assertIn("a#2", cids)
        self.assertIn("b#1", cids)
        self.assertNotIn("b#priv", cids)

    def test_recall_platter_tag_cross_branch_timeline_and_cli(self):
        res_a = retrieval.recall_platter(
            self.conn, self.view_a, tag="二月倒计时", expand=1
        )
        self.assertEqual(res_a["kind"], "tag_timeline")
        self.assertEqual(res_a["total_cards"], 3)
        self.assertEqual(res_a["cluster_count"], 3)
        self.assertEqual([it["card_id"] for it in res_a["timeline"]], ["a#1", "a#2", "b#1"])
        self.assertEqual([it["cluster_id"] for it in res_a["timeline"]], ["c1", "c2", "c3"])

        # roomB cannot see roomA private card a#2, and roomA cannot see b#priv
        res_b = retrieval.recall_platter(
            self.conn, self.view_b, tag="二月倒计时", expand=0
        )
        self.assertEqual([it["card_id"] for it in res_b["timeline"]], ["a#1", "b#1", "b#priv"])

        rendered = retrieval.render_recall(res_a)
        self.assertIn("🏷 [二月倒计时] 3卡 跨3簇", rendered)
        self.assertIn("同义展开：二月倒计时、二月期限、明年二月", rendered)
        self.assertIn("[roomA] [c2]", rendered)

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            retrieval._main(
                ["--db", str(self.path), "--readonly", "--viewer", "roomA", "--tag", "二月倒计时", "--expand", "0"]
            )
        cli_out = buf.getvalue()
        self.assertIn("🏷 [二月倒计时] 3卡 跨3簇", cli_out)
        self.assertNotIn("b#priv", cli_out)


if __name__ == "__main__":
    unittest.main()
