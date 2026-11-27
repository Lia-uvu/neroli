"""Unit tests for scale-free intra-entity top-k graph construction and normalization."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import graph  # noqa: E402


class GraphBuildTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "graph.db")

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _add_card(self, card_id: str, headline: str, tags: list[str]) -> None:
        db.insert_card(
            self.conn,
            {
                "card_id": card_id,
                "session_id": f"sess-{card_id}",
                "turns": [1, 1],
                "headline": headline,
                "share": headline,
                "private": "",
                "tags": tags,
                "room": "den",
                "model": "fixture",
                "raw": "fixture",
            },
        )
        for t in tags:
            ent = t.lower()
            cur = self.conn.execute(
                "SELECT entity_id FROM entities WHERE canonical_name = ?",
                (ent,),
            ).fetchone()
            if cur is None:
                eid = self.conn.execute(
                    "INSERT INTO entities (canonical_name) VALUES (?)",
                    (ent,),
                ).lastrowid
            else:
                eid = cur[0]
            self.conn.execute(
                "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                (ent, eid),
            )

    def test_large_diffuse_entity_uses_topk_not_clique(self) -> None:
        # Two opposite semantic clusters (10 cards each) sharing a broad entity "broad".
        vecs: dict[str, list[float]] = {}
        for i in range(10):
            cid = f"a{i}"
            self._add_card(cid, cid, ["broad"])
            vecs[cid] = [1.0, 0.05 * i, 0.0, 0.0]
        for i in range(10):
            cid = f"b{i}"
            self._add_card(cid, cid, ["broad"])
            vecs[cid] = [-1.0, 0.0, 0.05 * i, 0.0]
        self.conn.commit()

        def fake_emb(text: str, _backend: str = "", _model: str = "") -> list[float]:
            key = text.splitlines()[0].strip()
            return vecs[key]

        with patch.object(graph, "get_embedding", side_effect=fake_emb), patch.object(
            graph, "_index_settings", return_value={"knn_k": 2, "entity_k": 3, "generic_frac": 1.0}
        ):
            ids, edges = graph.build_graph(self.conn)

        idx = {cid: i for i, cid in enumerate(ids)}
        edge_set = {(i, j) for i, j, _ in edges}
        # Cross-cluster pairs have negative centered cosine -> neither kNN nor cooc connects them.
        cross_edges = sum(
            1
            for a in range(10)
            for b in range(10)
            if (min(idx[f"a{a}"], idx[f"b{b}"]), max(idx[f"a{a}"], idx[f"b{b}"])) in edge_set
        )
        self.assertEqual(cross_edges, 0)
        # Far fewer than full clique C(20, 2) = 190.
        self.assertLess(len(edges), 60)

    def test_small_specific_entity_remains_fully_connected(self) -> None:
        # 4 cards in cluster A share "rare" (<= entity_k + 1 = 7), plus 4 unrelated cards in B.
        vecs: dict[str, list[float]] = {}
        for i in range(4):
            cid = f"r{i}"
            self._add_card(cid, cid, ["rare"])
            vecs[cid] = [1.0, 0.02 * i, 0.0, 0.0]
        for i in range(4):
            cid = f"x{i}"
            self._add_card(cid, cid, ["other"])
            vecs[cid] = [-1.0, 0.0, 0.02 * i, 0.0]
        self.conn.commit()

        def fake_emb(text: str, _backend: str = "", _model: str = "") -> list[float]:
            return vecs[text.splitlines()[0].strip()]

        with patch.object(graph, "get_embedding", side_effect=fake_emb), patch.object(
            graph, "_index_settings", return_value={"knn_k": 1, "entity_k": 6, "generic_frac": 1.0}
        ):
            ids, edges = graph.build_graph(self.conn)

        idx = {cid: i for i, cid in enumerate(ids)}
        edge_set = {(i, j) for i, j, _ in edges}
        rare_pairs = [
            (min(idx[f"r{a}"], idx[f"r{b}"]), max(idx[f"r{a}"], idx[f"r{b}"]))
            for a in range(4)
            for b in range(a + 1, 4)
        ]
        for p in rare_pairs:
            self.assertIn(p, edge_set)

    def test_normalization_avoids_negative_shift_and_outlier_squash(self) -> None:
        # Create one outlier pair sharing 8 rare tags, and 20 normal pairs sharing 1 tag,
        # plus orthogonal/opposite cards so we verify e_n is clamped at 0 and c_n uses p95 cap.
        vecs: dict[str, list[float]] = {}
        rare_tags = [f"rare{k}" for k in range(8)]
        self._add_card("out0", "out0", [*rare_tags, "norm"])
        self._add_card("out1", "out1", [*rare_tags, "norm"])
        vecs["out0"] = [1.0, 0.1, 0.0, 0.0]
        vecs["out1"] = [1.0, 0.11, 0.0, 0.0]

        for i in range(10):
            cid = f"n{i}"
            self._add_card(cid, cid, ["norm"])
            vecs[cid] = [0.0, 1.0, 0.02 * i, 0.0]
        for i in range(4):
            cid = f"opp{i}"
            self._add_card(cid, cid, ["opp"])
            vecs[cid] = [-1.0, -0.5, 0.0, 0.02 * i]
        self.conn.commit()

        def fake_emb(text: str, _backend: str = "", _model: str = "") -> list[float]:
            return vecs[text.splitlines()[0].strip()]

        with patch.object(graph, "get_embedding", side_effect=fake_emb), patch.object(
            graph, "_index_settings", return_value={"knn_k": 2, "entity_k": 6, "generic_frac": 1.0}
        ):
            ids, edges = graph.build_graph(self.conn)

        idx = {cid: i for i, cid in enumerate(ids)}
        w_map = {(i, j): w for i, j, w in edges}
        # Normal co-occurring pair (n0, n1) has cos > 0 and c_n = 1.0 via p95 cap
        # (not squashed toward 0 by the 8-rare-tag outlier pair).
        p_norm = (min(idx["n0"], idx["n1"]), max(idx["n0"], idx["n1"]))
        p_out = (min(idx["out0"], idx["out1"]), max(idx["out0"], idx["out1"]))
        self.assertGreater(w_map[p_norm], 1.15)
        self.assertLessEqual(w_map[p_out], 2.0)

    def test_graph_build_edges_sorted_deterministic(self) -> None:
        vecs = {
            f"c{i}": [1.0 if i < 3 else -1.0, 0.1 * i, 0.0, 0.0]
            for i in range(6)
        }
        for cid in vecs:
            self._add_card(cid, cid, ["t1"] if cid < "c3" else ["t2"])
        self.conn.commit()

        with patch.object(
            graph,
            "get_embedding",
            side_effect=lambda text, _b="", _m="": vecs[text.splitlines()[0].strip()],
        ), patch.object(
            graph,
            "_index_settings",
            return_value={"knn_k": 2, "entity_k": 3, "generic_frac": 1.0},
        ):
            _ids, edges = graph.build_graph(self.conn)

        pairs = [(i, j) for i, j, _ in edges]
        self.assertEqual(pairs, sorted(pairs))
        self.assertTrue(all(i < j for i, j in pairs))


if __name__ == "__main__":
    unittest.main()
