"""Entity judge output must cover the full batch before any mapping is written."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import entity_resolve  # noqa: E402
from config import resolve_model_profile  # noqa: E402
from entity_resolve import (  # noqa: E402
    _judge,
    _judge_batches,
    _parse_judge_output,
    _rank_candidates,
    resolve_new_tags,
    rewash_entities,
)


class _FakeJudge:
    name = "fake:judge"

    def __init__(self, responses: list[str] | callable) -> None:
        self.responses = list(responses) if isinstance(responses, list) else responses
        self.prompts: list[str] = []

    def run(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if callable(self.responses):
            return self.responses(prompt)
        return self.responses.pop(0)


def _norm(vec: list[float]) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32)
    return arr / np.linalg.norm(arr)


def _insert_card(
    conn,
    card_id: str,
    headline: str,
    tags: list[str],
    *,
    ts: str = "2026-12-16T10:00:00+08:00",
) -> None:
    conn.execute(
        "INSERT INTO cards (card_id, session_id, headline, timestamp, room) VALUES (?, 's1', ?, ?, 'greenhouse')",
        (card_id, headline, ts),
    )
    for tag in tags:
        conn.execute("INSERT INTO card_tags (card_id, tag) VALUES (?, ?)", (card_id, tag))


class EntityJudgeParseTest(unittest.TestCase):
    ITEMS = [("求职", ["找工作", "简历"]), ("晨间散步", ["散步"])]

    def test_complete_batch_parses(self):
        out = (
            '[{"tag":"求职","merge_into":"找工作"},'
            '{"tag":"晨间散步","merge_into":null}]'
        )
        self.assertEqual(
            _parse_judge_output(out, self.ITEMS),
            {"求职": "找工作", "晨间散步": None},
        )

    def test_missing_tag_is_hard_failure(self):
        with self.assertRaisesRegex(RuntimeError, "omitted tags"):
            _parse_judge_output(
                '[{"tag":"求职","merge_into":"找工作"}]', self.ITEMS
            )

    def test_invalid_candidate_is_hard_failure(self):
        with self.assertRaisesRegex(RuntimeError, "invalid candidate"):
            _parse_judge_output(
                '[{"tag":"求职","merge_into":"不存在"},'
                '{"tag":"晨间散步","merge_into":null}]',
                self.ITEMS,
            )

    def test_example_config_judge_profile_resolves(self):
        example = json.loads((ROOT / "config" / "settings.example.json").read_text())
        profile = resolve_model_profile("entity_resolve", key="judge_profile", settings=example)
        self.assertEqual(profile.name, example["entity_resolve"]["judge_profile"])
        self.assertEqual(profile.model, "gpt-5.6-luna")


class EntityJudgeRepairTest(unittest.TestCase):
    ITEMS = [
        ("ddl", ["dk", "sdk"]),
        ("slidelive", ["slideslive", "直播"]),
        ("粉红税", ["脸红"]),
    ]

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "resolve.db")
        self.run_id = db.create_pipeline_run(self.conn, "fake:judge", None, [])

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_omitted_tags_are_reasked_and_merged(self):
        judge = _FakeJudge(
            [
                '[{"tag":"ddl","merge_into":null},{"tag":"slidelive","merge_into":"slideslive"}]',
                '[{"tag":"粉红税","merge_into":null}]',
            ]
        )
        verdict = _judge(judge, self.ITEMS, self.conn, self.run_id)
        self.assertEqual(
            verdict,
            {"ddl": None, "slidelive": "slideslive", "粉红税": None},
        )
        self.assertEqual(len(judge.prompts), 2)
        self.assertIn('"粉红税"', judge.prompts[1])
        self.assertNotIn('"ddl"', judge.prompts[1])
        steps = [
            r["step"]
            for r in self.conn.execute(
                "SELECT step FROM model_calls ORDER BY id"
            ).fetchall()
        ]
        self.assertEqual(steps, ["entity_resolve_attempt", "entity_resolve_attempt"])

    def test_persistent_omission_still_fails_after_repairs(self):
        judge = _FakeJudge(
            [
                '[{"tag":"ddl","merge_into":null}]',
                '[{"tag":"slidelive","merge_into":"slideslive"}]',
                "[]",
            ]
        )
        with self.assertRaisesRegex(RuntimeError, "omitted tags: 粉红税"):
            _judge(judge, self.ITEMS, self.conn, self.run_id, max_repairs=2)
        self.assertEqual(len(judge.prompts), 3)

    def test_invalid_candidate_fails_immediately_without_repair(self):
        judge = _FakeJudge(
            [
                '[{"tag":"ddl","merge_into":"不存在"}]',
                '[{"tag":"slidelive","merge_into":"slideslive"},{"tag":"粉红税","merge_into":null}]',
            ]
        )
        with self.assertRaisesRegex(RuntimeError, "invalid candidate"):
            _judge(judge, self.ITEMS, self.conn, self.run_id, max_repairs=2)
        self.assertEqual(len(judge.prompts), 1)
        steps = [
            r["step"]
            for r in self.conn.execute(
                "SELECT step FROM model_calls ORDER BY id"
            ).fetchall()
        ]
        self.assertEqual(steps, ["entity_resolve_attempt_error"])

    def test_context_headlines_included_in_prompt_when_provided(self):
        judge = _FakeJudge(['[{"tag":"求职","merge_into":"找工作"}]'])
        verdict = _judge(
            judge,
            [("求职", ["找工作"])],
            self.conn,
            self.run_id,
            tag_ctx={"求职": ["准备简历和面试"]},
            cand_ctx={"找工作": ["投简历焦虑"]},
        )
        self.assertEqual(verdict, {"求职": "找工作"})
        self.assertIn("准备简历和面试", judge.prompts[0])
        self.assertIn("投简历焦虑", judge.prompts[0])

    def test_judge_batches_splits_chunk_on_invalid_candidate(self):
        judge = _FakeJudge(
            [
                '[{"tag":"google drive","merge_into":null},{"tag":"googledrive","merge_into":"google drive"}]',
                '[{"tag":"google drive","merge_into":null}]',
                '[{"tag":"googledrive","merge_into":null}]',
            ]
        )
        verdict, calls = _judge_batches(
            judge,
            [[("google drive", ["google"]), ("googledrive", ["google"])]],
            self.conn,
            self.run_id,
        )
        self.assertEqual(verdict, {"google drive": None, "googledrive": None})
        self.assertEqual(calls, 3)
        self.assertEqual(len(judge.prompts), 3)

    def test_judge_batches_falls_back_to_null_on_single_item_error(self):
        judge = _FakeJudge(
            [
                '[{"tag":"模型迭代","merge_into":"模型换代"},{"tag":"模型迭代","merge_into":"模型变化"}]',
            ]
        )
        verdict, calls = _judge_batches(
            judge,
            [[("模型迭代", ["模型换代", "模型变化"])]],
            self.conn,
            self.run_id,
        )
        self.assertEqual(verdict, {"模型迭代": None})
        self.assertEqual(calls, 1)


class CandidateRerankTest(unittest.TestCase):
    def test_context_rerank_and_literal_containment(self):
        t_vec = _norm([1.0, 0.0, 0.0, 0.0])
        t_ctx = _norm([0.0, 1.0, 0.0, 0.0])
        e_names = ["噪音词A", "真同义词", "二月母题", "无关词"]
        e_mat = np.vstack([
            _norm([0.85, 0.52, 0.0, 0.0]),  # name_sim 0.85, ctx 0
            _norm([0.78, 0.62, 0.0, 0.0]),  # name_sim 0.78, ctx 1.0
            _norm([0.40, 0.0, 0.91, 0.0]),  # literal substring >= 0.35
            _norm([0.10, 0.0, 0.0, 0.99]),
        ])
        e_ctxs = [
            _norm([0.0, 0.0, 1.0, 0.0]),
            _norm([0.0, 1.0, 0.0, 0.0]),
            _norm([0.0, 0.8, 0.6, 0.0]),
            None,
        ]
        cands = _rank_candidates(
            "二月",
            t_vec,
            t_ctx,
            e_names,
            e_mat,
            e_ctxs,
            cosine_min=0.55,
            recall_k=10,
            top_k=3,
            ctx_weight=0.35,
        )
        self.assertEqual(cands[0], "真同义词")
        self.assertIn("二月母题", cands)
        self.assertNotIn("无关词", cands)


class EntityResolvePipelineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "pipeline.db")

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def _run_with_mocks(self, vecs: dict[str, list[float]], judge: _FakeJudge) -> dict:
        fake_settings = {
            "embedding": {"backend": "api", "model": "BAAI/bge-m3"},
            "entity_resolve": {
                "judge_profile": "fake",
                "cosine_min": 0.55,
                "recall_k": 20,
                "top_k": 8,
                "ctx_weight": 0.25,
                "df1_pair_cosine_min": 0.72,
                "min_df": 2,
                "batch": 12,
                "headline_samples": 2,
                "headline_max_chars": 48,
            },
        }

        def fake_batch(texts, backend="api", model="", **kwargs):
            return {t: vecs[t] for t in texts}

        with (
            mock.patch.object(entity_resolve, "load_settings", return_value=fake_settings),
            mock.patch.object(entity_resolve, "get_embeddings_batch", side_effect=fake_batch),
            mock.patch.object(entity_resolve, "load_vector_index", return_value=None),
            mock.patch.object(entity_resolve, "resolve_model_profile", return_value=object()),
            mock.patch.object(entity_resolve, "build_model_from_profile", return_value=judge),
        ):
            return resolve_new_tags(self.conn)

    def test_wave_collision_deferral_and_df1_merge_and_idempotency(self):
        # 两个 df=2 的同频近义词（无初始实体），加上一个 df=1 的归并词 + 一个孤立 df=1
        _insert_card(self.conn, "c#1", "找工作太焦虑了", ["求职焦虑"])
        _insert_card(self.conn, "c#2", "继续准备简历很焦虑", ["求职焦虑"])
        _insert_card(self.conn, "c#3", "毕业找工作好慌", ["找工作焦虑"])
        _insert_card(self.conn, "c#4", "投简历又被拒", ["找工作焦虑"])
        _insert_card(self.conn, "c#5", "今天担心就业前景", ["就业焦虑"])
        _insert_card(self.conn, "c#6", "晚饭吃了面条", ["晚饭"])
        self.conn.commit()

        vecs = {
            "求职焦虑": [1.0, 0.0, 0.0, 0.0],
            "找工作焦虑": [0.95, 0.31, 0.0, 0.0],  # cos ~ 0.95 -> 波内防碰撞延迟
            "就业焦虑": [0.92, 0.39, 0.0, 0.0],    # df=1 单向归并
            "晚饭": [0.0, 0.0, 1.0, 0.0],          # 孤立 df=1
        }

        def respond(prompt: str) -> str:
            if '1. "求职焦虑"' in prompt:
                return '[{"tag":"求职焦虑","merge_into":"找工作焦虑"}]'
            if '1. "就业焦虑"' in prompt:
                return '[{"tag":"就业焦虑","merge_into":"找工作焦虑"}]'
            raise AssertionError(f"unexpected prompt: {prompt}")

        judge = _FakeJudge(respond)
        res1 = self._run_with_mocks(vecs, judge)
        self.assertEqual(res1["created"], 1)  # 找工作焦虑 (df=2, lexicographically first)
        self.assertEqual(res1["merged"], 1)   # 求职焦虑 -> 找工作焦虑 (deferred across wave)
        self.assertEqual(res1["df1_merged"], 1)  # 就业焦虑 -> 找工作焦虑
        self.assertEqual(res1["df1_checked"], 1)  # 晚饭写入水位
        self.assertGreater(res1["llm_calls"], 0)
        # 确认 headline 语境进了 prompt
        self.assertTrue(any("找工作太焦虑了" in p for p in judge.prompts))
        self.assertTrue(any("毕业找工作好慌" in p for p in judge.prompts))

        # 第二次运行：稳态零 LLM 调用
        judge2 = _FakeJudge([])
        res2 = self._run_with_mocks(vecs, judge2)
        self.assertEqual(res2["llm_calls"], 0)
        self.assertEqual(judge2.prompts, [])

        # 后来加入了新实体「晚餐」(df=2)，应当唤醒已审过的「晚饭」并归并
        _insert_card(self.conn, "c#7", "晚上煮了汤", ["晚餐"])
        _insert_card(self.conn, "c#8", "晚上点了外卖", ["晚餐"])
        self.conn.commit()
        vecs["晚餐"] = [0.0, 0.0, 0.98, 0.2]

        def respond3(prompt: str) -> str:
            if '"晚饭"' in prompt:
                return '[{"tag":"晚饭","merge_into":"晚餐"}]'
            raise AssertionError(f"unexpected prompt: {prompt}")

        judge3 = _FakeJudge(respond3)
        res3 = self._run_with_mocks(vecs, judge3)
        self.assertEqual(res3["created"], 1)
        self.assertEqual(res3["df1_merged"], 1)
        row = self.conn.execute(
            "SELECT e.canonical_name FROM tag_entity_map m JOIN entities e ON e.entity_id = m.entity_id WHERE m.tag = '晚饭'"
        ).fetchone()
        self.assertEqual(row["canonical_name"], "晚餐")

    def test_df1_pair_promotion_and_rewash_preserves_card_tags(self):
        _insert_card(self.conn, "c#1", "担心明年二月期限到了", ["明年二月"])
        _insert_card(self.conn, "c#2", "二月倒计时让人睡不着", ["二月倒计时"])
        _insert_card(self.conn, "c#3", "二月期限压力很大", ["二月期限"])
        _insert_card(self.conn, "c#4", "完全无关的零食记录", ["薯片"])
        self.conn.commit()

        vecs = {
            "明年二月": [1.0, 0.0, 0.0],
            "二月倒计时": [0.96, 0.28, 0.0],
            "二月期限": [0.95, 0.31, 0.0],
            "薯片": [0.0, 0.0, 1.0],
        }

        def respond(prompt: str) -> str:
            self.assertIn("待判小组", prompt)
            return json.dumps(
                [
                    {
                        "group_id": 1,
                        "groups": [
                            {
                                "canonical": "明年二月",
                                "members": ["明年二月", "二月倒计时", "二月期限"],
                            }
                        ],
                    }
                ],
                ensure_ascii=False,
            )

        judge = _FakeJudge(respond)
        res = self._run_with_mocks(vecs, judge)
        self.assertEqual(res["df1_promoted_entities"], 1)
        self.assertEqual(res["df1_promoted_tags"], 3)

        # 再跑一次增量应零调用
        judge_idle = _FakeJudge([])
        res_idle = self._run_with_mocks(vecs, judge_idle)
        self.assertEqual(res_idle["llm_calls"], 0)

        # rewash 清空重建，但不破坏 card_tags 原文
        before_card_tags = self.conn.execute(
            "SELECT card_id, tag FROM card_tags ORDER BY card_id, tag"
        ).fetchall()
        fake_settings = {
            "embedding": {"backend": "api", "model": "BAAI/bge-m3"},
            "entity_resolve": {
                "judge_profile": "fake",
                "cosine_min": 0.55,
                "recall_k": 20,
                "top_k": 8,
                "ctx_weight": 0.25,
                "df1_pair_cosine_min": 0.72,
                "min_df": 2,
                "batch": 12,
                "headline_samples": 2,
                "headline_max_chars": 48,
            },
        }
        with (
            mock.patch.object(entity_resolve, "load_settings", return_value=fake_settings),
            mock.patch.object(entity_resolve, "get_embeddings_batch", side_effect=lambda ts, **kw: {t: vecs[t] for t in ts}),
            mock.patch.object(entity_resolve, "load_vector_index", return_value=None),
            mock.patch.object(entity_resolve, "resolve_model_profile", return_value=object()),
            mock.patch.object(entity_resolve, "build_model_from_profile", return_value=_FakeJudge(respond)),
        ):
            rewash_res = rewash_entities(self.conn)
        self.assertEqual(rewash_res["df1_promoted_entities"], 1)
        after_card_tags = self.conn.execute(
            "SELECT card_id, tag FROM card_tags ORDER BY card_id, tag"
        ).fetchall()
        self.assertEqual([tuple(r) for r in before_card_tags], [tuple(r) for r in after_card_tags])


if __name__ == "__main__":
    unittest.main()
