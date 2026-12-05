"""Entity judge output must cover the full batch before any mapping is written."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
from config import resolve_model_profile  # noqa: E402
from entity_resolve import _judge, _parse_judge_output  # noqa: E402


class _FakeJudge:
    name = "fake:judge"

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    def run(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.responses.pop(0)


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
        import json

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


if __name__ == "__main__":
    unittest.main()
