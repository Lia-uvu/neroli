"""Contract tests for the unified source-neutral card_nodes pool."""
from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import embedding  # noqa: E402
import retrieval  # noqa: E402
from memory_types import Message  # noqa: E402
from policy import View, parse_view  # noqa: E402


class UnifiedPoolContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.conn = db.connect(self.root / "pool.db")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _add_node(
        self,
        node_id: str,
        *,
        source: str,
        room: str,
        parent: str | None = None,
        text: str = "msg",
        ts: str = "2026-08-03T10:00:00Z",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, parent_node_id,
             occurred_at, kind, source_type, role, text, message_json)
            VALUES (?, ?, ?, ?, ?, ?, 'message', 'message', 'user', ?, '{}')
            """,
            (node_id, source, room, node_id, parent, ts, text),
        )

    def _add_card_with_node(
        self,
        *,
        card_id: str,
        session_id: str,
        node_id: str,
        source: str,
        room: str,
        headline: str,
        share: str,
        private: str = "",
        tags: tuple[str, ...] = (),
        turn_start: int = 1,
    ) -> None:
        db.insert_card(
            self.conn,
            {
                "card_id": card_id,
                "session_id": session_id,
                "turns": [turn_start, turn_start],
                "headline": headline,
                "share": share,
                "private": private,
                "timestamp": f"2026-08-0{min(turn_start, 9)}T10:00:00Z",
                "room": room,
                "source": source,
                "tags": list(tags),
            },
        )
        self.conn.execute(
            "INSERT INTO card_nodes (card_id, node_id, position) VALUES (?, ?, 1)",
            (card_id, node_id),
        )

    def test_mixed_three_sources_search_semantic_tag_trajectory_and_communities(self) -> None:
        # Root (claude-code) -> child (porch) -> grandchild (legacy backfilled) all in one tree!
        self._add_node("n-cc", source="claude-code", room="den", text="cc text")
        self._add_node("n-porch", source="porch", room="den", parent="n-cc", text="porch text")
        self._add_node("n-legacy", source="legacy", room="den", parent="n-porch", text="legacy text")
        self._add_node("n-loft", source="porch", room="loft", text="loft text")

        self._add_card_with_node(
            card_id="cc#1",
            session_id="tree-root",
            node_id="n-cc",
            source="claude-code",
            room="den",
            headline="星座讨论之一",
            share="cc 观测记录 starlight",
            tags=("astronomy",),
            turn_start=1,
        )
        self._add_card_with_node(
            card_id="porch#1",
            session_id="tree-root",
            node_id="n-porch",
            source="porch",
            room="den",
            headline="星座讨论之二",
            share="porch 继续记录 starlight",
            tags=("telescope",),
            turn_start=2,
        )
        self._add_card_with_node(
            card_id="legacy#1",
            session_id="tree-root",
            node_id="n-legacy",
            source="legacy",
            room="den",
            headline="早期回忆",
            share="早期记录",
            tags=("starlight",),
            turn_start=3,
        )
        self._add_card_with_node(
            card_id="loft#priv",
            session_id="loft-s",
            node_id="n-loft",
            source="porch",
            room="loft",
            headline="loft 私有",
            share="",
            private="starlight secret",
            turn_start=1,
        )
        # Cluster both den and loft into top-level communities
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-den', 'Den Stars', NULL, 1)"
        )
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c-loft', 'Loft Only', NULL, 1)"
        )
        for cid in ("cc#1", "porch#1", "legacy#1"):
            self.conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'c-den', 'primary')",
                (cid,),
            )
        self.conn.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('loft#priv', 'c-loft', 'primary')"
        )
        self.conn.commit()

        view_den = parse_view("den")

        # 1. Keyword + tag fallback finds all 3 sources in one pool; excludes loft private
        kw_hits = retrieval.search(self.conn, view_den, "starlight", limit=10)
        self.assertEqual({h.card_id for h in kw_hits}, {"cc#1", "porch#1", "legacy#1"})

        # 2. Trajectory walks unified card_nodes across claude-code -> porch -> legacy
        traj = retrieval.trajectory(self.conn, view_den, ["legacy#1"])
        self.assertIsNotNone(traj)
        self.assertEqual(traj.root_node_id, "n-cc")
        self.assertEqual([c.card_id for c in traj.cards], ["cc#1", "porch#1", "legacy#1"])

        # 3. Communities respects view filter across all 3 sources and hides empty clusters
        comms = retrieval.communities(self.conn, view_den)
        self.assertEqual([(c.cluster_id, c.size) for c in comms], [("c-den", 3)])

        # 4. Semantic search reads unified pool and obeys Field.FULL_VECTOR
        cache_dir = self.root / "emb_cache"
        cache_dir.mkdir()
        vectors = {
            "星座讨论之一\ncc 观测记录 starlight": [1.0, 0.0],
            "星座讨论之二\nporch 继续记录 starlight": [0.95, 0.05],
            "早期回忆\n早期记录": [0.9, 0.1],
            "loft 私有\nstarlight secret": [1.0, 0.0],  # FULL_VECTOR -> blocked for den
            "loft 私有": [0.0, 1.0],
        }
        with mock.patch("config.load_settings", return_value={"embedding": {"backend": "api", "model": "BAAI/bge-m3"}}), \
             mock.patch.object(embedding, "CACHE_DIR", cache_dir), \
             mock.patch.object(embedding, "get_embedding", return_value=[1.0, 0.0]):
            for text, vec in vectors.items():
                embedding._cache_key("api", "BAAI/bge-m3", text).write_text(
                    json.dumps(vec), encoding="utf-8"
                )
            sem_den = retrieval.search(
                self.conn, view_den, "starlight", mode="semantic", limit=10
            )
            self.assertEqual(
                {h.card_id for h in sem_den}, {"cc#1", "porch#1", "legacy#1"}
            )
            sem_loft = retrieval.search(
                self.conn, parse_view("loft"), "starlight", mode="semantic", limit=10
            )
            self.assertIn("loft#priv", {h.card_id for h in sem_loft})

    def test_write_card_invariant_rejects_unmapped_turns(self) -> None:
        db.ingest_turns(
            self.conn,
            [
                Message(
                    role="user",
                    speaker="User",
                    text="no matching node",
                    timestamp="2026-08-03T10:00:00Z",
                    session_id="unmapped",
                    seq=1,
                    round=1,
                    label="1",
                    source="porch",
                    source_uuid="missing-node",
                    message_seq=1,
                    line_no=1,
                )
            ],
        )
        db.insert_card(
            self.conn,
            {
                "card_id": "unmapped#1",
                "session_id": "unmapped",
                "turns": [1, 1],
                "headline": "h",
                "share": "s",
                "private": "",
                "room": "den",
                "source": "porch",
            },
        )
        with self.assertRaisesRegex(ValueError, "write-card invariant"):
            db.attach_card_nodes(self.conn, "unmapped#1", "unmapped", 1, 1)

    def test_lint_no_source_branching_in_retrieval_mcp_workbench(self) -> None:
        forbidden = [
            re.compile(r"\bsource\s*[!=]="),
            re.compile(r"\bsource\s+(?:not\s+)?in\s+[\[\(\{]"),
            re.compile(r"\.source\s*[!=]="),
            re.compile(r"""\[['"]source['"]\]\s*[!=]="""),
        ]
        violations: list[str] = []
        scan_paths = [
            *sorted((ROOT / "src" / "retrieval").glob("*.py")),
            ROOT / "src" / "mcp_server.py",
            ROOT / "src" / "workbench.py",
        ]
        for path in scan_paths:
            rel_path = path.relative_to(ROOT)
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                for pat in forbidden:
                    if pat.search(line):
                        violations.append(f"{rel_path}:{lineno}: {stripped}")
        self.assertEqual(violations, [], "Forbidden source branching:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
