"""Pure black-box tests for salience_core (zero DB, zero network, millisecond runtime)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import salience_core  # noqa: E402


class SalienceCoreTest(unittest.TestCase):
    def test_peel_cluster_salience_picks_until_none_wins(self) -> None:
        cards = [
            {"card_id": "a#1", "headline": "setup"},
            {"card_id": "a#2", "headline": "pivot"},
            {"card_id": "a#3", "headline": "routine"},
        ]

        def fake_scorer(_summary, _cards, _picked, remaining, round_no):
            if round_no == 1:
                return {"c1": 0.1, "c2": 0.7, "c3": 0.05, "NONE": 0.15}
            return {f"c{i}": 0.1 for i in remaining} | {"NONE": 0.8}

        recs = salience_core.peel_cluster_salience("demo", cards, fake_scorer, max_rounds=5)
        self.assertEqual([r["card_id"] for r in recs], ["a#1", "a#2", "a#3"])
        self.assertEqual([r["is_key"] for r in recs], [0, 1, 0])
        self.assertEqual(recs[1]["pick_round"], 1)
        self.assertGreater(recs[1]["salience"], 0.0)
        self.assertLess(recs[0]["salience"], 0.0)

    def test_combine_dual_axis_scores_respects_private_scope_and_cap(self) -> None:
        cards = [
            {"card_id": "c#1", "timestamp": "2026-01-01", "private": "secret"},
            {"card_id": "c#2", "timestamp": "2026-01-02", "private": ""},
            {"card_id": "c#3", "timestamp": "2026-01-03", "private": "inner"},
        ]
        recs = salience_core.combine_dual_axis_scores(
            cards,
            scores_a=[0.2, 2.5, 0.1],
            scores_b=[1.8, 0.4, 3.0],
            key_threshold=1.0,
            max_keys=2,
        )
        by_id = {r["card_id"]: r for r in recs}
        self.assertEqual(by_id["c#3"]["is_key"], 1)
        self.assertEqual(by_id["c#3"]["key_scope"], "private")
        self.assertEqual(by_id["c#2"]["is_key"], 1)
        self.assertEqual(by_id["c#2"]["key_scope"], "share")
        self.assertEqual(by_id["c#1"]["is_key"], 0)

    def test_extract_yes_no_log_odds_and_fingerprint(self) -> None:
        resp = {
            "choices": [
                {
                    "logprobs": {
                        "content": [
                            {
                                "top_logprobs": [
                                    {"token": "Yes", "logprob": -0.2},
                                    {"token": "No", "logprob": -1.7},
                                ]
                            }
                        ]
                    }
                }
            ],
            "usage": {"prompt_tokens": 100, "prompt_cache_hit_tokens": 80},
        }
        lo, p_toks, h_toks = salience_core.extract_yes_no_log_odds(resp)
        self.assertAlmostEqual(lo, 1.5, places=5)
        self.assertEqual((p_toks, h_toks), (100, 80))

        cards = [{"card_id": "x#1", "headline": "h", "share": "s", "private": ""}]
        fp1 = salience_core.cluster_fingerprint(cards, model_name="m", key_threshold=1.0)
        fp2 = salience_core.cluster_fingerprint(cards, model_name="m", key_threshold=1.5)
        self.assertNotEqual(fp1, fp2)


if __name__ == "__main__":
    unittest.main()
