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
                retrieval.wander(self.conn, bad_view)  # type: ignore[arg-type]
            with self.assertRaises(TypeError):
                retrieval.recent(self.conn, bad_view)  # type: ignore[arg-type]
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

    def test_cli_requires_viewer_and_branch_uses_trajectory(self):
        self.add_node("node-a")
        self.add_node("node-child", "node-a")
        self.add_tree_card("a#1", "tree-a", ["node-a"], "opening context", turns=(1, 1))
        self.add_tree_card("a#2", "tree-a", ["node-child"], "needle hit", turns=(2, 2))
        self.conn.commit()

        # Omitting --viewer / NEROLI_VIEWER fails usage
        with mock.patch.dict("os.environ", {"NEROLI_VIEWER": ""}, clear=False), \
             mock.patch("sys.stderr", io.StringIO()), \
             self.assertRaises(SystemExit) as cm:
            retrieval._main(["--db", str(self.path), "needle"])
        self.assertNotEqual(cm.exception.code, 0)

        stdout = io.StringIO()
        with mock.patch("sys.stdout", stdout):
            retrieval._main(
                ["--db", str(self.path), "--viewer", "roomA", "--readonly", "needle", "--branch", "--expand", "1"]
            )
        output = stdout.getvalue()
        self.assertIn("最小轨迹 2 张", output)
        self.assertIn("📄 a#1", output)
        self.assertIn("📄 a#2", output)
        self.assertIn("== a#1 ==", output)
        self.assertNotIn("== a#2 ==", output)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM card_access").fetchone()[0], 0)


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
        hits_1 = retrieval.wander(self.conn, view_a, limit=10, seed=42)
        hits_2 = retrieval.wander(self.conn, view_a, limit=10, seed=42)
        self.assertEqual([h.card_id for h in hits_1], [h.card_id for h in hits_2])
        self.assertNotIn("new#1", [h.card_id for h in hits_1])
        self.assertEqual(hits_1[-1].card_id, "old#1")
        why = {h.card_id: h.why for h in hits_1}
        self.assertEqual(why["old#2"], "还没翻过")
        self.assertEqual(why["old#1"], "翻过 2 次")

        recent_b = retrieval.recent(self.conn, view_a, rooms=["roomB"], limit=10)
        self.assertEqual([h.card_id for h in recent_b], ["b#1"])


if __name__ == "__main__":
    unittest.main()
