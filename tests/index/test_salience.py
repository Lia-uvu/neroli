"""Unit tests for Jev NONE-sentinel zero-sum salience peeling and MLX scorer."""
from __future__ import annotations

import http.client
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import salience  # noqa: E402


def _make_card(card_id: str, ts: str, headline: str) -> dict:
    return {
        "card_id": card_id,
        "session_id": "s1",
        "turns": [1, 2],
        "headline": headline,
        "share": headline,
        "private": "",
        "timestamp": ts,
        "room": "den",
        "tags": [],
        "source": "porch",
    }


def _slice_nested(data, indices):
    if not indices:
        return data
    head, *tail = indices
    if isinstance(head, slice):
        sliced = data[head]
        return [_slice_nested(x, tail) for x in sliced] if tail else sliced
    if isinstance(head, list):
        picked = [data[i] for i in head]
        return [_slice_nested(x, tail) for x in picked] if tail else picked
    elem = data[head]
    return _slice_nested(elem, tail) if tail else elem


class _FakeTensor:
    """Minimal array stub supporting slicing, astype, indexing, and tolist()."""

    def __init__(self, data) -> None:
        self.data = data

    def astype(self, _dtype):
        return self

    def __getitem__(self, item):
        if isinstance(item, tuple):
            return _FakeTensor(_slice_nested(self.data, item))
        if isinstance(item, slice):
            return _FakeTensor(self.data[item])
        if isinstance(item, list):
            return _FakeTensor([self.data[i] for i in item])
        return _FakeTensor(self.data[item])

    def tolist(self):
        return list(self.data)


class _FakeMx:
    float32 = "float32"

    def __init__(self) -> None:
        self.eval_calls: list[object] = []
        self.clear_calls = 0

    @staticmethod
    def array(val):
        return val

    def eval(self, *args) -> None:
        self.eval_calls.append(args)

    def clear_cache(self) -> None:
        self.clear_calls += 1


class KVCache:
    def __init__(self, offset: int = 0) -> None:
        self.keys = [["k"]]
        self.values = [["v"]]
        self.offset = offset

    @property
    def state(self):
        return (self.keys, self.values, self.offset)


class ArraysCache:
    def __init__(self, vals=None) -> None:
        self.cache = list(vals) if vals is not None else [None, None]
        self.left_padding = None
        self.lengths = None

    @property
    def state(self):
        return (self.cache, self.left_padding, self.lengths)


class RotatingKVCache:
    def __init__(self, offset: int = 0) -> None:
        self.keys = [["rk"]]
        self.values = [["rv"]]
        self.offset = offset
        self.history = ["init"]

    @property
    def state(self):
        return (self.keys, self.values, self.offset)


class SaliencePeelingTest(unittest.TestCase):
    def test_peel_dynamic_stop_and_log_odds(self) -> None:
        cards = [
            {"card_id": "c#1", "timestamp": "2026-08-01T10:00:00Z", "headline": "A", "share": ""},
            {"card_id": "c#2", "timestamp": "2026-08-02T10:00:00Z", "headline": "B", "share": ""},
            {"card_id": "c#3", "timestamp": "2026-08-03T10:00:00Z", "headline": "C", "share": ""},
        ]

        # Round 1 picks c2 (0.60 > NONE=0.10); Round 2 NONE wins (0.50 > c1=0.30 > c3=0.20)
        def scorer(_sum, _cards, _picked, remaining, round_no):
            if round_no == 1:
                return {"NONE": 0.10, "c1": 0.20, "c2": 0.60, "c3": 0.10}
            self.assertEqual(remaining, [1, 3])
            return {"NONE": 0.50, "c1": 0.30, "c3": 0.20}

        recs = salience.peel_cluster_salience("test", cards, scorer, max_rounds=5)
        self.assertEqual([r["card_id"] for r in recs], ["c#1", "c#2", "c#3"])
        self.assertEqual([r["is_key"] for r in recs], [0, 1, 0])
        self.assertEqual(recs[1]["pick_round"], 1)
        self.assertAlmostEqual(recs[1]["salience"], math.log(0.60 / 0.10), places=5)
        self.assertAlmostEqual(recs[0]["salience"], math.log(0.30 / 0.50), places=5)
        self.assertAlmostEqual(recs[2]["salience"], math.log(0.20 / 0.50), places=5)

    def test_peel_zero_keys_when_none_wins_round_one(self) -> None:
        cards = [
            {"card_id": "c#1", "timestamp": "2026-08-01", "headline": "A", "share": ""},
            {"card_id": "c#2", "timestamp": "2026-08-02", "headline": "B", "share": ""},
        ]
        recs = salience.peel_cluster_salience(
            "filler", cards, lambda *_: {"NONE": 0.60, "c1": 0.25, "c2": 0.15}
        )
        self.assertTrue(all(r["is_key"] == 0 and r["salience"] < 0 for r in recs))

    def test_incremental_candidate_clusters_and_upsert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "sal.db")
            try:
                for i in range(1, 5):
                    db.insert_card(conn, _make_card(f"c#{i}", f"2026-08-0{i}T10:00:00Z", f"h{i}"))
                conn.execute(
                    "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('cl1', 'S', NULL, 1)"
                )
                for i in range(1, 5):
                    conn.execute(
                        "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'cl1', 'primary')",
                        (f"c#{i}",),
                    )
                conn.commit()

                self.assertEqual(len(salience.candidate_clusters(conn, min_size=4)), 1)

                class _ScorerWithRelease:
                    def __init__(self) -> None:
                        self.released = 0

                    def __call__(self, *args):
                        return {"NONE": 0.50, "c1": 0.10, "c2": 0.20, "c3": 0.10, "c4": 0.10}

                    def release_cache(self) -> None:
                        self.released += 1

                scorer = _ScorerWithRelease()
                stats = salience.score_clusters(
                    conn,
                    scorer,
                    min_size=4,
                    model_name="mock-jev",
                )
                self.assertEqual(
                    stats,
                    {"clusters_scored": 1, "cards_scored": 4, "key_cards": 0, "pruned_stale": 0},
                )
                self.assertEqual(scorer.released, 1)
                # Second incremental pass skips already-scored cluster unless force=True
                self.assertEqual(salience.candidate_clusters(conn, min_size=4), [])
                self.assertEqual(len(salience.candidate_clusters(conn, min_size=4, force=True)), 1)
            finally:
                conn.close()

    def test_full_force_run_prunes_stale_rows_while_partial_limit_does_not(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "sal_prune.db")
            try:
                for cl_id, count, prefix in (("c1", 4, "a"), ("c2", 4, "b"), ("c_small", 2, "s")):
                    conn.execute(
                        "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES (?, ?, NULL, 1)",
                        (cl_id, prefix),
                    )
                    for i in range(1, count + 1):
                        cid = f"{prefix}#{i}"
                        db.insert_card(conn, _make_card(cid, f"2026-08-0{i}T10:00:00Z", cid))
                        conn.execute(
                            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
                            (cid, cl_id),
                        )
                # Pre-existing stale salience rows for c_small cards and an unclustered card
                db.insert_card(conn, _make_card("orphan#1", "2026-08-01T10:00:00Z", "orphan"))
                for stale_id in ("s#1", "s#2", "orphan#1", "a#1"):
                    conn.execute(
                        "INSERT INTO card_salience (card_id, salience, is_key, pick_round, cluster_size, model) VALUES (?, 0.1, 0, NULL, 5, 'old')",
                        (stale_id,),
                    )
                conn.commit()

                noop_scorer = lambda *_: {"NONE": 0.9, **{f"c{i}": 0.01 for i in range(1, 5)}}

                # Partial force run (limit=1) must NOT prune other clusters/cards
                partial = salience.score_clusters(
                    conn, noop_scorer, min_size=4, limit=1, force=True, model_name="m"
                )
                self.assertEqual(partial["clusters_scored"], 1)
                self.assertEqual(partial["pruned_stale"], 0)
                rem_after_partial = {
                    r[0] for r in conn.execute("SELECT card_id FROM card_salience").fetchall()
                }
                self.assertIn("orphan#1", rem_after_partial)
                self.assertIn("s#1", rem_after_partial)

                # Incremental run (force=False) must NOT prune stale rows
                inc = salience.score_clusters(
                    conn, noop_scorer, min_size=4, force=False, model_name="m"
                )
                self.assertEqual(inc["pruned_stale"], 0)

                # Full unbounded force run prunes stale rows outside valid >=min_size leaves
                full = salience.score_clusters(
                    conn, noop_scorer, min_size=4, limit=0, force=True, model_name="m"
                )
                self.assertEqual(full["clusters_scored"], 2)
                self.assertEqual(full["cards_scored"], 8)
                self.assertEqual(full["pruned_stale"], 3)
                rem_after_full = {
                    r[0] for r in conn.execute("SELECT card_id FROM card_salience").fetchall()
                }
                self.assertEqual(
                    rem_after_full,
                    {"a#1", "a#2", "a#3", "a#4", "b#1", "b#2", "b#3", "b#4"},
                )
            finally:
                conn.close()

    def test_score_clusters_snapshots_clusters_before_scoring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "sal_snap.db")
            try:
                for cl_id, prefix, day in (("c1", "a", 2), ("c2", "b", 1)):
                    conn.execute(
                        "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES (?, ?, NULL, 1)",
                        (cl_id, prefix),
                    )
                    for i in range(1, 5):
                        cid = f"{prefix}#{i}"
                        db.insert_card(conn, _make_card(cid, f"2026-08-0{day}T10:00:00Z", cid))
                        conn.execute(
                            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
                            (cid, cl_id),
                        )
                conn.commit()

                mutated = False

                def mutating_scorer(*_args):
                    nonlocal mutated
                    if not mutated:
                        mutated = True
                        # Simulate concurrent rebuild_index wiping clusters mid-run
                        conn.execute("DELETE FROM cluster_members")
                        conn.execute("DELETE FROM clusters")
                        conn.commit()
                    return {"NONE": 0.9, "c1": 0.03, "c2": 0.03, "c3": 0.02, "c4": 0.02}

                stats = salience.score_clusters(
                    conn, mutating_scorer, min_size=4, force=True, model_name="m"
                )
                self.assertEqual(stats["clusters_scored"], 2)
                self.assertEqual(stats["cards_scored"], 8)
                self.assertEqual(stats["pruned_stale"], 0)
            finally:
                conn.close()


class ResolveBackboneHeadTest(unittest.TestCase):
    def test_vlm_wrapped_tied_embeddings(self) -> None:
        emb = SimpleNamespace(as_linear=lambda h: ("tied", h))

        class _BB:
            embed_tokens = emb

            def __call__(self, *a, **k):
                return None

        bb = _BB()
        lm = SimpleNamespace(
            model=bb,
            args=SimpleNamespace(tie_word_embeddings=True),
            sharding_group=None,
        )
        vlm = SimpleNamespace(language_model=lm)
        got_bb, got_head = salience.resolve_backbone_and_head(vlm)
        self.assertIs(got_bb, bb)
        self.assertEqual(got_head("h"), ("tied", "h"))

    def test_plain_text_untied_lm_head(self) -> None:
        class _BB:
            embed_tokens = SimpleNamespace()

            def __call__(self, *a, **k):
                return None

        bb = _BB()
        model = SimpleNamespace(
            model=bb,
            lm_head=lambda h: ("untied", h),
            args=SimpleNamespace(tie_word_embeddings=False),
            sharding_group=None,
        )
        got_bb, got_head = salience.resolve_backbone_and_head(model)
        self.assertIs(got_bb, bb)
        self.assertEqual(got_head("h"), ("untied", "h"))

    def test_sharded_or_unknown_returns_none(self) -> None:
        class _BB:
            embed_tokens = SimpleNamespace(as_linear=lambda h: h)

            def __call__(self, *a, **k):
                return None

        sharded = SimpleNamespace(
            model=_BB(),
            args=SimpleNamespace(tie_word_embeddings=True),
            sharding_group="group0",
        )
        self.assertEqual(salience.resolve_backbone_and_head(sharded), (None, None))
        self.assertEqual(salience.resolve_backbone_and_head(object()), (None, None))


class CacheSnapshotRestoreTest(unittest.TestCase):
    def test_snapshot_and_restore_kv_arrays_and_fallback(self) -> None:
        kv = KVCache(offset=128)
        arr = ArraysCache(["conv0", "ssm0"])
        rot = RotatingKVCache(offset=64)
        cache = [kv, arr, rot]

        orig_keys = kv.keys
        orig_values = kv.values
        snap = salience.snapshot_cache(cache)

        # Simulate suffix forward mutating all three caches (including MLX slice-update rebinding)
        kv.keys = [["k_dirty"]]
        kv.values = [["v_dirty"]]
        kv.offset = 240
        arr.cache[0] = "conv_dirty"
        arr.cache[1] = "ssm_dirty"
        arr.left_padding = [1]
        arr.lengths = [10]
        rot.offset = 99
        rot.history.append("dirty")

        salience.restore_cache(cache, snap)

        self.assertIs(cache[0], kv)
        self.assertIs(cache[0].keys, orig_keys)
        self.assertIs(cache[0].values, orig_values)
        self.assertEqual(cache[0].offset, 128)
        self.assertIs(cache[1], arr)
        self.assertEqual(cache[1].cache, ["conv0", "ssm0"])
        self.assertIsNone(cache[1].left_padding)
        self.assertIsNone(cache[1].lengths)
        # Fallback deepcopy replaced rotating cache cleanly without mutating snapshot
        self.assertEqual(cache[2].offset, 64)
        self.assertEqual(cache[2].history, ["init"])


class ChoiceSuffixFormattingTest(unittest.TestCase):
    def test_extract_and_build_suffix_with_mock_render(self) -> None:
        def fake_render(_proc, state, questions, labels, _style):
            prefix = f"<user>{state}\n"
            out = {}
            for qid, q in questions.items():
                if q["type"] == "noul":
                    out[qid] = (f"{prefix}NOUL", ["false", "true"])
                else:
                    crit = q["criteria"]
                    keys = list(crit.keys())
                    lines = "".join(f"{labels[i]}. {k}: {crit[k]}\n" for i, k in enumerate(keys))
                    instr = q["instructions"]
                    out[qid] = (
                        f"{prefix}Question: {instr}\nOptions:\n{lines.rstrip()}<end><ans>",
                        keys,
                    )
            return prefix, out, []

        ending = salience.extract_chat_ending(
            None, ["A", "B", "C"], render_fn=fake_render, answer_str="<ans>"
        )
        self.assertEqual(ending, "<end>")

        crit = {"NONE": "无转折", "c1": "卡片 [1]"}
        suffix, keys = salience.build_choice_suffix(
            "请选：", crit, ["A", "B", "C"], ending, "<ans>"
        )
        self.assertEqual(keys, ["NONE", "c1"])
        _, prompts, _ = fake_render(
            None,
            "S",
            {"pick": {"type": "choice", "instructions": "请选：", "criteria": crit}},
            ["A", "B", "C"],
            "chat",
        )
        full, _ = prompts["pick"]
        self.assertEqual(full, "<user>S\n" + suffix)

    def test_extract_and_build_suffix_matches_real_llm2jev_when_available(self) -> None:
        try:
            from llm2jev.prompt import ANSWER, render
        except ImportError:
            self.skipTest("llm2jev not installed in this Python environment")

        class _MockTok:
            @staticmethod
            def apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False):
                parts = [f"<|{m['role']}|>{m['content']}<|end|>" for m in msgs]
                if add_generation_prompt:
                    parts.append("<|assistant|><think></think>")
                return "".join(parts)

        labels = ["A", "B", "C", "D"]
        ending = salience.extract_chat_ending(
            _MockTok(), labels, render_fn=render, answer_str=ANSWER
        )
        self.assertIsNotNone(ending)
        crit = {"NONE": "无", "c1": "卡片1", "c2": "卡片2"}
        prefix, prompts, _ = render(
            _MockTok(),
            "时间线内容",
            {"pick": {"type": "choice", "instructions": "选出核心：", "criteria": crit}},
            labels,
            "chat",
        )
        suffix, keys = salience.build_choice_suffix("选出核心：", crit, labels, ending, ANSWER)
        self.assertEqual(keys, prompts["pick"][1])
        self.assertEqual(prefix + suffix, prompts["pick"][0])


class MlxScorerLogicTest(unittest.TestCase):
    def _build_fake_scorer(self, *, prefill_step_size: int | None = 3072):
        mx = _FakeMx()
        backbone_calls: list[list[int]] = []
        head_calls: list[int] = []

        class _Proc:
            @staticmethod
            def encode(text: str, add_special_tokens: bool = False) -> list[int]:
                return [ord(ch) for ch in text]

        def fake_render(_proc, state, questions, labels, _style):
            prefix = f"<p>{state}</p>"
            out = {}
            for qid, q in questions.items():
                if q["type"] == "noul":
                    out[qid] = (prefix, ["false", "true"])
                else:
                    crit = q["criteria"]
                    keys = list(crit.keys())
                    lines = "".join(f"{labels[i]}. {k}: {crit[k]}\n" for i, k in enumerate(keys))
                    out[qid] = (
                        f"{prefix}Question: {q['instructions']}\nOptions:\n{lines.rstrip()}<end><ans>",
                        keys,
                    )
            return prefix, out, []

        def fake_backbone(toks_batch, cache=None):
            toks = toks_batch[0]
            backbone_calls.append(list(toks))
            cache[0].offset += len(toks)
            cache[1].cache = [f"s@{cache[0].offset}", f"v@{cache[0].offset}"]
            seq = [[float(cache[0].offset), float(len(toks))] for _ in toks]
            return _FakeTensor([seq])

        def fake_head(last_hidden):
            self.assertEqual(len(last_hidden.data), 1)
            self.assertEqual(len(last_hidden.data[0]), 1)
            head_calls.append(len(last_hidden.data[0]))
            return _FakeTensor([[[5.0, 0.1, 0.2, 0.3]]])

        def fake_softmax(vals, temp=1.0):
            pk = max(vals)
            w = [math.exp((v - pk) / temp) for v in vals]
            s = sum(w)
            return [x / s for x in w]

        scorer = salience.MlxSentinelScorer.__new__(salience.MlxSentinelScorer)
        scorer.model_path = "mock-model"
        scorer.temperature = 1.0
        scorer.cache_limit_mb = 64
        scorer.prefill_step_size = prefill_step_size
        scorer._mx = mx
        scorer._make_prompt_cache = lambda _m: [KVCache(0), ArraysCache()]
        scorer._render = fake_render
        scorer._answer = "<ans>"
        scorer._softmax = fake_softmax
        scorer.proc = _Proc()
        scorer.labels = ["A", "B", "C", "D"]
        scorer.label_ids = [0, 1, 2, 3]
        scorer._label_ids_mx = [0, 1, 2, 3]
        scorer.model = SimpleNamespace(name="mock")
        scorer._backbone = fake_backbone
        scorer._head_fn = fake_head
        scorer._ending = "<end>"
        scorer._prev_cache_limit = None
        scorer._cached_key = None
        scorer._cached_state = ""
        scorer._cached_prefix = ""
        scorer._base_cache = None
        scorer._base_snapshot = None
        return scorer, backbone_calls, head_calls, mx

    def test_prefix_reuse_single_token_head_and_peeling(self) -> None:
        scorer, bb_calls, head_calls, mx = self._build_fake_scorer()
        cards = [
            {"card_id": "c#1", "timestamp": "2026-08-01", "room": "den", "headline": "H1", "share": "S1"},
            {"card_id": "c#2", "timestamp": "2026-08-02", "room": "den", "headline": "H2", "share": "S2"},
            {"card_id": "c#3", "timestamp": "2026-08-03", "room": "den", "headline": "H3", "share": "S3"},
        ]

        round_seen: list[int] = []

        def round_aware_head(last_hidden):
            self.assertEqual(len(last_hidden.data[0]), 1)
            head_calls.append(1)
            idx = len(round_seen)
            round_seen.append(idx)
            if idx == 0:
                return _FakeTensor([[[0.0, 0.5, 4.0, 0.1]]])
            return _FakeTensor([[[4.0, 0.2, 0.1, 0.0]]])

        scorer._head_fn = round_aware_head

        recs = salience.peel_cluster_salience("事件主题", cards, scorer, max_rounds=5)

        self.assertEqual(len(bb_calls), 3)
        self.assertEqual(head_calls, [1, 1])
        prefix_len = len(bb_calls[0])
        self.assertEqual(scorer._base_cache[0].offset, prefix_len)

        self.assertEqual([r["is_key"] for r in recs], [0, 1, 0])
        self.assertEqual(recs[1]["pick_round"], 1)
        self.assertAlmostEqual(recs[1]["salience"], 4.0, places=5)
        self.assertLess(recs[0]["salience"], 0.0)
        self.assertLess(recs[2]["salience"], 0.0)

        scorer.release_cache()
        self.assertEqual(mx.clear_calls, 1)
        self.assertIsNone(scorer._base_cache)

    def test_chunked_prefill_splits_only_above_step_size(self) -> None:
        scorer, bb_calls, head_calls, _mx = self._build_fake_scorer(prefill_step_size=50)
        cards = [
            {"card_id": f"c#{i}", "timestamp": "2026-08-01", "room": "den", "headline": f"Headline {i}", "share": "Long share text " * 3}
            for i in range(1, 5)
        ]
        dist = scorer("主题", cards, [], [1, 2, 3, 4], 1)
        self.assertIn("NONE", dist)
        self.assertGreater(len(bb_calls), 2)
        self.assertTrue(all(len(c) <= 50 for c in bb_calls))
        self.assertEqual(head_calls, [1])


class ApiNoulAndFingerprintTests(unittest.TestCase):
    def test_format_separates_share_from_private_and_fingerprint_tracks_both(self) -> None:
        cards = [
            {
                "card_id": "c1",
                "timestamp": "2026-12-01T10:00:00Z",
                "room": "den",
                "headline": "情绪崩溃",
                "share": "",
                "private": "深夜哭诉有轻生念头",
            },
            {
                "card_id": "c2",
                "timestamp": "2026-12-02T10:00:00Z",
                "room": "den",
                "headline": "定下约定",
                "share": "约好每晚报平安",
                "private": "补充细节",
            },
        ]
        rendered = salience.format_cluster_state("情绪与约定", cards)
        self.assertIn("[1] 2026-12-01 (den) 情绪崩溃｜private: 深夜哭诉有轻生念头", rendered)
        self.assertIn(
            "[2] 2026-12-02 (den) 定下约定｜share: 约好每晚报平安 ｜ private: 补充细节",
            rendered,
        )

        fp1 = salience.cluster_fingerprint(
            cards, model_name="api:deepseek-flash", key_threshold=1.0
        )
        cards_edited = [dict(cards[0], private="改了私有内容"), cards[1]]
        fp2 = salience.cluster_fingerprint(
            cards_edited, model_name="api:deepseek-flash", key_threshold=1.0
        )
        self.assertNotEqual(fp1, fp2)

    def test_extract_log_odds_handles_case_variants_and_missing_side(self) -> None:
        resp_both = {
            "choices": [
                {
                    "logprobs": {
                        "content": [
                            {
                                "top_logprobs": [
                                    {"token": "Yes", "logprob": -0.1},
                                    {"token": " yes", "logprob": -3.0},
                                    {"token": "No", "logprob": -2.5},
                                    {"token": "other", "logprob": -9999.0},
                                ]
                            }
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 1000},
        }
        lo, p_toks, h_toks = salience.ApiNoulScorer.extract_log_odds(resp_both)
        expected_yes = math.log(math.exp(-0.1) + math.exp(-3.0))
        self.assertAlmostEqual(lo, expected_yes - (-2.5), places=6)
        self.assertEqual((p_toks, h_toks), (1200, 1000))

        resp_no_only = {
            "choices": [
                {
                    "logprobs": {
                        "content": [
                            {
                                "top_logprobs": [
                                    {"token": "No", "logprob": -0.01},
                                    {"token": "是", "logprob": -11.0},
                                    {"token": "Yes", "logprob": -9999.0},
                                ]
                            }
                        ]
                    }
                }
            ]
        }
        lo_no, _, _ = salience.ApiNoulScorer.extract_log_odds(resp_no_only)
        # floor_lp = min(-0.01, -11.0) - 1.0 = -12.0; lo = -12.0 - (-0.01)
        self.assertAlmostEqual(lo_no, -11.99, places=6)

    def test_score_cluster_shared_prefix_dual_axis(self) -> None:
        scorer = salience.ApiNoulScorer(
            model="deepseek-flash", api_key="test-key", max_workers=2
        )
        call_order: list[tuple[str, int]] = []
        seen_sys_prompts: set[str] = set()
        # 7 cards; all 7 run Axis A + Axis B on the shared system prefix (14 calls total).
        # 6 cards clear threshold (>= 1.0) across Axis A and Axis B (verifying no cap at 5).
        axis_a_logits = {
            1: (math.log(0.92), math.log(0.08)),  # +2.44 -> share key
            2: (math.log(0.20), math.log(0.80)),  # -1.39 -> Axis B also fails -> non-key
            3: (math.log(0.99), math.log(0.01)),  # +4.60 -> share key (rank 1)
            4: (math.log(0.90), math.log(0.10)),  # +2.20 -> both pass -> stays share key
            5: (math.log(0.10), math.log(0.90)),  # -2.20 -> Axis B passes (+3.48) -> private key
            6: (math.log(0.12), math.log(0.88)),  # -1.99 -> Axis B passes (+2.60) with empty private -> share key
            7: (math.log(0.15), math.log(0.85)),  # -1.73 -> Axis B passes (+2.94) -> private key
        }
        axis_b_logits = {
            1: (math.log(0.05), math.log(0.95)),  # -2.94
            2: (math.log(0.10), math.log(0.90)),  # -2.20
            3: (math.log(0.02), math.log(0.98)),  # -3.89
            4: (math.log(0.95), math.log(0.05)),  # +2.94 -> Axis A already passed -> share, sal=max
            5: (math.log(0.97), math.log(0.03)),  # +3.48 -> private key
            6: (math.log(0.93), math.log(0.07)),  # +2.59 -> empty private -> share key
            7: (math.log(0.95), math.log(0.05)),  # +2.94 -> private key
        }

        def fake_post(payload: dict) -> dict:
            sys_msg = payload["messages"][0]["content"]
            user_msg = payload["messages"][1]["content"]
            idx = int(user_msg.split("[")[1].split("]")[0])
            is_axis_b = "关系转折与严重危机判断" in user_msg
            seen_sys_prompts.add(sys_msg)
            self.assertIn("share: S1", sys_msg)
            self.assertIn("private: P5", sys_msg)
            call_order.append(("B" if is_axis_b else "A", idx))
            first_call = len(call_order) == 1
            if is_axis_b:
                self.assertNotIn("里程碑", user_msg)
                ly, ln = axis_b_logits[idx]
            else:
                self.assertIn("公开层里程碑判断", user_msg)
                self.assertNotIn("严重情绪危机", user_msg)
                ly, ln = axis_a_logits[idx]
            return {
                "choices": [
                    {
                        "logprobs": {
                            "content": [
                                {
                                    "top_logprobs": [
                                        {"token": "Yes", "logprob": ly},
                                        {"token": "No", "logprob": ln},
                                    ]
                                }
                            ]
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 500,
                    "prompt_cache_hit_tokens": 0 if first_call else 450,
                },
            }

        scorer._post_json = fake_post  # type: ignore[method-assign]
        cards = [
            {
                "card_id": f"c{i}",
                "timestamp": f"2026-12-0{i}",
                "room": "den",
                "headline": f"H{i}",
                "share": f"S{i}",
                "private": f"P{i}" if i in (2, 4, 5, 7) else "",
            }
            for i in range(1, 8)
        ]
        recs = scorer.score_cluster("主题", cards, key_threshold=1.0)
        self.assertEqual(len(seen_sys_prompts), 1)
        self.assertEqual(call_order[0], ("A", 1))
        self.assertEqual(scorer.calls, 14)
        self.assertEqual(scorer.prompt_tokens, 7000)
        self.assertEqual(scorer.cache_hit_tokens, 13 * 450)

        by_id = {r["card_id"]: r for r in recs}
        self.assertEqual(sum(r["is_key"] for r in recs), 6)
        self.assertEqual(by_id["c3"]["is_key"], 1)
        self.assertEqual(by_id["c3"]["pick_round"], 1)
        self.assertEqual(by_id["c3"]["key_scope"], "share")

        # c4 cleared both A (+2.20) and B (+2.94) -> visible in share with max score
        self.assertEqual(by_id["c4"]["is_key"], 1)
        self.assertEqual(by_id["c4"]["key_scope"], "share")
        self.assertAlmostEqual(by_id["c4"]["salience"], math.log(0.95 / 0.05), places=5)

        # c5 and c7 failed A, cleared B -> private key
        self.assertEqual(by_id["c5"]["is_key"], 1)
        self.assertEqual(by_id["c5"]["key_scope"], "private")
        self.assertEqual(by_id["c7"]["is_key"], 1)
        self.assertEqual(by_id["c7"]["key_scope"], "private")

        # c6 failed A, cleared B, but has empty private -> key_scope stays share
        self.assertEqual(by_id["c6"]["is_key"], 1)
        self.assertEqual(by_id["c6"]["key_scope"], "share")

        # c2 failed both -> non-key, salience from Axis A
        self.assertEqual(by_id["c2"]["is_key"], 0)
        self.assertEqual(by_id["c2"]["key_scope"], "share")
        self.assertAlmostEqual(by_id["c2"]["salience"], math.log(0.20 / 0.80), places=5)

    def test_changed_only_skips_unchanged_and_rescores_on_member_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.db"
            fp_path = Path(tmp) / "fps.json"
            conn = db.connect(db_path)
            try:
                cards = [
                    _make_card(f"a#{i}", f"2026-12-0{i}T10:00:00Z", f"A{i}")
                    for i in range(1, 6)
                ] + [
                    _make_card(f"b#{i}", f"2026-12-0{i}T10:00:00Z", f"B{i}")
                    for i in range(1, 5)
                ]
                for c in cards:
                    db.insert_card(conn, c)
                for cid in ("cl_a", "cl_b"):
                    conn.execute(
                        "INSERT INTO clusters (cluster_id, summary) VALUES (?, ?)",
                        (cid, cid),
                    )
                for i in range(1, 6):
                    conn.execute(
                        "INSERT INTO cluster_members (cluster_id, card_id, role) VALUES (?, ?, 'primary')",
                        ("cl_a", f"a#{i}"),
                    )
                for i in range(1, 5):
                    conn.execute(
                        "INSERT INTO cluster_members (cluster_id, card_id, role) VALUES (?, ?, 'primary')",
                        ("cl_b", f"b#{i}"),
                    )
                conn.commit()

                scored_summaries: list[str] = []

                class FakeApiScorer:
                    def score_cluster(self, summary, cl_cards, *, key_threshold=1.0, max_keys=5):
                        scored_summaries.append(summary)
                        return [
                            {
                                "card_id": c["card_id"],
                                "salience": 2.5 if i == 0 else -1.5,
                                "is_key": 1 if i == 0 else 0,
                                "pick_round": 1 if i == 0 else None,
                                "cluster_size": len(cl_cards),
                            }
                            for i, c in enumerate(cl_cards)
                        ]

                scorer = FakeApiScorer()
                st1 = salience.score_clusters(
                    conn,
                    scorer,
                    min_size=4,
                    model_name="api:deepseek-flash",
                    changed_only=True,
                    fingerprint_path=fp_path,
                    cluster_workers=2,
                )
                self.assertEqual(st1["clusters_scored"], 2)
                self.assertEqual(st1["clusters_skipped"], 0)
                self.assertEqual(len(scored_summaries), 2)

                # Even if Leiden renumbers cl_a -> cl_a_new with identical members, it still skips!
                conn.execute("DELETE FROM clusters WHERE cluster_id='cl_a'")
                conn.execute("DELETE FROM cluster_members WHERE cluster_id='cl_a'")
                conn.execute("INSERT INTO clusters (cluster_id, summary) VALUES ('cl_a_new', 'cl_a_new')")
                for i in range(1, 6):
                    conn.execute(
                        "INSERT INTO cluster_members (cluster_id, card_id, role) VALUES ('cl_a_new', ?, 'primary')",
                        (f"a#{i}",),
                    )
                conn.commit()

                scored_summaries.clear()
                st2 = salience.score_clusters(
                    conn,
                    scorer,
                    min_size=4,
                    model_name="api:deepseek-flash",
                    changed_only=True,
                    fingerprint_path=fp_path,
                    cluster_workers=2,
                )
                self.assertEqual(st2["clusters_scored"], 0)
                self.assertEqual(st2["clusters_skipped"], 2)

                # Add a 5th card to cl_b and remove a#5 -> both cl_b and cl_a_new rescore, a#5 gets pruned
                c_b5 = _make_card("b#5", "2026-12-09T10:00:00Z", "B5")
                db.insert_card(conn, c_b5)
                conn.execute(
                    "INSERT INTO cluster_members (cluster_id, card_id, role) VALUES ('cl_b', 'b#5', 'primary')"
                )
                conn.execute("DELETE FROM cluster_members WHERE card_id='a#5'")
                conn.commit()

                scored_summaries.clear()
                st3 = salience.score_clusters(
                    conn,
                    scorer,
                    min_size=4,
                    model_name="api:deepseek-flash",
                    changed_only=True,
                    fingerprint_path=fp_path,
                    cluster_workers=2,
                )
                self.assertEqual(st3["clusters_scored"], 2)
                self.assertEqual(st3["pruned_stale"], 1)
                gone = conn.execute(
                    "SELECT 1 FROM card_salience WHERE card_id='a#5'"
                ).fetchone()
                self.assertIsNone(gone)
            finally:
                conn.close()

    def test_post_json_retries_on_remote_disconnected(self) -> None:
        class _FakeResp:
            def __init__(self, payload: dict) -> None:
                self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

            def read(self) -> bytes:
                return self._buf.read()

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        scorer = salience.ApiNoulScorer(
            model="deepseek-flash", api_key="test-key", max_retries=2, backoff_base=0.0
        )
        calls = 0

        def fake_urlopen(_req, timeout=30.0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise http.client.RemoteDisconnected(
                    "Remote end closed connection without response"
                )
            return _FakeResp({"choices": []})

        with patch.object(salience.urllib.request, "urlopen", side_effect=fake_urlopen):
            res = scorer._post_json({"model": "deepseek-flash"})
        self.assertEqual(res, {"choices": []})
        self.assertEqual(calls, 2)

        calls = 0

        def always_disconnect(_req, timeout=30.0):
            nonlocal calls
            calls += 1
            raise http.client.RemoteDisconnected(
                "Remote end closed connection without response"
            )

        with patch.object(salience.urllib.request, "urlopen", side_effect=always_disconnect):
            with self.assertRaises(RuntimeError) as ctx:
                scorer._post_json({"model": "deepseek-flash"})
        self.assertEqual(calls, 3)
        self.assertIn("Remote end closed connection without response", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
