from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import loaders  # noqa: E402
import pipeline  # noqa: E402
import tree_cards  # noqa: E402
from gen_cards import update_session_cards  # noqa: E402
from history import (  # noqa: E402
    list_history_contexts,
    render_history,
    search_history_contexts,
)
from policy import View, parse_view  # noqa: E402


class StubModel:
    name = "fake:tree-planner"


def envelope(*, cursor: str = "left", observed_at: str = "2026-08-03T12:00:00Z") -> dict:
    return {
        "format": "neroli-conversation-tree-v1",
        "source": "fake-tree",
        "room": "den",
        "nodes": [
            {
                "native_node_id": "root",
                "native_parent_node_id": None,
                "occurred_at": "2026-08-03T11:59:00Z",
                "kind": "message",
                "source_type": "message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "question"}],
                },
            },
            {
                "native_node_id": "left",
                "native_parent_node_id": "root",
                "occurred_at": "2026-08-03T11:59:01Z",
                "kind": "message",
                "source_type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "left answer"}],
                    "provider": "fake-provider",
                    "model": "fake-model",
                },
            },
            {
                "native_node_id": "right",
                "native_parent_node_id": "root",
                "occurred_at": "2026-08-03T11:59:02Z",
                "kind": "message",
                "source_type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "right answer"}],
                },
            },
        ],
        "observations": [
            {
                "native_context_id": "runtime-session",
                "kind": "cursor",
                "native_node_id": cursor,
                "observed_at": observed_at,
                "payload": {"runtime": "fake"},
            }
        ],
    }


class ConversationTreeContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = db.connect(self.root / "tree.db")

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def load(self, payload: dict):
        with mock.patch.object(
            loaders,
            "validate_source_room",
            side_effect=lambda _source, room: room,
        ):
            return loaders.load_conversation_tree(payload, self.root / "tree.json")

    def revision(self) -> int:
        return self.conn.execute(
            "SELECT revision FROM change_watermarks WHERE name='nodes'"
        ).fetchone()[0]

    def test_whole_tree_cards_both_branches_but_cursor_only_changes_rendering(self) -> None:
        batch = self.load(envelope())
        branches = db.ingest_conversation_tree(self.conn, batch)

        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0],
            3,
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM conversation_nodes_fts").fetchone()[0],
            3,
        )
        self.assertEqual(len(branches), 2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM conversation_card_branches").fetchone()[0],
            0,
        )
        self.assertEqual(self.revision(), 3)

        decomposed = tree_cards.decompose_forest(self.conn)
        self.assertEqual(set(decomposed), set(branches))
        branch_pairs = sorted(
            (nd["native_node_id"], nd["node_id"] in b.owned_node_ids)
            for b in decomposed.values()
            for rnd in b.rounds
            for nd in rnd.nodes
        )
        self.assertEqual(
            branch_pairs,
            [("left", True), ("right", True), ("root", False), ("root", True)],
        )

        before = self.revision()
        moved = self.load(envelope(cursor="right", observed_at="2026-08-03T12:05:00Z"))
        self.assertEqual(db.ingest_conversation_tree(self.conn, moved), [])
        self.assertEqual(self.revision(), before)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM conversation_observations").fetchone()[0],
            2,
        )

        rendered = render_history(
            self.conn, View.ALL, room="den", source="fake-tree",
            native_context_id="runtime-session",
        )
        self.assertEqual(len(rendered["nodes"]), 3)
        self.assertEqual(len(rendered["observations"]), 1)
        latest = rendered["observations"][0]
        self.assertEqual(latest["native_node_id"], "right")
        native_by_node = {
            node["node_id"]: node["native_node_id"] for node in rendered["nodes"]
        }
        self.assertEqual(
            [native_by_node[node_id] for node_id in latest["path"]],
            ["root", "right"],
        )

    def test_history_only_transition_does_not_project_card_material(self) -> None:
        before = self.revision()
        branches = db.ingest_conversation_tree(
            self.conn, self.load(envelope()), project_cards=False
        )

        self.assertEqual(len(branches), 2)
        self.assertEqual(self.revision(), before + 3)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0],
            3,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM conversation_observations"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM conversation_card_branches"
            ).fetchone()[0],
            0,
        )
        rendered = render_history(
            self.conn,
            View.ALL,
            room="den",
            source="fake-tree",
            native_context_id="runtime-session",
        )
        self.assertEqual(len(rendered["nodes"]), 3)
        self.assertEqual(rendered["observations"][0]["native_node_id"], "left")

    def test_card_projection_waits_for_a_user_assistant_pair(self) -> None:
        payload = envelope(cursor="root")
        payload["nodes"] = [payload["nodes"][0]]
        batch = self.load(payload)
        db.ingest_conversation_tree(self.conn, batch)

        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0],
            1,
        )
        decomposed = tree_cards.decompose_forest(self.conn)
        self.assertEqual(len(decomposed), 1)
        only_branch = next(iter(decomposed.values()))
        self.assertEqual(only_branch.rounds, ())

        completed = envelope(cursor="left")
        completed["nodes"] = completed["nodes"][:2]
        db.ingest_conversation_tree(self.conn, self.load(completed))

        decomposed = tree_cards.decompose_forest(self.conn)
        only_branch = next(iter(decomposed.values()))
        self.assertEqual(len(only_branch.rounds), 1)
        self.assertEqual(
            [(nd["native_node_id"], only_branch.rounds[0].round_no) for nd in only_branch.rounds[0].nodes],
            [("root", 1), ("left", 1)],
        )

    def test_structural_error_does_not_complete_a_user_turn(self) -> None:
        payload = envelope(cursor="error")
        payload["nodes"] = [payload["nodes"][0], {
            "native_node_id": "error",
            "native_parent_node_id": "root",
            "occurred_at": "2026-08-03T11:59:01Z",
            "kind": "event",
            "source_type": "message:assistant-error",
        }]
        db.ingest_conversation_tree(self.conn, self.load(payload))

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0], 2)
        self.assertEqual(self.revision(), 1)  # only the user message node bumped nodes watermark
        decomposed = tree_cards.decompose_forest(self.conn)
        self.assertEqual(next(iter(decomposed.values())).rounds, ())

    def test_completed_history_does_not_admit_a_failed_tail_user(self) -> None:
        payload = envelope(cursor="error")
        payload["nodes"] = payload["nodes"][:2] + [
            {
                "native_node_id": "tail-user",
                "native_parent_node_id": "left",
                "occurred_at": "2026-08-03T11:59:02Z",
                "kind": "message",
                "source_type": "message",
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": "unanswered"}],
                },
            },
            {
                "native_node_id": "error",
                "native_parent_node_id": "tail-user",
                "occurred_at": "2026-08-03T11:59:03Z",
                "kind": "event",
                "source_type": "message:assistant-error",
            },
        ]
        db.ingest_conversation_tree(self.conn, self.load(payload))

        decomposed = tree_cards.decompose_forest(self.conn)
        branch = next(iter(decomposed.values()))
        projected = [nd["native_node_id"] for rnd in branch.rounds for nd in rnd.nodes]
        self.assertEqual(projected, ["root", "left"])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0],
            4,
        )

    def test_fork_cards_can_both_include_the_shared_ancestor(self) -> None:
        db.ingest_conversation_tree(self.conn, self.load(envelope()))
        decomposed = tree_cards.decompose_forest(self.conn)
        owner = {
            nd["native_node_id"]: sid
            for sid, br in decomposed.items()
            for rnd in br.rounds
            for nd in rnd.nodes
            if nd["node_id"] in br.owned_node_ids
        }
        parent_session = owner["root"]
        self.assertEqual(owner["left"], parent_session)
        child_session = owner["right"]
        self.assertNotEqual(child_session, parent_session)

        model = StubModel()
        parent_run = db.create_pipeline_run(self.conn, model.name, None, [])
        parent_card = {
            "turns": [1, 1], "headline": "left", "share": "left memory",
            "private": "", "tags": ["left"], "raw": "left raw",
        }
        with patch("gen_cards.generate", return_value=[parent_card]):
            update_session_cards(
                self.conn, parent_run, parent_session, model, room="den"
            )

        child_run = db.create_pipeline_run(self.conn, model.name, None, [])
        child_card = {
            "turns": [1, 1], "headline": "right", "share": "right memory",
            "private": "", "tags": ["right"], "raw": "right raw",
        }
        with patch("gen_cards.generate", return_value=[child_card]):
            update_session_cards(
                self.conn, child_run, child_session, model, room="den"
            )

        coverage = self.conn.execute(
            """
            SELECT c.session_id, n.native_node_id, COUNT(*) AS uses
            FROM card_nodes covered
            JOIN cards c ON c.card_id = covered.card_id
            JOIN conversation_nodes n ON n.node_id = covered.node_id
            GROUP BY c.session_id, n.native_node_id
            ORDER BY c.session_id, n.native_node_id
            """
        ).fetchall()
        self.assertEqual(
            [
                (row["session_id"], row["native_node_id"], row["uses"])
                for row in coverage
            ],
            sorted([
                (parent_session, "left", 1),
                (parent_session, "root", 1),
                (child_session, "right", 1),
                (child_session, "root", 1),
            ]),
        )
        root_uses = self.conn.execute(
            """
            SELECT COUNT(*)
            FROM card_nodes covered
            JOIN conversation_nodes n ON n.node_id = covered.node_id
            WHERE n.native_node_id = 'root'
            """
        ).fetchone()[0]
        self.assertEqual(root_uses, 2)
        self.assertFalse(db.tree_session_has_uncovered_nodes(self.conn, parent_session))
        self.assertFalse(db.tree_session_has_uncovered_nodes(self.conn, child_session))

    def test_inclusive_card_boundaries_can_repeat_nodes_in_one_session(self) -> None:
        db.ingest_conversation_tree(self.conn, self.load(envelope()))
        decomposed = tree_cards.decompose_forest(self.conn)
        parent_branch = next(br for br in decomposed.values() if br.parent_session_id is None)
        parent_session = parent_branch.session_id
        for index in (1, 2):
            card_id = f"{parent_session[:8]}#overlap-{index}"
            db.insert_card(
                self.conn,
                {
                    "card_id": card_id,
                    "session_id": parent_session,
                    "turns": [1, 1],
                    "headline": f"overlap {index}",
                    "share": "boundary",
                    "private": "",
                    "tags": [],
                    "room": "den",
                    "model": "fixture",
                    "raw": "fixture",
                },
            )
            db.attach_card_nodes_direct(
                self.conn,
                card_id,
                tree_cards.branch_node_ids_for_range(parent_branch, 1, 1),
            )

        uses = self.conn.execute(
            """
            SELECT n.native_node_id, COUNT(*) AS uses
            FROM card_nodes covered
            JOIN conversation_nodes n ON n.node_id = covered.node_id
            JOIN cards c ON c.card_id = covered.card_id
            WHERE c.session_id = ?
            GROUP BY n.native_node_id
            ORDER BY n.native_node_id
            """,
            (parent_session,),
        ).fetchall()
        self.assertEqual(
            [(row["native_node_id"], row["uses"]) for row in uses],
            [("left", 2), ("root", 2)],
        )

    def test_tree_first_card_policy_is_source_local(self) -> None:
        import config

        db.ingest_conversation_tree(self.conn, self.load(envelope()))
        persona = self.root / "den.md"
        persona.write_text("den persona\n", encoding="utf-8")
        cfg = config.from_dicts(
            rooms_data={
                "rooms": [{"name": "den", "dir": str(self.root), "persona": str(persona)}],
                "sources": [{"adapter": "fake-tree", "room": "den", "cards": True}],
            }
        )
        settings = {
            "card_gen": {
                "min_first_session_turns": 3,
                "min_first_session_turns_exempt_sources": ["fake-tree"],
            }
        }
        with patch.object(pipeline, "load_settings", return_value=settings):
            selected = {sid for sid, _room in pipeline.sessions_needing_update(self.conn, cfg=cfg)}
        self.assertEqual(selected, set(tree_cards.decompose_forest(self.conn)))

    def test_missing_parent_and_node_mutation_are_hard_failures(self) -> None:
        bad = envelope()
        bad["nodes"][0]["native_parent_node_id"] = "missing"
        with self.assertRaisesRegex(ValueError, "missing parent"):
            db.ingest_conversation_tree(self.conn, self.load(bad))

        db.ingest_conversation_tree(self.conn, self.load(envelope()))
        changed = envelope()
        changed["nodes"][1]["message"]["content"][0]["text"] = "mutated"
        with self.assertRaisesRegex(ValueError, "immutable conversation node conflict"):
            db.ingest_conversation_tree(self.conn, self.load(changed))

    def test_canonical_message_keeps_portable_blocks_exactly(self) -> None:
        payload = envelope()
        payload["nodes"] = [payload["nodes"][0]]
        payload["observations"] = []
        payload["nodes"][0]["message"]["content"] = [
            {"type": "text", "text": "  first block\n"},
            {"type": "text", "text": "second block  "},
        ]

        db.ingest_conversation_tree(self.conn, self.load(payload))
        row = self.conn.execute(
            "SELECT text, message_json FROM conversation_nodes"
        ).fetchone()
        self.assertEqual(row["text"], "first block\n\nsecond block")
        self.assertEqual(
            json.loads(row["message_json"])["content"],
            payload["nodes"][0]["message"]["content"],
        )

    def test_latest_observation_uses_canonical_utc_order(self) -> None:
        db.ingest_conversation_tree(
            self.conn,
            self.load(envelope(cursor="left", observed_at="2026-08-03T12:00:00Z")),
        )
        db.ingest_conversation_tree(
            self.conn,
            self.load(
                envelope(cursor="right", observed_at="2026-08-03T12:00:00.500Z")
            ),
        )

        rendered = render_history(
            self.conn,
            View.ALL,
            room="den",
            source="fake-tree",
            native_context_id="runtime-session",
        )
        self.assertEqual(rendered["observations"][0]["native_node_id"], "right")
        self.assertEqual(
            rendered["observations"][0]["observed_at"],
            "2026-08-03T12:00:00.500000Z",
        )

    def test_history_context_list_is_bounded_and_selected_render_is_lazy(self) -> None:
        db.ingest_conversation_tree(self.conn, self.load(envelope()))
        other = envelope(cursor="left", observed_at="2026-08-03T13:00:00Z")
        other["nodes"] = [
            {
                **node,
                "native_node_id": f"other-{node['native_node_id']}",
                "native_parent_node_id": (
                    f"other-{node['native_parent_node_id']}"
                    if node["native_parent_node_id"] else None
                ),
                "message": {
                    **node["message"],
                    "content": [{"type": "text", "text": "other question"}],
                } if node.get("message") else None,
            }
            for node in other["nodes"]
        ]
        other["observations"][0]["native_context_id"] = "other-session"
        other["observations"][0]["native_node_id"] = "other-left"
        db.ingest_conversation_tree(self.conn, self.load(other))

        same_native_context_in_another_room = envelope(
            observed_at="2026-08-03T14:00:00Z"
        )
        same_native_context_in_another_room["room"] = "loft"
        db.ingest_conversation_tree(
            self.conn,
            self.load(same_native_context_in_another_room),
        )

        first_page = list_history_contexts(
            self.conn, parse_view("den"), rooms=["den"], source="fake-tree", limit=1
        )
        self.assertEqual(first_page["format"], "neroli-history-context-list-v1")
        self.assertTrue(first_page["has_more"])
        self.assertEqual(
            first_page["contexts"][0]["native_context_id"], "other-session"
        )
        self.assertEqual(first_page["contexts"][0]["preview"], "other question")
        second_page = list_history_contexts(
            self.conn, parse_view("den"), rooms=["den"], source="fake-tree", limit=1, offset=1
        )
        self.assertEqual(
            second_page["contexts"][0]["native_context_id"], "runtime-session"
        )

        unified_page = list_history_contexts(
            self.conn, View.ALL, source="fake-tree", limit=30
        )
        self.assertIsNone(unified_page["rooms"])
        self.assertEqual(
            [
                (item["room"], item["native_context_id"])
                for item in unified_page["contexts"]
            ],
            [
                ("loft", "runtime-session"),
                ("den", "other-session"),
                ("den", "runtime-session"),
            ],
        )

        selected = render_history(
            self.conn,
            parse_view("den"),
            room="den",
            source="fake-tree",
            native_context_id="runtime-session",
        )
        self.assertEqual(len(selected["nodes"]), 3)
        self.assertEqual(
            {node["native_node_id"] for node in selected["nodes"]},
            {"root", "left", "right"},
        )
        # Out-of-view room returns empty nodes and observations safely.
        blocked_render = render_history(
            self.conn,
            parse_view("loft"),
            room="den",
            source="fake-tree",
            native_context_id="runtime-session",
        )
        self.assertEqual(blocked_render["nodes"], [])
        self.assertEqual(blocked_render["observations"], [])

        before_search = self.conn.total_changes
        first_search_page = search_history_contexts(
            self.conn,
            parse_view("den"),
            query="question",
            rooms=["den"],
            source="fake-tree",
            limit=1,
        )
        self.assertEqual(first_search_page["format"], "neroli-history-search-v1")
        self.assertTrue(first_search_page["has_more"])
        self.assertEqual(
            first_search_page["contexts"][0]["native_context_id"],
            "other-session",
        )
        second_search_page = search_history_contexts(
            self.conn,
            parse_view("den"),
            query="question",
            rooms=["den"],
            source="fake-tree",
            limit=1,
            offset=1,
        )
        self.assertEqual(
            second_search_page["contexts"][0]["native_context_id"],
            "runtime-session",
        )
        cross_message_terms = search_history_contexts(
            self.conn,
            parse_view("den"),
            query="question right",
            rooms=["den"],
            source="fake-tree",
        )
        self.assertEqual(
            [item["native_context_id"] for item in cross_message_terms["contexts"]],
            ["runtime-session"],
        )
        self.assertIn("right", cross_message_terms["contexts"][0]["snippet"])
        # Even requesting rooms=["den"] under a loft-only view yields no den hits.
        cross_room_blocked = search_history_contexts(
            self.conn,
            parse_view("loft"),
            query="other question",
            rooms=["den"],
            source="fake-tree",
        )
        self.assertEqual(cross_room_blocked["contexts"], [])
        self.assertEqual(self.conn.total_changes, before_search)

        with self.assertRaisesRegex(ValueError, "must not be empty"):
            search_history_contexts(self.conn, View.ALL, query="   ")
        with self.assertRaises(TypeError):
            search_history_contexts(self.conn, "den", query="question")  # type: ignore[arg-type]

        # Chinese jieba FTS5 + substring fallback + zero writes
        zh_env = {
            "format": "neroli-conversation-tree-v1",
            "source": "fake-tree",
            "room": "den",
            "nodes": [
                {
                    "native_node_id": "zh-u1",
                    "native_parent_node_id": None,
                    "occurred_at": "2026-08-03T15:00:00Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "今天去买生日礼物和梧桐树苗"}],
                    },
                },
                {
                    "native_node_id": "zh-a1",
                    "native_parent_node_id": "zh-u1",
                    "occurred_at": "2026-08-03T15:00:05Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "记得带好花盆"}],
                    },
                },
            ],
            "observations": [
                {
                    "native_context_id": "zh-session",
                    "kind": "cursor",
                    "native_node_id": "zh-a1",
                    "observed_at": "2026-08-03T15:00:06Z",
                    "payload": {"runtime": "fake"},
                }
            ],
        }
        db.ingest_conversation_tree(self.conn, self.load(zh_env))
        before_zh = self.conn.total_changes
        zh_hits = search_history_contexts(
            self.conn, parse_view("den"), query="生日礼物 花盆", rooms=["den"]
        )
        self.assertEqual([item["native_context_id"] for item in zh_hits["contexts"]], ["zh-session"])
        # Mid-word substring falls back cleanly when FTS yields 0 rows
        sub_hits = search_history_contexts(
            self.conn, parse_view("den"), query="quest", rooms=["den"]
        )
        self.assertGreaterEqual(len(sub_hits["contexts"]), 1)
        self.assertEqual(self.conn.total_changes, before_zh)

    def test_skipped_early_rounds_do_not_retrigger_tree_card_generation(self) -> None:
        linear_env = {
            "format": "neroli-conversation-tree-v1",
            "source": "fake-tree",
            "room": "den",
            "nodes": [
                {
                    "native_node_id": "u1",
                    "native_parent_node_id": None,
                    "occurred_at": "2026-08-03T11:01:00Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                },
                {
                    "native_node_id": "a1",
                    "native_parent_node_id": "u1",
                    "occurred_at": "2026-08-03T11:01:05Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
                },
                {
                    "native_node_id": "u2",
                    "native_parent_node_id": "a1",
                    "occurred_at": "2026-08-03T11:02:00Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {"role": "user", "content": [{"type": "text", "text": "topic A"}]},
                },
                {
                    "native_node_id": "a2",
                    "native_parent_node_id": "u2",
                    "occurred_at": "2026-08-03T11:02:05Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "reply A"}]},
                },
                {
                    "native_node_id": "u3",
                    "native_parent_node_id": "a2",
                    "occurred_at": "2026-08-03T11:03:00Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {"role": "user", "content": [{"type": "text", "text": "topic B"}]},
                },
                {
                    "native_node_id": "a3",
                    "native_parent_node_id": "u3",
                    "occurred_at": "2026-08-03T11:03:05Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "reply B"}]},
                },
            ],
            "observations": [
                {
                    "native_context_id": "linear-ctx",
                    "kind": "cursor",
                    "native_node_id": "a3",
                    "observed_at": "2026-08-03T11:03:06Z",
                    "payload": {"runtime": "fake"},
                }
            ],
        }
        db.ingest_conversation_tree(self.conn, self.load(linear_env))
        branch = next(iter(tree_cards.decompose_forest(self.conn).values()))
        session_id = branch.session_id

        card_id = f"{session_id[:8]}#1"
        db.insert_card(
            self.conn,
            {
                "card_id": card_id,
                "session_id": session_id,
                "turns": [2, 3],
                "headline": "topics A and B",
                "share": "covered R2-R3",
                "private": "",
                "tags": [],
                "room": "den",
                "model": "fixture",
                "raw": "fixture",
            },
        )
        db.attach_card_nodes_direct(
            self.conn,
            card_id,
            tree_cards.branch_node_ids_for_range(branch, 2, 3),
        )
        self.conn.commit()

        self.assertFalse(db.tree_session_has_uncovered_nodes(self.conn, session_id))
        import config
        persona = self.root / "den.md"
        persona.write_text("den persona\n", encoding="utf-8")
        cfg = config.from_dicts(
            rooms_data={
                "rooms": [{"name": "den", "dir": str(ROOT / "tests"), "persona": str(persona)}],
                "sources": [{"adapter": "fake-tree", "room": "den", "cards": True}],
            }
        )
        with patch.object(pipeline, "load_settings", return_value={"card_gen": {}}):
            self.assertEqual(pipeline.sessions_needing_update(self.conn, cfg=cfg), [])

        run_id = db.create_pipeline_run(self.conn, "fake:model", None, [])
        with patch("gen_cards.generate") as gen_mock:
            res = update_session_cards(self.conn, run_id, session_id, StubModel(), room="den", cfg=cfg)
        self.assertEqual(res, [])
        gen_mock.assert_not_called()

        # Append R4 -> now it MUST be detected as uncovered with 1 uncovered round.
        linear_env["nodes"].extend([
            {
                "native_node_id": "u4",
                "native_parent_node_id": "a3",
                "occurred_at": "2026-08-03T11:04:00Z",
                "kind": "message",
                "source_type": "message",
                "message": {"role": "user", "content": [{"type": "text", "text": "topic C"}]},
            },
            {
                "native_node_id": "a4",
                "native_parent_node_id": "u4",
                "occurred_at": "2026-08-03T11:04:05Z",
                "kind": "message",
                "source_type": "message",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "reply C"}]},
            },
        ])
        linear_env["observations"][0]["native_node_id"] = "a4"
        linear_env["observations"][0]["observed_at"] = "2026-08-03T11:04:06Z"
        db.ingest_conversation_tree(self.conn, self.load(linear_env))

        self.assertTrue(db.tree_session_has_uncovered_nodes(self.conn, session_id))
        with patch.object(pipeline, "load_settings", return_value={"card_gen": {}}):
            details = pipeline._sessions_needing_update_details(self.conn, cfg=cfg)
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["session_id"], session_id)
        self.assertEqual(details[0]["uncovered_rounds"], 1)

    def test_tail_rewrite_avoids_card_id_collision_with_gaps(self) -> None:
        from gen_cards import _plan_tail_rewrite

        linear_env = {
            "format": "neroli-conversation-tree-v1",
            "source": "fake-tree",
            "room": "den",
            "nodes": [
                {
                    "native_node_id": f"n{i}",
                    "native_parent_node_id": None if i == 1 else f"n{i-1}",
                    "occurred_at": f"2026-08-03T11:{i:02d}:00Z",
                    "kind": "message",
                    "source_type": "message",
                    "message": {
                        "role": "user" if i % 2 == 1 else "assistant",
                        "content": [{"type": "text", "text": f"msg {i}"}],
                    },
                }
                for i in range(1, 9)
            ],
            "observations": [
                {
                    "native_context_id": "gap-ctx",
                    "kind": "cursor",
                    "native_node_id": "n8",
                    "observed_at": "2026-08-03T11:09:00Z",
                    "payload": {"runtime": "fake"},
                }
            ],
        }
        db.ingest_conversation_tree(self.conn, self.load(linear_env))
        branch = next(iter(tree_cards.decompose_forest(self.conn).values()))
        session_id = branch.session_id
        # Insert cards with a gap: #1 (R1), #2 (R2), #6 (R3), #7 (R4)
        for seq, r in [(1, 1), (2, 2), (6, 3), (7, 4)]:
            cid = f"{session_id[:8]}#{seq}"
            db.insert_card(
                self.conn,
                {
                    "card_id": cid,
                    "session_id": session_id,
                    "turns": [r, r],
                    "headline": f"h{seq}",
                    "share": f"s{seq}",
                    "private": "",
                    "tags": [],
                    "room": "den",
                    "model": "fixture",
                    "raw": "fixture",
                },
            )
            db.attach_card_nodes_direct(
                self.conn,
                cid,
                tree_cards.branch_node_ids_for_range(branch, r, r),
            )
        self.conn.commit()

        existing = db.get_session_cards(self.conn, session_id)
        plan = _plan_tail_rewrite(session_id, existing, initial_context_round=1)
        self.assertEqual(plan.owned_tail_card_id, f"{session_id[:8]}#7")
        self.assertEqual(plan.next_card_seq, 7)


if __name__ == "__main__":
    unittest.main()
