"""Unit and integration tests for Neroli runtime pointer injection."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib
import inspect
import io
import json
from pathlib import Path
import pkgutil
import sqlite3
import subprocess
import sys
import tempfile
import typing
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

import config  # noqa: E402
import db  # noqa: E402
import policy  # noqa: E402
import runtime_inject  # noqa: E402
from runtime_inject import (  # noqa: E402
    main as runtime_main,
    run_runtime_inject,
)
from runtime_inject.tree_index import (  # noqa: E402
    LeafClusterCache,
    build_leaf_cluster_index,
    load_leaf_cluster_index,
    score_leaf_clusters,
)
from runtime_inject.daemon import RuntimeDaemonServer  # noqa: E402
from runtime_inject.gate import call_gate_api, score_candidates_jev  # noqa: E402
from runtime_inject.mute import (  # noqa: E402
    load_mute_state,
    load_muted_card_ids,
    propagate_hysteresis_mutes,
    save_mute_state,
    save_muted_card_ids,
)
from runtime_inject.ocr import (  # noqa: E402
    OcrCache,
    enrich_messages_with_ocr,
    ocr_images,
    resolve_ocr_binary,
)
from runtime_inject.state_io import (  # noqa: E402
    load_ledger,
    read_recent_transcript_messages,
    save_ledger,
)
from runtime_inject.core import (  # noqa: E402
    GATE_SYSTEM_PROMPT,
    JEV_SYSTEM_PROMPT,
    ContextMessage,
    ConversationLedger,
    RuntimeCandidate,
    RuntimeConfig,
    active_momentum_seeds,
    build_gate_messages,
    build_jev_card_messages,
    compute_window_weights,
    evaluate_candidates,
    extract_transcript_image_paths,
    extract_user_request_text,
    filter_muted_candidates,
    filter_recent_candidates,
    format_message_with_ocr,
    format_pointer_block,
    format_recent_context_block,
    format_room_context_block,
    fuse_rrf_candidates,
    fuse_window_candidates,
    merge_activated_candidates,
    merge_current_user_message,
    normalize_ocr_text,
    parse_gate_response,
    parse_runtime_config,
    prune_momentum_seeds,
    record_injected,
    record_rejected,
    select_by_log_odds,
    select_cache_window,
    should_skip_prompt,
    slice_recent_turns,
)


def _cand(
    card_id: str,
    *,
    ts: str = "2026-10-01T12:00:00Z",
    headline: str = "Test headline",
    room: str = "room-a",
    cluster_id: str = "c0001",
    score: float = 10.0,
) -> RuntimeCandidate:
    return RuntimeCandidate(
        card_id=card_id,
        timestamp=ts,
        headline=headline,
        room=room,
        cluster_id=cluster_id,
        score=score,
    )


def _make_temp_db(db_path: Path) -> None:
    conn = db.connect(db_path)
    try:
        old_ts = "2026-10-10T10:00:00Z"
        recent_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        cards = [
            ("c_old_a", "s1", old_ts, "room-a", "旧的炖肉钝刀记录", "公开炖肉分享", "房间A私密笔记"),
            ("c_recent_a", "s2", recent_ts, "room-a", "刚刚聊过的炖肉记录", "最近炖肉分享", "最近私密笔记"),
            ("c_priv_b", "s3", old_ts, "room-b", "B房炖肉标题", "", "B房绝对私密钝刀内容"),
            ("c_share_b", "s4", old_ts, "room-b", "B房公开炖肉笔记", "B房公开炖肉正文", "B房不能泄露的私密"),
        ]
        for cid, sid, ts, room, headline, share, private in cards:
            conn.execute(
                """
                INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, sid, ts, room, headline, share, private),
            )
            conn.execute(
                """
                INSERT INTO cards_fts (card_id, headline, share, private)
                VALUES (?, ?, ?, ?)
                """,
                (
                    cid,
                    db._jieba_seg(headline),
                    db._jieba_seg(share),
                    db._jieba_seg(private),
                ),
            )
        conn.execute(
            "INSERT INTO clusters (cluster_id, summary, level) VALUES ('c0423', 'cooking', 0)"
        )
        conn.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('c_old_a', 'c0423', 'primary')"
        )
        conn.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('c_share_b', 'c0423', 'primary')"
        )
        conn.commit()
    finally:
        conn.close()


def _fake_urlopen_response(content: str) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = json.dumps(
        {"choices": [{"message": {"content": content}}]}
    ).encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def _fake_jev_response(yes_lp: float, no_lp: float) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = json.dumps({
        "choices": [{
            "message": {"content": "Yes" if yes_lp >= no_lp else "No"},
            "logprobs": {
                "content": [{
                    "top_logprobs": [
                        {"token": "Yes", "logprob": yes_lp},
                        {"token": "No", "logprob": no_lp},
                    ]
                }]
            },
        }],
        "usage": {"prompt_tokens": 50, "prompt_cache_hit_tokens": 40},
    }).encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class RuntimeCoreTests(unittest.TestCase):
    def test_should_skip_prompt(self) -> None:
        self.assertTrue(should_skip_prompt(""))
        self.assertTrue(should_skip_prompt("   "))
        self.assertTrue(should_skip_prompt("/compact"))
        self.assertTrue(should_skip_prompt("/help foo"))
        self.assertTrue(should_skip_prompt("好"))
        self.assertTrue(should_skip_prompt("嗯嗯！"))
        self.assertTrue(should_skip_prompt("ok."))
        self.assertTrue(should_skip_prompt("哈哈哈"))
        self.assertTrue(should_skip_prompt("hi"))
        self.assertFalse(should_skip_prompt("上次炖驴肉那把钝刀怎么处理"))
        self.assertFalse(should_skip_prompt("let us check the memory hook"))

    def test_filter_recent_candidates(self) -> None:
        now = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
        c_new = _cand("new", ts="2026-12-25T12:00:00Z")
        c_edge = _cand("edge", ts="2026-12-25T00:00:00Z")
        c_old = _cand("old", ts="2026-12-20T00:00:00Z")
        c_bad = _cand("bad", ts="not-a-timestamp")
        kept = filter_recent_candidates([c_new, c_edge, c_old, c_bad], now, 24.0)
        self.assertEqual([c.card_id for c in kept], ["edge", "old", "bad"])

    def test_evaluate_candidates_debounce_cooldown_and_compaction(self) -> None:
        cfg = RuntimeConfig(
            debounce_top_k=3,
            debounce_top_slots=1,
            cooldown_turns=3,
            same_cluster_breakthrough_rank=0,
            candidate_limit=5,
        )
        c1 = _cand("a1", cluster_id="c1", score=10.0)
        c2 = _cand("a2", cluster_id="c1", score=8.0)
        c4 = _cand("a3", cluster_id="c1", score=9.0)
        c3 = _cand("b1", cluster_id="c2", score=12.0)

        # Turn 1: fresh ledger triggers and records dominant slot c1.
        eval_cands, led, reason = evaluate_candidates([c1, c2], ConversationLedger(), cfg, step_count=10)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["a1", "a2"])
        self.assertEqual(led.last_top_clusters, ["c1"])
        led = record_injected(led, ["a1"])

        # Turn 2: different card order / brand-new card inside SAME dominant cluster c1 -> debounced!
        eval_cands, led, reason = evaluate_candidates([c4, c2], led, cfg, step_count=12)
        self.assertEqual(reason, "debounced")
        self.assertEqual(eval_cands, [])

        # Turn 3: dominant cluster peak switches to c2 -> triggers!
        eval_cands, led, reason = evaluate_candidates([c3, c2], led, cfg, step_count=14)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["b1", "a2"])
        self.assertEqual(led.last_top_clusters, ["c2"])

        # Turn 4: cooldown for a1 expired (4 - 1 == 3 >= 3) and slot switches back to c1 -> triggers!
        eval_cands, led, reason = evaluate_candidates([c1], led, cfg, step_count=16)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["a1"])
        self.assertEqual(led.last_top_clusters, ["c1"])

        # Turn 5: mark a1 injected, then simulate /compact via step_count drop -> resets cooldown and slots.
        led = record_injected(led, ["a1"])
        eval_cands, led, reason = evaluate_candidates([c1], led, cfg, step_count=2)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["a1"])
        self.assertEqual(led.cooldown, {})

        # Turn 6: another card in c1 right after compaction trigger -> debounced again.
        eval_cands, led, reason = evaluate_candidates([c4], led, cfg, step_count=4)
        self.assertEqual(reason, "debounced")
        self.assertEqual(eval_cands, [])

    def test_parse_gate_response(self) -> None:
        valid = {"c1", "c2", "c3"}
        self.assertEqual(parse_gate_response('{"ids": ["c2", "c1"]}', valid, 2), ["c2", "c1"])
        self.assertEqual(
            parse_gate_response("```json\n{\"ids\": [\"c3\", \"fake\", \"c3\", \"c1\"]}\n```", valid, 2),
            ["c3", "c1"],
        )
        self.assertEqual(parse_gate_response('Result: {"ids": ["c2"]}', valid, 2), ["c2"])
        self.assertEqual(parse_gate_response('{"ids": []}', valid, 2), [])
        self.assertEqual(parse_gate_response("not json at all", valid, 2), [])
        self.assertEqual(parse_gate_response('{"ids": "c1"}', valid, 2), [])

    def test_format_pointer_block(self) -> None:
        self.assertEqual(format_pointer_block([]), "")
        block = format_pointer_block([
            _cand("id1", ts="2026-12-12T20:35:00+08:00", room="room-a", headline="First headline\nline2")
        ])
        self.assertIn("<neroli_hint>", block)
        self.assertIn("</neroli_hint>", block)
        self.assertIn("2026-12-12 · id1 [room-a] First headline line2", block)
        self.assertIn("neroli_card", block)

    def test_parse_runtime_config_defaults_and_overrides(self) -> None:
        default_cfg = parse_runtime_config({})
        self.assertTrue(default_cfg.enabled)
        self.assertEqual(default_cfg.max_inject, 2)
        self.assertEqual(default_cfg.cooldown_turns, 0)
        self.assertEqual(default_cfg.rejected_cooldown_turns, 4)
        self.assertEqual(default_cfg.same_cluster_breakthrough_rank, 2)
        self.assertEqual(default_cfg.window_turns, 3)
        self.assertEqual(default_cfg.cache_max_turns, 8)
        self.assertAlmostEqual(default_cfg.turn_decay, 0.65)
        self.assertAlmostEqual(default_cfg.assistant_weight, 0.7)
        self.assertEqual(default_cfg.msg_max_chars, 10000)
        self.assertEqual(default_cfg.gate_mode, "jev")
        self.assertAlmostEqual(default_cfg.jev_threshold, 1.0)
        self.assertEqual(default_cfg.jev_top_logprobs, 20)
        self.assertAlmostEqual(default_cfg.jev_temperature, 1.0)
        self.assertAlmostEqual(default_cfg.jev_tail_grace_seconds, 0.35)
        self.assertEqual(default_cfg.jev_min_done_for_grace, 4)
        self.assertAlmostEqual(default_cfg.cluster_mute_ratio, 0.5)
        self.assertEqual(default_cfg.muted_cards_file, "")
        custom = parse_runtime_config({
            "runtime_inject": {
                "enabled": False,
                "max_inject": 1,
                "timeout_seconds": 1.5,
                "cooldown_turns": 8,
                "window_turns": 5,
                "cache_max_turns": 6,
                "turn_decay": 0.5,
                "assistant_weight": 0.4,
                "msg_max_chars": 400,
                "gate_mode": "json",
                "jev_threshold": 1.5,
                "jev_top_logprobs": 10,
                "jev_temperature": 0.8,
                "cluster_mute_ratio": 0.75,
                "muted_cards_file": "/tmp/muted.json",
            }
        })
        self.assertFalse(custom.enabled)
        self.assertEqual(custom.max_inject, 1)
        self.assertEqual(custom.timeout_seconds, 1.5)
        self.assertEqual(custom.cooldown_turns, 8)
        self.assertEqual(custom.window_turns, 5)
        self.assertEqual(custom.cache_max_turns, 6)
        self.assertAlmostEqual(custom.turn_decay, 0.5)
        self.assertAlmostEqual(custom.assistant_weight, 0.4)
        self.assertEqual(custom.msg_max_chars, 400)
        self.assertEqual(custom.gate_mode, "json")
        self.assertAlmostEqual(custom.jev_threshold, 1.5)
        self.assertEqual(custom.jev_top_logprobs, 10)
        self.assertAlmostEqual(custom.jev_temperature, 0.8)
        self.assertAlmostEqual(custom.cluster_mute_ratio, 0.75)
        self.assertEqual(custom.muted_cards_file, "/tmp/muted.json")

        # Out-of-range floats and unknown gate_mode fall back to defaults.
        invalid = parse_runtime_config({
            "runtime_inject": {
                "turn_decay": 0.0,
                "assistant_weight": 1.5,
                "msg_max_chars": 10,
                "gate_mode": "bogus",
                "jev_temperature": 0.0,
                "cluster_mute_ratio": 0.0,
                "jev_threshold": float("nan"),
            }
        })
        self.assertAlmostEqual(invalid.turn_decay, 0.65)
        self.assertAlmostEqual(invalid.assistant_weight, 0.7)
        self.assertEqual(invalid.msg_max_chars, 10000)
        self.assertEqual(invalid.gate_mode, "jev")
        self.assertAlmostEqual(invalid.jev_temperature, 1.0)
        self.assertAlmostEqual(invalid.cluster_mute_ratio, 0.5)
        self.assertAlmostEqual(invalid.jev_threshold, 1.0)

    def test_extract_user_request_text(self) -> None:
        wrapped = (
            "<USER_REQUEST>\n按这个方案修一下\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-26\n</ADDITIONAL_METADATA>"
        )
        self.assertEqual(extract_user_request_text(wrapped), "按这个方案修一下")
        plain_meta = "直接查一下\n<ADDITIONAL_METADATA>\nfoo\n</ADDITIONAL_METADATA>"
        self.assertEqual(extract_user_request_text(plain_meta), "直接查一下")
        self.assertEqual(extract_user_request_text("  普通文本  "), "普通文本")

    def test_slice_and_merge_recent_turns(self) -> None:
        msgs = [
            ContextMessage("assistant", "orphan", 0),
            ContextMessage("user", "u1", 1),
            ContextMessage("assistant", "a1", 2),
            ContextMessage("user", "u2", 3),
            ContextMessage("assistant", "a2", 4),
            ContextMessage("user", "u3", 5),
        ]
        sliced = slice_recent_turns(msgs, 2)
        self.assertEqual([m.text for m in sliced], ["u2", "a2", "u3"])
        self.assertEqual([m.text for m in slice_recent_turns(msgs, 10)], ["u1", "a1", "u2", "a2", "u3"])

        # Dedup when tail user message matches current query (whitespace normalized).
        merged_same = merge_current_user_message(msgs, "  u3  ")
        self.assertEqual(len(merged_same), 6)
        # Append when query differs from tail user message.
        merged_new = merge_current_user_message(msgs, "u4")
        self.assertEqual(merged_new[-1], ContextMessage("user", "u4", 6))

    def test_compute_window_weights(self) -> None:
        msgs = [
            ContextMessage("user", "u1", 1),
            ContextMessage("assistant", "a1", 2),
            ContextMessage("user", "u2", 3),
            ContextMessage("assistant", "a2", 4),
        ]
        weighted = compute_window_weights(msgs, turn_decay=0.5, assistant_weight=0.6)
        self.assertEqual([m.text for m, _ in weighted], ["u1", "a1", "u2", "a2"])
        self.assertAlmostEqual(weighted[0][1], 0.5)
        self.assertAlmostEqual(weighted[1][1], 0.5 * 0.6)
        self.assertAlmostEqual(weighted[2][1], 1.0)
        self.assertAlmostEqual(weighted[3][1], 0.6)
        self.assertLess(weighted[1][1], weighted[0][1])
        self.assertLess(weighted[3][1], weighted[2][1])

    def test_fuse_window_candidates_prefers_repeated_hits(self) -> None:
        incidental = _cand("c_single", cluster_id="cl_noise", score=100.0)
        recurring_1 = _cand("c_rec", cluster_id="cl_main", score=100.0)
        recurring_2 = _cand("c_rec", cluster_id="cl_main", score=200.0)
        fused = fuse_window_candidates(
            [
                (1.0, [incidental]),
                (0.7, [recurring_1]),
                (0.65, [recurring_2]),
            ],
            limit=5,
        )
        self.assertEqual([c.card_id for c in fused], ["c_rec", "c_single"])
        self.assertEqual(fused[0].cluster_id, "cl_main")
        self.assertGreater(fused[0].score, fused[1].score)

    def test_select_cache_window_and_compaction_reset(self) -> None:
        msgs = [
            ContextMessage("user", "u1", 1),
            ContextMessage("assistant", "a1", 2),
            ContextMessage("user", "u2", 3),
            ContextMessage("assistant", "a2", 4),
            ContextMessage("user", "u3", 5),
        ]
        # No anchor -> slices last window_turns=2 and sets anchor to u2 (step 3).
        win1, anchor1 = select_cache_window(msgs, -1, window_turns=2, cache_max_turns=3)
        self.assertEqual([m.text for m in win1], ["u2", "a2", "u3"])
        self.assertEqual(anchor1, 3)

        # Next turn still within cache_max_turns=3 -> anchor stays 3.
        msgs2 = [*msgs, ContextMessage("assistant", "a3", 6), ContextMessage("user", "u4", 7)]
        win2, anchor2 = select_cache_window(msgs2, anchor1, window_turns=2, cache_max_turns=3)
        self.assertEqual([m.text for m in win2], ["u2", "a2", "u3", "a3", "u4"])
        self.assertEqual(anchor2, 3)

        # Exceeds cache_max_turns=3 -> rolls forward to window_turns=2 anchored at u4 (step 7).
        msgs3 = [*msgs2, ContextMessage("assistant", "a4", 8), ContextMessage("user", "u5", 9)]
        win3, anchor3 = select_cache_window(msgs3, anchor2, window_turns=2, cache_max_turns=3)
        self.assertEqual([m.text for m in win3], ["u4", "a4", "u5"])
        self.assertEqual(anchor3, 7)

        # Compaction in evaluate_candidates resets context_anchor_step to -1.
        led = ConversationLedger(turn=3, last_step_count=20, context_anchor_step=7)
        _, updated, _ = evaluate_candidates([_cand("x")], led, RuntimeConfig(), step_count=2)
        self.assertEqual(updated.context_anchor_step, -1)

    def test_build_gate_messages_prefix_cache_and_str_compat(self) -> None:
        cands = [_cand("c1", headline="Memory note")]
        # Backward compatible with plain str.
        single = build_gate_messages("hello world", cands, 2)
        self.assertEqual(single[0]["role"], "system")
        self.assertEqual(single[1]["role"], "user")
        self.assertIn("hello world", single[1]["content"])
        self.assertIn("c1", single[1]["content"])

        # Multi-turn prefix stays byte-identical on prior turns and start of final user turn.
        t1 = build_gate_messages(
            [
                ContextMessage("assistant", "leading assistant dropped", 0),
                ContextMessage("user", "u1", 1),
                ContextMessage("assistant", "a1", 2),
                ContextMessage("user", "u2", 3),
            ],
            cands,
            2,
        )
        t2 = build_gate_messages(
            [
                ContextMessage("user", "u1", 1),
                ContextMessage("assistant", "a1", 2),
                ContextMessage("user", "u2", 3),
                ContextMessage("assistant", "a2", 4),
                ContextMessage("user", "u3", 5),
            ],
            cands,
            2,
        )
        self.assertEqual(t1[0], t2[0])
        self.assertEqual(t1[1], t2[1])
        self.assertEqual(t1[2], t2[2])
        self.assertTrue(t1[3]["content"].startswith("u2\n\n---\n"))
        self.assertEqual(t2[3], {"role": "user", "content": "u2"})
        self.assertEqual(t2[4], {"role": "assistant", "content": "a2"})
        self.assertTrue(t2[5]["content"].startswith("u3\n\n---\n"))

    def test_gate_system_prompt_excludes_coding_cards(self) -> None:
        self.assertIn("Do NOT select coding", GATE_SYSTEM_PROMPT)
        self.assertIn("software-engineering implementation log cards", GATE_SYSTEM_PROMPT)
        self.assertIn("explicit recall", GATE_SYSTEM_PROMPT)

    def test_filter_muted_candidates_cluster_ratio_propagation(self) -> None:
        c_eng_1 = _cand("e1", cluster_id="cl_eng")
        c_eng_2 = _cand("e2", cluster_id="cl_eng")
        c_mix_muted = _cand("m1", cluster_id="cl_mix")
        c_mix_ok = _cand("m2", cluster_id="cl_mix")
        c_unclustered = _cand("u1", cluster_id="")
        members = {
            "cl_eng": ["e1", "e2"],
            "cl_mix": ["m1", "m2", "m3", "m4"],
        }
        kept = filter_muted_candidates(
            [c_eng_1, c_eng_2, c_mix_muted, c_mix_ok, c_unclustered],
            muted_card_ids={"e1", "m1"},
            cluster_member_ids=members,
            cluster_mute_ratio=0.5,
        )
        # cl_eng has 1/2 = 0.5 >= 0.5 -> BOTH e1 and unmuted sibling e2 dropped!
        # cl_mix has 1/4 = 0.25 < 0.5 -> only directly muted m1 dropped, m2 kept!
        self.assertEqual([c.card_id for c in kept], ["m2", "u1"])

    def test_build_jev_card_messages_shared_prefix(self) -> None:
        ctx = [
            ContextMessage("user", "u1", 1),
            ContextMessage("assistant", "a1", 2),
            ContextMessage("user", "u2", 3),
        ]
        m1 = build_jev_card_messages(ctx, _cand("c1", headline="Card One"))
        m2 = build_jev_card_messages(ctx, _cand("c2", headline="Card Two"))
        self.assertEqual(m1[0], {"role": "system", "content": JEV_SYSTEM_PROMPT})
        self.assertEqual(m1[:3], m2[:3])
        self.assertTrue(m1[3]["content"].startswith("u2\n\n---\n"))
        self.assertTrue(m2[3]["content"].startswith("u2\n\n---\n"))
        self.assertIn("c1", m1[3]["content"])
        self.assertNotIn("c2", m1[3]["content"])
        self.assertIn("c2", m2[3]["content"])
        self.assertIn("Reply with ONLY Yes or No.", m1[3]["content"])

    def test_select_by_log_odds_threshold_dedup_and_cap(self) -> None:
        c1_a = _cand("c1_a", cluster_id="cl1")
        c1_b = _cand("c1_b", cluster_id="cl1")
        c2 = _cand("c2", cluster_id="cl2")
        c3 = _cand("c3", cluster_id="cl3")
        c_no_cl_1 = _cand("n1", cluster_id="")
        c_no_cl_2 = _cand("n2", cluster_id="")

        # All below threshold -> 0 cards.
        self.assertEqual(
            select_by_log_odds([(c1_a, 0.5), (c2, -1.0)], threshold=1.0, max_inject=2),
            [],
        )
        # Only one above threshold -> 1 card.
        self.assertEqual(
            [c.card_id for c in select_by_log_odds([(c1_a, 1.8), (c2, 0.9)], threshold=1.0, max_inject=2)],
            ["c1_a"],
        )
        # Leaf-cluster dedup keeps highest per cluster; caps at max_inject.
        picked = select_by_log_odds(
            [(c1_b, 2.1), (c1_a, 3.0), (c2, 2.5), (c3, 1.9)],
            threshold=1.0,
            max_inject=2,
        )
        self.assertEqual([c.card_id for c in picked], ["c1_a", "c2"])
        # Cards without cluster_id do not collide.
        unclustered = select_by_log_odds(
            [(c_no_cl_1, 2.0), (c_no_cl_2, 1.5)],
            threshold=1.0,
            max_inject=2,
        )
        self.assertEqual([c.card_id for c in unclustered], ["n1", "n2"])

    def test_format_recent_context_block_strips_card_id_and_handles_empty(self) -> None:
        self.assertEqual(format_recent_context_block([]), "")
        cards = [
            _cand(
                "deadbeef#9",
                ts="2026-12-27T04:00:00Z",
                headline="  第一行\n第二行聊到炖肉  ",
                room="room-a",
            ),
            _cand("cafebabe#1", ts="not-a-timestamp", headline="   ", room="room-a"),
        ]
        block = format_recent_context_block(cards, hours=24.0)
        self.assertIn("last 24h", block)
        self.assertIn("NOT candidate cards to select", block)
        self.assertIn("[room-a] 第一行 第二行聊到炖肉", block)
        self.assertNotIn("deadbeef#9", block)
        self.assertNotIn("cafebabe#1", block)

        # Whole-blank headlines produce empty string.
        self.assertEqual(format_recent_context_block([cards[1]], hours=24.0), "")

    def test_recent_context_embedded_in_system_prompt_only(self) -> None:
        cand = _cand("c1", headline="old card")
        ctx = [ContextMessage(role="user", text="想起昨天那事儿", step_index=1)]
        recent = "Recent background events from the last 24h:\n- 12-26 21:21 [room-a] 私信被敷衍"

        base_json = build_gate_messages(ctx, [cand], max_inject=2)
        with_json = build_gate_messages(ctx, [cand], max_inject=2, recent_context=recent)
        self.assertEqual(base_json[0]["content"], GATE_SYSTEM_PROMPT)
        self.assertIn(recent, with_json[0]["content"])
        self.assertTrue(with_json[0]["content"].startswith(GATE_SYSTEM_PROMPT))
        self.assertEqual(base_json[1:], with_json[1:])

        base_jev = build_jev_card_messages(ctx, cand)
        with_jev = build_jev_card_messages(ctx, cand, recent_context=recent)
        self.assertEqual(base_jev[0]["content"], JEV_SYSTEM_PROMPT)
        self.assertIn(recent, with_jev[0]["content"])
        self.assertTrue(with_jev[0]["content"].startswith(JEV_SYSTEM_PROMPT))
        self.assertEqual(base_jev[1:], with_jev[1:])

    def test_ledger_recent_context_snapshot_roundtrip_and_compaction(self) -> None:
        ledger = ConversationLedger(
            turn=2,
            last_step_count=10,
            context_anchor_step=3,
            last_top_ids=["c1"],
            last_top_clusters=["cl1"],
            recent_context_snapshot="snapshot-text",
        )
        restored = ConversationLedger.from_dict(ledger.to_dict())
        self.assertEqual(restored.recent_context_snapshot, "snapshot-text")

        # Backward compat with older ledger JSON without the field or invalid type.
        self.assertEqual(ConversationLedger.from_dict({"turn": 1}).recent_context_snapshot, "")
        self.assertEqual(
            ConversationLedger.from_dict({"recent_context_snapshot": 123}).recent_context_snapshot,
            "",
        )

        # Preserved by record_injected and record_rejected.
        self.assertEqual(
            record_injected(restored, ["c1"]).recent_context_snapshot,
            "snapshot-text",
        )
        self.assertEqual(
            record_rejected(restored, ["c2"]).recent_context_snapshot,
            "snapshot-text",
        )

        # Preserved across normal evaluate_candidates (debounced & triggered).
        cfg = RuntimeConfig(
            debounce_top_slots=1,
            cooldown_turns=5,
            same_cluster_breakthrough_rank=0,
        )
        _, updated_debounced, reason_deb = evaluate_candidates(
            [_cand("c1", cluster_id="cl1")], restored, cfg, step_count=12
        )
        self.assertEqual(reason_deb, "debounced")
        self.assertEqual(updated_debounced.recent_context_snapshot, "snapshot-text")

        _, updated_trig, reason_trig = evaluate_candidates(
            [_cand("c9", cluster_id="cl9")], restored, cfg, step_count=13
        )
        self.assertEqual(reason_trig, "trigger")
        self.assertEqual(updated_trig.recent_context_snapshot, "snapshot-text")

        # Cleared on compaction (step_count < last_step_count).
        _, updated_comp, _ = evaluate_candidates(
            [_cand("c9", cluster_id="cl9")], restored, cfg, step_count=2
        )
        self.assertEqual(updated_comp.recent_context_snapshot, "")
        self.assertEqual(updated_comp.context_anchor_step, -1)

    def test_format_room_context_block_and_system_prompt_ordering(self) -> None:
        self.assertEqual(format_room_context_block(), "")
        viewer_only = format_room_context_block(viewer="greenhouse")
        self.assertIn("Current conversation room (viewer): greenhouse", viewer_only)
        self.assertNotIn("Space / room topology:", viewer_only)

        both = format_room_context_block(
            viewer="greenhouse",
            structure_text="- den: XiaoKe\n- greenhouse: Fern",
        )
        self.assertIn("Current conversation room (viewer): greenhouse", both)
        self.assertIn("Space / room topology:\n- den: XiaoKe\n- greenhouse: Fern", both)

        cand = _cand("c1", headline="old card")
        ctx = [ContextMessage(role="user", text="想起昨天那事儿", step_index=1)]
        recent = "Recent background events from the last 24h:\n- 12-26 21:21 [room-a] 私信被敷衍"

        msg_json = build_gate_messages(
            ctx, [cand], max_inject=2, room_context=both, recent_context=recent
        )
        sys_json = msg_json[0]["content"]
        self.assertLess(sys_json.index(GATE_SYSTEM_PROMPT), sys_json.index(both))
        self.assertLess(sys_json.index(both), sys_json.index(recent))

        msg_jev = build_jev_card_messages(
            ctx, cand, room_context=both, recent_context=recent
        )
        sys_jev = msg_jev[0]["content"]
        self.assertLess(sys_jev.index(JEV_SYSTEM_PROMPT), sys_jev.index(both))
        self.assertLess(sys_jev.index(both), sys_jev.index(recent))

    def test_parse_runtime_config_structure_file_fallback_and_override(self) -> None:
        # Falls back to last24_summary.structure_file when omitted in runtime_inject.
        cfg_fb = parse_runtime_config({
            "last24_summary": {"structure_file": "  /tmp/yards.md  "},
            "runtime_inject": {"enabled": True},
        })
        self.assertEqual(cfg_fb.structure_file, "/tmp/yards.md")

        # Explicit override wins.
        cfg_ov = parse_runtime_config({
            "last24_summary": {"structure_file": "/tmp/yards.md"},
            "runtime_inject": {"structure_file": "/tmp/custom.md"},
        })
        self.assertEqual(cfg_ov.structure_file, "/tmp/custom.md")

        # Explicit empty string disables fallback.
        cfg_dis = parse_runtime_config({
            "last24_summary": {"structure_file": "/tmp/yards.md"},
            "runtime_inject": {"structure_file": ""},
        })
        self.assertEqual(cfg_dis.structure_file, "")

        # Non-string explicit value yields "".
        cfg_bad = parse_runtime_config({
            "last24_summary": {"structure_file": "/tmp/yards.md"},
            "runtime_inject": {"structure_file": None},
        })
        self.assertEqual(cfg_bad.structure_file, "")


class RuntimeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.db_path = self.tmp / "test.db"
        self.state_file = self.tmp / "state.json"
        _make_temp_db(self.db_path)
        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {"name": "room-a", "outputs": {"runtime_inject": True}},
                    {"name": "room-b", "outputs": {"runtime_inject": False}},
                ],
                "sources": [],
            },
            {
                "model_profiles": {
                    "test-api": {
                        "provider": "api",
                        "model": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                        "thinking_disabled": True,
                    }
                },
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "json",
                    "timeout_seconds": 2.0,
                    "max_tokens": 60,
                    "max_inject": 2,
                    "cooldown_turns": 15,
                    "exclude_recent_hours": 24,
                    "min_query_chars": 4,
                    "muted_cards_file": str(self.tmp / "muted.json"),
                },
            },
            base_dir=self.tmp,
            validate=False,
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_visibility_and_recency_isolation_and_pointer_output(self) -> None:
        captured_payloads: list[dict] = []

        def fake_urlopen(req, timeout=0):
            captured_payloads.append(json.loads(req.data.decode("utf-8")))
            return _fake_urlopen_response('{"ids": ["c_old_a", "c_priv_b"]}')

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            res = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-1",
                step_count=10,
                cfg_override=self.cfg,
            )

        self.assertTrue(res.llm_called)
        self.assertEqual(res.selected_ids, ["c_old_a"])
        self.assertIn("<neroli_hint>", res.pointer_block)
        self.assertIn("c_old_a", res.pointer_block)
        self.assertNotIn("c_priv_b", res.pointer_block)
        self.assertNotIn("c_recent_a", res.pointer_block)
        self.assertNotIn("房间A私密笔记", res.pointer_block)
        self.assertNotIn("公开炖肉分享", res.pointer_block)
        self.assertNotIn("B房绝对私密", res.pointer_block)

        sent = captured_payloads[0]
        self.assertEqual(sent["thinking"], {"type": "disabled"})
        self.assertEqual(sent["messages"][0]["role"], "system")
        user_msg = sent["messages"][1]["content"]
        self.assertIn("c_old_a", user_msg)
        self.assertIn("公开炖肉分享", user_msg)
        self.assertIn("房间A私密笔记", user_msg)
        self.assertIn("c_share_b", user_msg)
        self.assertIn("B房公开炖肉正文", user_msg)
        self.assertNotIn("B房不能泄露的私密", user_msg)
        self.assertNotIn("c_priv_b", user_msg)
        self.assertNotIn("c_recent_a", user_msg)

        # Ledger persisted cooldown for c_old_a.
        led = load_ledger(self.state_file, "conv-1")
        self.assertEqual(led.cooldown.get("c_old_a"), 1)

    def test_room_toggle_disabled_skips_db_and_llm(self) -> None:
        with patch("urllib.request.urlopen") as mock_open:
            res = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-b",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-room-b",
                cfg_override=self.cfg,
            )
        self.assertEqual(res.reason, "room_disabled")
        self.assertEqual(res.pointer_block, "")
        self.assertFalse(res.llm_called)
        mock_open.assert_not_called()

    def test_api_timeout_and_http_error_fail_open(self) -> None:
        profile = self.cfg.model_profile("test-api")
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch(
                "urllib.request.urlopen",
                side_effect=urllib.error.URLError("timed out"),
            ),
        ):
            self.assertEqual(
                call_gate_api(
                    [{"role": "user", "content": "hi"}],
                    profile,
                    timeout_seconds=0.5,
                    max_tokens=32,
                ),
                "",
            )

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch(
                "urllib.request.urlopen",
                side_effect=TimeoutError("deadline"),
            ),
        ):
            res = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-err",
                cfg_override=self.cfg,
            )
        self.assertEqual(res.pointer_block, "")
        self.assertEqual(res.reason, "llm_empty_or_error")

    def test_ledger_cap_and_corruption_fallback(self) -> None:
        corrupt = self.tmp / "corrupt.json"
        corrupt.write_text("{broken json", encoding="utf-8")
        self.assertEqual(load_ledger(corrupt, "x").turn, 0)

        for i in range(55):
            save_ledger(self.state_file, f"c{i}", ConversationLedger(turn=i))
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(len(data), 50)
        self.assertNotIn("c0", data)
        self.assertIn("c54", data)

    def test_cli_stdin_agy_fast_skip_and_inject(self) -> None:
        # Follow-up invocationNum=1 must return {} without touching DB or LLM.
        payload_followup = json.dumps({"invocationNum": 1, "lastUserInput": "炖肉钝刀"})
        buf = io.StringIO()
        with (
            patch.object(sys, "stdin", io.StringIO(payload_followup)),
            patch.object(sys, "stdout", buf),
            patch("runtime_inject.cli.run_runtime_inject") as mock_run,
        ):
            rc = runtime_main(["--stdin-agy", "--viewer", "room-a"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue()), {})
        mock_run.assert_not_called()

        # Real CLI wrapper subprocess also short-circuits invocationNum=1.
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "runtime-inject.py"), "--stdin-agy", "--viewer", "room-a"],
            input=payload_followup,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {})

        # Turn-start invocationNum=0 emits strict PreInvocationHookResult JSON.
        art_dir = self.tmp / "art"
        payload_start = json.dumps({
            "invocationNum": 0,
            "initialNumSteps": 5,
            "conversationId": "conv-agy",
            "artifactDirectoryPath": str(art_dir),
            "lastUserInput": "上次炖肉那把钝刀",
        })
        buf2 = io.StringIO()
        with (
            patch.object(sys, "stdin", io.StringIO(payload_start)),
            patch.object(sys, "stdout", buf2),
            patch("config.load", return_value=self.cfg),
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch(
                "urllib.request.urlopen",
                return_value=_fake_urlopen_response('{"ids": ["c_old_a"]}'),
            ),
        ):
            rc2 = runtime_main(["--stdin-agy", "--viewer", "room-a", "--db", str(self.db_path)])
        self.assertEqual(rc2, 0)
        out_obj = json.loads(buf2.getvalue())
        self.assertEqual(list(out_obj.keys()), ["injectSteps"])
        msg_text = out_obj["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<neroli_hint>", msg_text)
        self.assertIn("c_old_a", msg_text)
        self.assertTrue((art_dir / "scratch" / ".neroli_runtime_state.json").is_file())

    def test_cli_stdin_agy_rolling_window_transcript_retrieval(self) -> None:
        art_dir = self.tmp / "art-rolling"
        log_dir = art_dir / ".system_generated" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        transcript = log_dir / "transcript.jsonl"
        entries = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>\n我们刚刚聊到炖肉钝刀那个事\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nmeta\n</ADDITIONAL_METADATA>",
            },
            {
                "step_index": 1,
                "type": "SYSTEM_MESSAGE",
                "content": "hook noise should be ignored",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "content": "",
            },
            {
                "step_index": 3,
                "type": "PLANNER_RESPONSE",
                "content": "我看了下记录，确实是那把钝刀相关的炖肉旧事。",
            },
        ]
        transcript.write_text(
            "\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n",
            encoding="utf-8",
        )

        captured_payloads: list[dict] = []

        def fake_urlopen(req, timeout=0):
            captured_payloads.append(json.loads(req.data.decode("utf-8")))
            return _fake_urlopen_response('{"ids": ["c_old_a"]}')

        # Current prompt is a short referential follow-up with zero matching keywords itself.
        payload_followup = json.dumps({
            "invocationNum": 0,
            "initialNumSteps": 4,
            "conversationId": "conv-rolling",
            "artifactDirectoryPath": str(art_dir),
            "lastUserInput": "按这个方案直接修吧",
        })
        buf = io.StringIO()
        with (
            patch.object(sys, "stdin", io.StringIO(payload_followup)),
            patch.object(sys, "stdout", buf),
            patch("config.load", return_value=self.cfg),
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            rc = runtime_main(["--stdin-agy", "--viewer", "room-a", "--db", str(self.db_path)])

        self.assertEqual(rc, 0)
        out_obj = json.loads(buf.getvalue())
        self.assertIn("injectSteps", out_obj)
        msg_text = out_obj["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("c_old_a", msg_text)

        # Gate received multi-turn context (user -> assistant -> current user + candidates).
        sent_msgs = captured_payloads[0]["messages"]
        self.assertEqual([m["role"] for m in sent_msgs], ["system", "user", "assistant", "user"])
        self.assertEqual(sent_msgs[1]["content"], "我们刚刚聊到炖肉钝刀那个事")
        self.assertIn("钝刀相关的炖肉旧事", sent_msgs[2]["content"])
        self.assertNotIn("hook noise should be ignored", sent_msgs[2]["content"])
        self.assertTrue(sent_msgs[3]["content"].startswith("按这个方案直接修吧\n\n---\n"))
        self.assertIn("c_old_a", sent_msgs[3]["content"])

        led = load_ledger(art_dir / "scratch" / ".neroli_runtime_state.json", "conv-rolling")
        self.assertEqual(led.context_anchor_step, 0)

    def test_jev_mode_threshold_dedup_and_partial_failure(self) -> None:
        jev_cfg = config.from_dicts(
            {
                "rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}],
                "sources": [],
            },
            {
                "model_profiles": {
                    "test-api": {
                        "provider": "api",
                        "model": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                        "thinking_disabled": True,
                    }
                },
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "jev",
                    "jev_threshold": 1.0,
                    "jev_temperature": 1.0,
                    "jev_top_logprobs": 20,
                    "timeout_seconds": 2.0,
                    "max_inject": 2,
                    "muted_cards_file": str(self.tmp / "muted.json"),
                },
            },
            base_dir=self.tmp,
            validate=False,
        )

        captured_payloads: list[dict] = []

        def fake_urlopen(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8"))
            captured_payloads.append(payload)
            tail = payload["messages"][-1]["content"]
            if "c_old_a" in tail:
                return _fake_jev_response(-0.1, -2.5)  # log-odds = +2.4 >= 1.0
            if "c_share_b" in tail:
                raise TimeoutError("slow card")
            return _fake_jev_response(-2.5, -0.1)

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            res = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-jev",
                cfg_override=jev_cfg,
            )

        self.assertTrue(res.llm_called)
        self.assertEqual(res.reason, "injected")
        self.assertEqual(res.selected_ids, ["c_old_a"])
        self.assertTrue(all(p["max_tokens"] == 1 and p["logprobs"] is True for p in captured_payloads))
        self.assertTrue(all(p["temperature"] == 1.0 for p in captured_payloads))
        self.assertEqual(len(captured_payloads), 2)

        # Threshold raised above +2.4 -> llm_rejected with 0 injected.
        strict_cfg = config.from_dicts(
            {"rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}], "sources": []},
            {
                "model_profiles": jev_cfg.settings["model_profiles"],
                "runtime_inject": {**jev_cfg.settings["runtime_inject"], "jev_threshold": 3.0},
            },
            base_dir=self.tmp,
            validate=False,
        )
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            res_strict = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.tmp / "state2.json",
                conversation_id="conv-jev-strict",
                cfg_override=strict_cfg,
            )
        self.assertEqual(res_strict.reason, "llm_rejected")
        self.assertEqual(res_strict.selected_ids, [])

    def test_mute_cluster_cli_and_all_muted_short_circuit(self) -> None:
        muted_path = self.tmp / "custom_muted.json"
        buf = io.StringIO()
        with patch.object(sys, "stdout", buf):
            rc = runtime_main([
                "--mute-cluster", "c0423",
                "--db", str(self.db_path),
                "--muted-file", str(muted_path),
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(load_muted_card_ids(muted_path), {"c_old_a", "c_share_b"})

        # Add one standalone card without DB lookup.
        buf2 = io.StringIO()
        with patch.object(sys, "stdout", buf2):
            rc2 = runtime_main([
                "--mute-card", "c_extra",
                "--muted-file", str(muted_path),
            ])
        self.assertEqual(rc2, 0)
        self.assertEqual(load_muted_card_ids(muted_path), {"c_old_a", "c_share_b", "c_extra"})

        # Both c_old_a and c_share_b are in c0423 -> all_muted, LLM never called.
        with patch("urllib.request.urlopen") as mock_open:
            res = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-muted",
                muted_cards_file=muted_path,
                cfg_override=self.cfg,
            )
        self.assertEqual(res.reason, "all_muted")
        self.assertFalse(res.llm_called)
        self.assertEqual(res.pointer_block, "")
        mock_open.assert_not_called()

    def test_session_once_cooldown_and_rejected_cooldown(self) -> None:
        cfg = RuntimeConfig(
            debounce_top_k=3,
            debounce_top_slots=1,
            cooldown_turns=0,
            rejected_cooldown_turns=4,
            same_cluster_breakthrough_rank=2,
            candidate_limit=5,
        )
        a1 = _cand("a1", cluster_id="c1", score=10.0)
        a2 = _cand("a2", cluster_id="c1", score=9.0)
        b1 = _cand("b1", cluster_id="c2", score=12.0)

        # Turn 1: triggers [a1, a2]; mark a1 injected, a2 rejected.
        eval_cands, led, reason = evaluate_candidates([a1, a2], ConversationLedger(), cfg, step_count=10)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["a1", "a2"])
        led = record_injected(led, ["a1"])
        led = record_rejected(led, ["a1", "a2"])
        self.assertNotIn("a1", led.rejected_cooldown)  # injected cards stay in cooldown, not rejected
        self.assertEqual(led.rejected_cooldown.get("a2"), 1)

        # Turns 2..4: a2 stays suppressed by rejected_cooldown_turns=4; a1 stays suppressed forever.
        for turn_step in (12, 14, 16):
            eval_cands, led, reason = evaluate_candidates([a1, a2], led, cfg, step_count=turn_step)
            self.assertEqual(reason, "debounced")
            self.assertEqual(eval_cands, [])

        # Turn 5: a2 rejected cooldown expired (5 - 1 == 4 >= 4) -> breakthrough re-allows a2, NOT a1.
        eval_cands, led, reason = evaluate_candidates([a1, a2], led, cfg, step_count=18)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["a2"])

        # Simulate 25 more turns with a different cluster in between -> a1 MUST remain suppressed.
        led = ConversationLedger(
            turn=25,
            last_step_count=40,
            last_top_clusters=["c2"],
            cooldown={"a1": 1},
            rejected_cooldown={},
        )
        eval_cands, led, reason = evaluate_candidates([a1, b1], led, cfg, step_count=42)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["b1"])

        # Compaction resets both injected cooldown and rejected cooldown.
        led = record_rejected(led, ["a2"])
        eval_cands, led, reason = evaluate_candidates([a1, a2], led, cfg, step_count=2)
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["a1", "a2"])
        self.assertEqual(led.cooldown, {})
        self.assertEqual(led.rejected_cooldown, {})

    def test_same_cluster_breakthrough_evaluates_only_fresh_peak(self) -> None:
        cfg = RuntimeConfig(
            debounce_top_k=4,
            debounce_top_slots=1,
            cooldown_turns=0,
            rejected_cooldown_turns=4,
            same_cluster_breakthrough_rank=2,
            candidate_limit=6,
        )
        c_inj = _cand("c_inj", cluster_id="c1", score=10.0)
        c_rej = _cand("c_rej", cluster_id="c1", score=9.0)
        c_new = _cand("c_new", cluster_id="c1", score=8.5)
        c_low = _cand("c_low", cluster_id="c1", score=5.0)

        led = ConversationLedger(
            turn=1,
            last_step_count=10,
            last_top_ids=["c_inj", "c_rej"],
            last_top_clusters=["c1"],
            cooldown={"c_inj": 1},
            rejected_cooldown={"c_rej": 1},
        )
        # Same dominant cluster c1, but c_new entered top-2 eligible (rank 0 after c_rej? rank 1).
        # Only c_new (NOT c_rej and NOT c_low) should be sent to the gate!
        eval_cands, updated, reason = evaluate_candidates(
            [c_inj, c_rej, c_new, c_low], led, cfg, step_count=12
        )
        self.assertEqual(reason, "trigger")
        self.assertEqual([c.card_id for c in eval_cands], ["c_new"])
        self.assertEqual(updated.last_top_clusters, ["c1"])

    def test_llm_error_does_not_mark_rejected(self) -> None:
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch(
                "urllib.request.urlopen",
                side_effect=TimeoutError("network down"),
            ),
        ):
            res = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-no-rej",
                cfg_override=self.cfg,
            )
        self.assertEqual(res.reason, "llm_empty_or_error")
        led = load_ledger(self.state_file, "conv-no-rej")
        self.assertEqual(led.rejected_cooldown, {})

    def test_jev_daemon_threads_soft_tail_cutoff(self) -> None:
        import time as _time

        profile = self.cfg.model_profile("test-api")
        cands = [_cand(f"k{i}", cluster_id=f"cl{i}") for i in range(6)]
        stats: dict = {}

        def fake_urlopen(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8"))
            tail = payload["messages"][-1]["content"]
            if "k5" in tail:
                _time.sleep(1.5)  # straggler exceeds tail grace + deadline
            return _fake_jev_response(2.0, -2.0)

        t0 = _time.monotonic()
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            scored = score_candidates_jev(
                "hello world",
                cands,
                profile,
                timeout_seconds=2.5,
                tail_grace_seconds=0.12,
                min_done_for_grace=4,
                stats=stats,
            )
        elapsed = _time.monotonic() - t0
        self.assertLess(elapsed, 0.9)
        self.assertGreaterEqual(stats["done"], 4)
        self.assertLess(stats["done"], 6)
        self.assertEqual(len(scored), stats["scored"])

    def test_uds_daemon_roundtrip_and_missing_socket_fallback(self) -> None:
        import threading

        # Use /tmp to keep Unix socket path well under macOS 104-byte limit.
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="nr_") as sock_dir:
            sock_path = Path(sock_dir) / "d.sock"
            log_path = self.tmp / "daemon-test.log"
            server = RuntimeDaemonServer(
                socket_path=sock_path,
                db_path=self.db_path,
                cfg_override=self.cfg,
                log_path=log_path,
            )
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            try:
                payload = json.dumps({
                    "invocationNum": 0,
                    "initialNumSteps": 5,
                    "conversationId": "conv-uds",
                    "artifactDirectoryPath": str(self.tmp / "art-uds"),
                    "lastUserInput": "嗯",  # skipped_noise -> instant zero-LLM round-trip
                })
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "bin" / "runtime-inject.py"),
                        "--stdin-agy",
                        "--viewer", "room-a",
                        "--socket", str(sock_path),
                    ],
                    input=payload,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stdout), {})
                self.assertTrue(log_path.is_file())
                log_line = log_path.read_text(encoding="utf-8")
                self.assertIn("via=daemon", log_line)
                self.assertIn("reason=skipped_noise", log_line)
            finally:
                server.shutdown()
                server.server_close()
                server.cleanup_socket()

            # Missing socket transparently falls back to in-process execution.
            missing_sock = Path(sock_dir) / "missing.sock"
            payload_fb = json.dumps({
                "invocationNum": 0,
                "initialNumSteps": 5,
                "conversationId": "conv-fb",
                "lastUserInput": "嗯",
            })
            proc_fb = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "bin" / "runtime-inject.py"),
                    "--stdin-agy",
                    "--viewer", "room-a",
                    "--socket", str(missing_sock),
                ],
                input=payload_fb,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_fb.returncode, 0)
            self.assertEqual(json.loads(proc_fb.stdout), {})

    def test_recent_context_visibility_muting_and_card_id_stripped(self) -> None:
        now = datetime.now(timezone.utc)
        conn = db.connect(self.db_path)
        try:
            ts = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            # Visible recent card in room-a (should appear without card_id)
            conn.execute(
                "INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("c_vis_rec", "s10", ts, "room-a", "昨天私信被回嗯嗯", "s", ""),
            )
            # Private recent card in room-b (must NOT appear for room-a viewer)
            conn.execute(
                "INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("c_hidden_b", "s11", ts, "room-b", "B房秘密近况标题", "", "secret"),
            )
            # Muted recent card in room-a (must NOT appear)
            conn.execute(
                "INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("c_muted_rec", "s12", ts, "room-a", "被静音的工程流水账", "s", ""),
            )
            # Recent card in a muted cluster (>= 50% muted -> filtered out)
            conn.execute(
                "INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("c_mcl_1", "s13", ts, "room-a", "工程簇静音卡一", "s", ""),
            )
            conn.execute(
                "INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("c_mcl_2", "s14", ts, "room-a", "工程簇同簇未标静音卡", "s", ""),
            )
            conn.execute(
                "INSERT INTO clusters (cluster_id, summary, level) VALUES ('c_eng', 'eng', 0)"
            )
            conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('c_mcl_1', 'c_eng', 'primary')"
            )
            conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('c_mcl_2', 'c_eng', 'primary')"
            )
            conn.commit()
        finally:
            conn.close()

        muted_path = self.tmp / "muted.json"
        muted_path.write_text(
            json.dumps({"muted_card_ids": ["c_muted_rec", "c_mcl_1"]}),
            encoding="utf-8",
        )

        # Jev mode check
        jev_cfg = config.from_dicts(
            {
                "rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}],
                "sources": [],
            },
            {
                "model_profiles": {
                    "test-api": {
                        "provider": "api",
                        "model": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                        "thinking_disabled": True,
                    }
                },
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "jev",
                    "jev_threshold": 1.0,
                    "recent_context_hours": 24,
                    "recent_context_max_cards": 40,
                    "muted_cards_file": str(muted_path),
                },
            },
            base_dir=self.tmp,
            validate=False,
        )
        captured: list[dict] = []

        def fake_jev(req, timeout=0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _fake_jev_response(-2.0, 2.0)

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_jev),
        ):
            res = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-rec-jev",
                step_count=10,
                now_ts=now,
                cfg_override=jev_cfg,
            )

        self.assertTrue(res.llm_called)
        self.assertGreaterEqual(len(captured), 1)
        sys_msg = captured[0]["messages"][0]["content"]
        self.assertIn("last 24h", sys_msg)
        self.assertIn("昨天私信被回嗯嗯", sys_msg)
        self.assertIn("刚刚聊过的炖肉记录", sys_msg)
        self.assertNotIn("c_vis_rec", sys_msg)
        self.assertNotIn("c_recent_a", sys_msg)
        self.assertNotIn("B房秘密近况标题", sys_msg)
        self.assertNotIn("c_hidden_b", sys_msg)
        self.assertNotIn("被静音的工程流水账", sys_msg)
        self.assertNotIn("工程簇静音卡一", sys_msg)
        self.assertNotIn("工程簇同簇未标静音卡", sys_msg)

        # Every concurrent Jev request shares the exact same system prompt prefix.
        for payload in captured[1:]:
            self.assertEqual(payload["messages"][0]["content"], sys_msg)

    def test_recent_context_snapshot_locked_per_anchor_and_refreshed(self) -> None:
        now = datetime.now(timezone.utc)
        cfg = config.from_dicts(
            {
                "rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}],
                "sources": [],
            },
            {
                "model_profiles": {
                    "test-api": {
                        "provider": "api",
                        "model": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                        "thinking_disabled": True,
                    }
                },
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "json",
                    "window_turns": 2,
                    "cache_max_turns": 2,
                    "cooldown_turns": 0,
                    "rejected_cooldown_turns": 0,
                    "same_cluster_breakthrough_rank": 2,
                    "recent_context_hours": 24,
                    "recent_context_max_cards": 40,
                    "muted_cards_file": str(self.tmp / "muted.json"),
                },
            },
            base_dir=self.tmp,
            validate=False,
        )
        captured: list[dict] = []

        def fake_json(req, timeout=0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _fake_urlopen_response('{"ids": []}')

        # Turn 1: initializes anchor and snapshots recent card.
        ctx1 = [ContextMessage(role="user", text="炖肉钝刀第一轮", step_index=1)]
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "炖肉钝刀第一轮",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-anchor",
                step_count=1,
                context_messages=ctx1,
                now_ts=now,
                cfg_override=cfg,
            )
        self.assertEqual(len(captured), 1)
        sys1 = captured[0]["messages"][0]["content"]
        self.assertIn("刚刚聊过的炖肉记录", sys1)

        # Insert a brand-new recent card between turns.
        conn = db.connect(self.db_path)
        try:
            ts_new = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
            conn.execute(
                "INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("c_after_anchor", "s20", ts_new, "room-a", "锚点后新增的近况卡片", "s", ""),
            )
            conn.commit()
        finally:
            conn.close()

        # Turn 2: still within cache_max_turns=2 -> anchor stays at 1 -> snapshot must NOT refresh.
        ctx2 = ctx1 + [
            ContextMessage(role="assistant", text="好的记得", step_index=2),
            ContextMessage(role="user", text="炖肉钝刀第二轮", step_index=3),
        ]
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "炖肉钝刀第二轮",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-anchor",
                step_count=3,
                context_messages=ctx2,
                now_ts=now,
                cfg_override=cfg,
            )
        self.assertEqual(len(captured), 2)
        sys2 = captured[1]["messages"][0]["content"]
        self.assertEqual(sys2, sys1)
        self.assertNotIn("锚点后新增的近况卡片", sys2)

        # Turn 3: exceeds cache_max_turns=2 -> anchor resets -> snapshot refreshes.
        ctx3 = ctx2 + [
            ContextMessage(role="assistant", text="继续聊", step_index=4),
            ContextMessage(role="user", text="炖肉钝刀第三轮", step_index=5),
        ]
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "炖肉钝刀第三轮",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-anchor",
                step_count=5,
                context_messages=ctx3,
                now_ts=now,
                cfg_override=cfg,
            )
        self.assertEqual(len(captured), 3)
        sys3 = captured[2]["messages"][0]["content"]
        self.assertIn("锚点后新增的近况卡片", sys3)

        # Compaction (step_count drops) also clears & refreshes snapshot.
        conn = db.connect(self.db_path)
        try:
            ts_comp = (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
            conn.execute(
                "INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("c_after_compact", "s21", ts_comp, "room-a", "压缩后新增的近况卡片", "s", ""),
            )
            conn.commit()
        finally:
            conn.close()

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "炖肉钝刀压缩后",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-anchor",
                step_count=1,
                context_messages=[ContextMessage(role="user", text="炖肉钝刀压缩后", step_index=1)],
                now_ts=now,
                cfg_override=cfg,
            )
        self.assertEqual(len(captured), 4)
        self.assertIn("压缩后新增的近况卡片", captured[3]["messages"][0]["content"])

    def test_recent_context_disabled_when_hours_zero(self) -> None:
        cfg_off = config.from_dicts(
            {
                "rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}],
                "sources": [],
            },
            {
                "model_profiles": {
                    "test-api": {
                        "provider": "api",
                        "model": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                    }
                },
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "json",
                    "recent_context_hours": 0,
                    "recent_context_max_cards": 40,
                    "muted_cards_file": str(self.tmp / "muted.json"),
                },
            },
            base_dir=self.tmp,
            validate=False,
        )
        # Seed ledger with a stale snapshot to confirm disabling clears it.
        save_ledger(
            self.state_file,
            "conv-off",
            ConversationLedger(context_anchor_step=1, recent_context_snapshot="stale-snapshot"),
        )
        captured: list[dict] = []

        def fake_json(req, timeout=0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _fake_urlopen_response('{"ids": []}')

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-off",
                step_count=5,
                cfg_override=cfg_off,
            )

        self.assertEqual(len(captured), 1)
        sys_off = captured[0]["messages"][0]["content"]
        self.assertTrue(sys_off.startswith(GATE_SYSTEM_PROMPT))
        self.assertIn("Current conversation room (viewer): room-a", sys_off)
        self.assertNotIn("last 24h", sys_off)
        self.assertNotIn("stale-snapshot", sys_off)
        self.assertEqual(load_ledger(self.state_file, "conv-off").recent_context_snapshot, "")

    def test_room_and_topology_context_injected_and_fails_open(self) -> None:
        topo_file = self.tmp / "YARDS.md"
        topo_file.write_text("# Yard\n- room-a: Fern\n- room-b: XiaoKe\n", encoding="utf-8")

        def _make_cfg(rt_extra: dict, last24_extra: dict | None = None):
            settings: dict = {
                "model_profiles": {
                    "test-api": {
                        "provider": "api",
                        "model": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                    }
                },
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "json",
                    "muted_cards_file": str(self.tmp / "muted.json"),
                    **rt_extra,
                },
            }
            if last24_extra is not None:
                settings["last24_summary"] = last24_extra
            return config.from_dicts(
                {
                    "rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}],
                    "sources": [],
                },
                settings,
                base_dir=self.tmp,
                validate=False,
            )

        # 1) Direct runtime_inject.structure_file placed BEFORE recent_context.
        captured: list[dict] = []

        def fake_json(req, timeout=0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _fake_urlopen_response('{"ids": []}')

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-topo-direct",
                step_count=1,
                cfg_override=_make_cfg({"structure_file": str(topo_file)}),
            )
        sys1 = captured[0]["messages"][0]["content"]
        self.assertIn("Current conversation room (viewer): room-a", sys1)
        self.assertIn("room-a: Fern", sys1)
        self.assertIn("last 24h", sys1)
        self.assertLess(sys1.index("room-a: Fern"), sys1.index("last 24h"))

        # 2) Fallback to last24_summary.structure_file.
        captured.clear()
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-topo-fb",
                step_count=1,
                cfg_override=_make_cfg({}, last24_extra={"structure_file": str(topo_file)}),
            )
        self.assertIn("room-a: Fern", captured[0]["messages"][0]["content"])

        # 3) Missing structure_file fails open (viewer room line still present).
        captured.clear()
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.state_file,
                conversation_id="conv-topo-missing",
                step_count=1,
                cfg_override=_make_cfg({"structure_file": str(self.tmp / "does-not-exist.md")}),
            )
        sys3 = captured[0]["messages"][0]["content"]
        self.assertIn("Current conversation room (viewer): room-a", sys3)
        self.assertNotIn("Space / room topology:", sys3)

    def test_latency_log_records_jev_scores_and_dash_fallback(self) -> None:
        log_path = self.tmp / "scores.log"
        base_profile = {
            "test-api": {
                "provider": "api",
                "model": "test-model",
                "base_url": "https://example.invalid/v1",
                "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                "thinking_disabled": True,
            }
        }
        jev_cfg = config.from_dicts(
            {"rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}], "sources": []},
            {
                "model_profiles": base_profile,
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "jev",
                    "jev_threshold": 1.0,
                    "jev_temperature": 1.0,
                    "jev_top_logprobs": 20,
                    "timeout_seconds": 2.0,
                    "max_inject": 2,
                    "muted_cards_file": str(self.tmp / "muted.json"),
                },
            },
            base_dir=self.tmp,
            validate=False,
        )
        json_cfg = config.from_dicts(
            {"rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}], "sources": []},
            {
                "model_profiles": base_profile,
                "runtime_inject": {
                    "enabled": True,
                    "model_profile": "test-api",
                    "gate_mode": "json",
                    "timeout_seconds": 2.0,
                    "max_inject": 2,
                    "muted_cards_file": str(self.tmp / "muted.json"),
                },
            },
            base_dir=self.tmp,
            validate=False,
        )

        def fake_jev(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8"))
            tail = payload["messages"][-1]["content"]
            if "c_old_a" in tail:
                return _fake_jev_response(-0.1, -2.5)  # +2.40
            if "c_share_b" in tail:
                return _fake_jev_response(-2.1, -0.35)  # -1.75
            return _fake_jev_response(-3.0, -0.1)

        def fake_json(req, timeout=0):
            return _fake_urlopen_response('{"ids": []}')

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_jev),
        ):
            res_jev = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.tmp / "state-jev-log.json",
                conversation_id="conv-jev-log",
                cfg_override=jev_cfg,
                log_path=log_path,
            )
            res_skip = run_runtime_inject(
                "嗯",
                "room-a",
                db_path=self.db_path,
                state_file=self.tmp / "state-skip-log.json",
                conversation_id="conv-skip-log",
                cfg_override=jev_cfg,
                log_path=log_path,
            )

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_json),
        ):
            res_json = run_runtime_inject(
                "上次炖肉那把钝刀",
                "room-a",
                db_path=self.db_path,
                state_file=self.tmp / "state-json-log.json",
                conversation_id="conv-json-log",
                cfg_override=json_cfg,
                log_path=log_path,
            )

        self.assertEqual(res_jev.reason, "injected")
        self.assertEqual(res_skip.reason, "skipped_noise")
        self.assertEqual(res_json.reason, "llm_rejected")

        lines = log_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith(" scores=c_old_a:+2.40,c_share_b:-1.75"))
        self.assertTrue(lines[1].endswith(" scores=-"))
        self.assertTrue(lines[2].endswith(" scores=-"))


class TestSpreadingActivationCore(unittest.TestCase):
    def test_parse_runtime_config_spreading_activation_bounds(self):
        defaults = parse_runtime_config({})
        self.assertEqual(defaults.sibling_expand_top_k, 3)
        self.assertAlmostEqual(defaults.sibling_weight_decay, 0.7)
        self.assertEqual(defaults.momentum_turns, 3)
        self.assertAlmostEqual(defaults.momentum_decay, 0.65)
        self.assertAlmostEqual(defaults.momentum_base_score, 0.65)
        self.assertEqual(defaults.momentum_cluster_anchors, 2)

        custom = parse_runtime_config(
            {
                "runtime_inject": {
                    "sibling_expand_top_k": 0,
                    "sibling_weight_decay": 0.4,
                    "momentum_turns": 2,
                    "momentum_decay": 0.5,
                    "momentum_base_score": 0.8,
                    "momentum_cluster_anchors": 0,
                }
            }
        )
        self.assertEqual(custom.sibling_expand_top_k, 0)
        self.assertAlmostEqual(custom.sibling_weight_decay, 0.4)
        self.assertEqual(custom.momentum_turns, 2)
        self.assertAlmostEqual(custom.momentum_decay, 0.5)
        self.assertAlmostEqual(custom.momentum_base_score, 0.8)
        self.assertEqual(custom.momentum_cluster_anchors, 0)

        invalid = parse_runtime_config(
            {
                "runtime_inject": {
                    "sibling_expand_top_k": -1,
                    "sibling_weight_decay": 1.5,
                    "momentum_turns": -2,
                    "momentum_decay": 0.0,  # exclusive_min=True
                    "momentum_base_score": -0.1,
                    "momentum_cluster_anchors": True,
                }
            }
        )
        self.assertEqual(invalid.sibling_expand_top_k, 3)
        self.assertAlmostEqual(invalid.sibling_weight_decay, 0.7)
        self.assertEqual(invalid.momentum_turns, 3)
        self.assertAlmostEqual(invalid.momentum_decay, 0.65)
        self.assertAlmostEqual(invalid.momentum_base_score, 0.65)
        self.assertEqual(invalid.momentum_cluster_anchors, 2)

    def test_active_momentum_seeds_decay_expiry_and_compaction(self):
        cfg = RuntimeConfig(momentum_turns=3, momentum_decay=0.5, momentum_base_score=0.8)
        ledger = ConversationLedger(
            turn=3,
            last_step_count=10,
            cooldown={"a": 3, "b": 2, "c": 1, "expired": 0},
        )
        # next_turn = 4 -> ages: a=1 (0.8), b=2 (0.4), c=3 (0.2), expired=4 (dropped)
        seeds = active_momentum_seeds(ledger, cfg, step_count=12)
        self.assertEqual(seeds, [("a", 0.8), ("b", 0.4), ("c", 0.2)])

        # Compaction resets momentum.
        self.assertEqual(active_momentum_seeds(ledger, cfg, step_count=5), [])

        # Zero turns or zero base score disables momentum.
        self.assertEqual(
            active_momentum_seeds(ledger, RuntimeConfig(momentum_turns=0), step_count=12),
            [],
        )
        self.assertEqual(
            active_momentum_seeds(ledger, RuntimeConfig(momentum_base_score=0.0), step_count=12),
            [],
        )

    def test_merge_activated_candidates_dedup_max_score_and_limit(self):
        base = [
            _cand("c1", score=1.0, cluster_id="cl1"),
            _cand("c2", score=0.5, cluster_id=""),
        ]
        extra = [
            _cand("c1", score=0.7, cluster_id="cl_other"),  # lower score, keep 1.0 & cl1
            _cand("c2", score=0.9, cluster_id="cl2"),       # higher score, keep 0.9 & fill cl2
            _cand("c3", score=0.8, cluster_id="cl3"),       # new card
            _cand("c4", score=0.0, cluster_id="cl4"),       # non-positive ignored
        ]
        merged = merge_activated_candidates(base, extra, limit=2)
        self.assertEqual([c.card_id for c in merged], ["c1", "c2"])
        self.assertAlmostEqual(merged[0].score, 1.0)
        self.assertEqual(merged[0].cluster_id, "cl1")
        self.assertAlmostEqual(merged[1].score, 0.9)
        self.assertEqual(merged[1].cluster_id, "cl2")

        merged_all = merge_activated_candidates(base, extra, limit=5)
        self.assertEqual([c.card_id for c in merged_all], ["c1", "c2", "c3"])
        self.assertEqual(merge_activated_candidates(base, extra, limit=0), [])

    def test_prune_momentum_seeds_ledger_roundtrip_and_reset(self):
        cfg = RuntimeConfig(momentum_turns=3, momentum_decay=0.5, momentum_base_score=0.8)
        ledger = ConversationLedger(
            turn=2,
            last_step_count=10,
            cooldown={"seed_bad": 2, "seed_good": 2, "seed_idle": 2},
        )
        pruned = prune_momentum_seeds(
            ledger,
            {
                "seed_bad": {"n1", "n2"},
                "seed_good": {"n3", "n4"},
                "seed_idle": set(),
            },
            selected_ids={"n3"},
        )
        self.assertEqual(pruned.pruned_momentum, ["seed_bad"])
        # active_momentum_seeds skips pruned seed_bad.
        seeds = active_momentum_seeds(pruned, cfg, step_count=12)
        self.assertEqual([cid for cid, _ in seeds], ["seed_good", "seed_idle"])

        # Round-trip preserves pruned_momentum; missing field defaults to [].
        restored = ConversationLedger.from_dict(pruned.to_dict())
        self.assertEqual(restored.pruned_momentum, ["seed_bad"])
        legacy_raw = pruned.to_dict()
        legacy_raw.pop("pruned_momentum", None)
        self.assertEqual(ConversationLedger.from_dict(legacy_raw).pruned_momentum, [])

        # Re-injecting a pruned seed un-prunes it.
        reinjected = record_injected(pruned, ["seed_bad"])
        self.assertEqual(reinjected.pruned_momentum, [])

        # Compaction clears pruned_momentum.
        _, compacted, _ = evaluate_candidates(
            [_cand("x1")],
            pruned,
            cfg,
            step_count=2,
        )
        self.assertEqual(compacted.pruned_momentum, [])


class TestSpreadingActivationIntegration(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.db_path = self.tmp / "memory.db"
        self.muted_path = self.tmp / "muted.json"
        self._build_db()

    def tearDown(self):
        self._tmpdir.cleanup()

    def _insert_card(
        self,
        conn: sqlite3.Connection,
        card_id: str,
        session_id: str,
        turn_start: int,
        ts: str,
        room: str,
        headline: str,
        share: str,
        private: str = "",
        cluster_id: str | None = None,
        salience: float | None = None,
        is_key: int = 0,
    ) -> None:
        conn.execute(
            """
            INSERT INTO cards (card_id, session_id, turn_start, timestamp, room, headline, share, private)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (card_id, session_id, turn_start, ts, room, headline, share, private),
        )
        conn.execute(
            """
            INSERT INTO cards_fts (card_id, headline, share, private)
            VALUES (?, ?, ?, ?)
            """,
            (
                card_id,
                db._jieba_seg(headline),
                db._jieba_seg(share),
                db._jieba_seg(private),
            ),
        )
        if cluster_id:
            conn.execute(
                "INSERT OR IGNORE INTO clusters (cluster_id, summary, level) VALUES (?, ?, 0)",
                (cluster_id, cluster_id),
            )
            conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
                (card_id, cluster_id),
            )
        if salience is not None:
            conn.execute(
                """
                INSERT INTO card_salience (card_id, salience, is_key, key_scope)
                VALUES (?, ?, ?, 'share')
                """,
                (card_id, salience, is_key),
            )

    def _build_db(self) -> None:
        conn = db.connect(self.db_path)
        try:
            old_ts = "2026-10-10T10:00:00Z"
            recent_ts = (
                (datetime.now(timezone.utc) - timedelta(hours=2))
                .isoformat()
                .replace("+00:00", "Z")
            )
            # Same session: plan (#1), emotion (#2), muted (#3), recent (#4), cross-room private (#5).
            self._insert_card(
                conn,
                "sessA#1",
                "sessA",
                1,
                old_ts,
                "room-a",
                "Tello白卡加GCP俄勒冈方案",
                "总账月租三十美元左右",
                cluster_id="cl_risk",
                salience=5.0,
            )
            self._insert_card(
                conn,
                "sessA#2",
                "sessA",
                2,
                old_ts,
                "room-a",
                "为了省钱克制少找小克觉得委屈",
                "情绪低落怕二月结束",
                cluster_id="cl_emotion",
                salience=3.0,
            )
            self._insert_card(
                conn,
                "sessA#3",
                "sessA",
                3,
                old_ts,
                "room-a",
                "已静音的邻居卡",
                "静音内容",
                cluster_id="cl_muted",
                salience=1.0,
            )
            self._insert_card(
                conn,
                "sessA#4",
                "sessA",
                4,
                recent_ts,
                "room-a",
                "两小时前刚聊过的邻居卡",
                "最近内容",
                cluster_id="cl_recent",
                salience=1.0,
            )
            # Cross-room private-only sibling card (share='' -> invisible to room-a).
            self._insert_card(
                conn,
                "sessA#5",
                "sessA",
                0,
                old_ts,
                "room-b",
                "B房绝密邻居标题",
                "",
                private="B房绝对不能泄漏的私密",
                cluster_id="cl_secret",
            )
            # High-salience anchor in cl_emotion (different session).
            self._insert_card(
                conn,
                "sessB#1",
                "sessB",
                1,
                old_ts,
                "room-a",
                "情绪锚点关键卡",
                "长期预算与情绪死结锚点",
                cluster_id="cl_emotion",
                salience=10.0,
                is_key=1,
            )
            # Low-salience card in cl_emotion (should lose to sessB#1 when anchor limit=1).
            self._insert_card(
                conn,
                "sessC#1",
                "sessC",
                1,
                old_ts,
                "room-a",
                "普通情绪卡片",
                "日常碎片",
                cluster_id="cl_emotion",
                salience=0.5,
                is_key=0,
            )
            # Cross-room private-only card in cl_emotion (must never leak as anchor).
            self._insert_card(
                conn,
                "sessD#1",
                "sessD",
                1,
                old_ts,
                "room-b",
                "B房情绪绝密",
                "",
                private="绝对保密",
                cluster_id="cl_emotion",
                salience=99.0,
                is_key=1,
            )
            conn.commit()
        finally:
            conn.close()

    def _make_cfg(self, **rt_overrides):
        base_rt = {
            "enabled": True,
            "model_profile": "test-api",
            "gate_mode": "jev",
            "timeout_seconds": 2.0,
            "max_inject": 2,
            "candidate_limit": 6,
            "muted_cards_file": str(self.muted_path),
            "sibling_expand_top_k": 3,
            "sibling_weight_decay": 0.7,
            "momentum_turns": 3,
            "momentum_decay": 0.65,
            "momentum_base_score": 0.65,
            "momentum_cluster_anchors": 1,
        }
        base_rt.update(rt_overrides)
        return config.from_dicts(
            {"rooms": [{"name": "room-a", "outputs": {"runtime_inject": True}}], "sources": []},
            {
                "model_profiles": {
                    "test-api": {
                        "provider": "api",
                        "api_type": "openai",
                        "base_url": "https://example.invalid/v1",
                        "api_key_env": "TEST_NEROLI_RUNTIME_KEY",
                        "model": "deepseek-chat",
                    }
                },
                "runtime_inject": base_rt,
            },
            base_dir=self.tmp,
            validate=False,
        )

    def test_sibling_expansion_respects_policy_recency_and_mute(self):
        self.muted_path.write_text(
            json.dumps({"muted_card_ids": ["sessA#3"]}),
            encoding="utf-8",
        )
        seen_ids: list[str] = []

        def fake_jev(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8"))
            tail = payload["messages"][-1]["content"]
            for cid in ("sessA#1", "sessA#2", "sessA#3", "sessA#4", "sessA#5"):
                if cid in tail:
                    seen_ids.append(cid)
            if "sessA#2" in tail:
                return _fake_jev_response(-0.1, -3.0)
            return _fake_jev_response(-3.0, -0.1)

        cfg = self._make_cfg()
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=fake_jev),
        ):
            res = run_runtime_inject(
                "克制少找小克觉得委屈",
                "room-a",
                db_path=self.db_path,
                state_file=self.tmp / "state-sib.json",
                conversation_id="conv-sib",
                cfg_override=cfg,
                log_path=self.tmp / "sib.log",
            )

        self.assertEqual(res.reason, "injected")
        self.assertIn("sessA#2", seen_ids)
        # Adjacent visible plan card (#1) is pulled in via sibling expansion.
        self.assertIn("sessA#1", seen_ids)
        # Muted (#3), recent <24h (#4), and cross-room private-only (#5) are excluded.
        self.assertNotIn("sessA#3", seen_ids)
        self.assertNotIn("sessA#4", seen_ids)
        self.assertNotIn("sessA#5", seen_ids)

    def test_session_momentum_pulls_sibling_and_cluster_anchor_on_zero_hit_turn(self):
        state_file = self.tmp / "state-mom.json"
        # Disable Layer 1 sibling expansion so Turn 1 evaluates only sessA#2 and
        # Turn 2 cleanly proves Layer 2 momentum pulls both sessA#1 and sessB#1.
        cfg = self._make_cfg(
            sibling_expand_top_k=0,
            momentum_cluster_anchors=1,
            rejected_cooldown_turns=4,
        )
        evaluated_per_turn: list[list[str]] = []

        def make_fake_jev(turn_bucket: list[str], accept_ids: set[str]):
            def _handler(req, timeout=0):
                payload = json.loads(req.data.decode("utf-8"))
                tail = payload["messages"][-1]["content"]
                for cid in ("sessA#1", "sessA#2", "sessA#3", "sessA#4", "sessA#5", "sessB#1", "sessC#1", "sessD#1"):
                    if cid in tail:
                        turn_bucket.append(cid)
                        if cid in accept_ids:
                            return _fake_jev_response(-0.1, -3.0)
                        break
                return _fake_jev_response(-3.0, -0.1)

            return _handler

        # Turn 1: matches sessA#2 directly and injects it.
        t1_ids: list[str] = []
        evaluated_per_turn.append(t1_ids)
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch(
                "urllib.request.urlopen",
                side_effect=make_fake_jev(t1_ids, {"sessA#2"}),
            ),
        ):
            r1 = run_runtime_inject(
                "克制少找小克觉得委屈",
                "room-a",
                db_path=self.db_path,
                state_file=state_file,
                conversation_id="conv-mom",
                step_count=10,
                cfg_override=cfg,
                log_path=self.tmp / "mom.log",
            )
        self.assertEqual(r1.selected_ids, ["sessA#2"])

        # Turn 2: zero keyword hits, yet momentum pulls sibling sessA#1 and top-salience anchor sessB#1.
        t2_ids: list[str] = []
        evaluated_per_turn.append(t2_ids)
        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch(
                "urllib.request.urlopen",
                side_effect=make_fake_jev(t2_ids, set()),
            ),
        ):
            r2 = run_runtime_inject(
                "并非只想花二十块",
                "room-a",
                db_path=self.db_path,
                state_file=state_file,
                conversation_id="conv-mom",
                step_count=14,
                cfg_override=cfg,
                log_path=self.tmp / "mom.log",
            )
        self.assertEqual(r2.reason, "llm_rejected")
        self.assertIn("sessA#1", t2_ids)
        self.assertIn("sessB#1", t2_ids)
        self.assertNotIn("sessC#1", t2_ids)
        self.assertNotIn("sessD#1", t2_ids)
        self.assertNotIn("sessA#5", t2_ids)

        # Turn 3: seed was pruned after Turn 2 rejected all its evaluated neighbors,
        # so the zero-hit turn yields no_candidates directly.
        r3 = run_runtime_inject(
            "唉真的太纠结了",
            "room-a",
            db_path=self.db_path,
            state_file=state_file,
            conversation_id="conv-mom",
            step_count=18,
            cfg_override=cfg,
            no_llm=True,
            log_path=self.tmp / "mom.log",
        )
        self.assertEqual(r3.reason, "no_candidates")

        # Compaction (step_count drops below last_step_count=18) resets momentum -> no_candidates.
        r4 = run_runtime_inject(
            "唉真的太纠结了",
            "room-a",
            db_path=self.db_path,
            state_file=state_file,
            conversation_id="conv-mom",
            step_count=2,
            cfg_override=cfg,
            no_llm=True,
            log_path=self.tmp / "mom.log",
        )
        self.assertEqual(r4.reason, "no_candidates")

    def test_momentum_seed_pruned_when_all_evaluated_neighbors_rejected(self):
        state_file = self.tmp / "state-prune.json"
        # rejected_cooldown_turns=0 isolates pruning: Turn 3 returns no_candidates
        # only if sessA#2 was actually pruned after Turn 2 rejected its neighbors.
        cfg = self._make_cfg(
            sibling_expand_top_k=0,
            momentum_turns=3,
            momentum_cluster_anchors=1,
            rejected_cooldown_turns=0,
        )

        def accept_only_seed(req, timeout=0):
            payload = json.loads(req.data.decode("utf-8"))
            tail = payload["messages"][-1]["content"]
            if "sessA#2" in tail:
                return _fake_jev_response(-0.1, -3.0)
            return _fake_jev_response(-3.0, -0.1)

        def reject_all(req, timeout=0):
            return _fake_jev_response(-3.0, -0.1)

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=accept_only_seed),
        ):
            r1 = run_runtime_inject(
                "克制少找小克觉得委屈",
                "room-a",
                db_path=self.db_path,
                state_file=state_file,
                conversation_id="conv-prune",
                step_count=10,
                cfg_override=cfg,
                log_path=self.tmp / "prune.log",
            )
        self.assertEqual(r1.selected_ids, ["sessA#2"])

        with (
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch("urllib.request.urlopen", side_effect=reject_all),
        ):
            r2 = run_runtime_inject(
                "并非只想花二十块",
                "room-a",
                db_path=self.db_path,
                state_file=state_file,
                conversation_id="conv-prune",
                step_count=14,
                cfg_override=cfg,
                log_path=self.tmp / "prune.log",
            )
        self.assertEqual(r2.reason, "llm_rejected")
        self.assertIn("sessA#2", load_ledger(state_file, "conv-prune").pruned_momentum)

        # Turn 3: seed is pruned so zero-keyword turn yields no_candidates.
        r3 = run_runtime_inject(
            "唉真的太纠结了",
            "room-a",
            db_path=self.db_path,
            state_file=state_file,
            conversation_id="conv-prune",
            step_count=18,
            cfg_override=cfg,
            no_llm=True,
            log_path=self.tmp / "prune.log",
        )
        self.assertEqual(r3.reason, "no_candidates")


        self.assertEqual(r3.reason, "no_candidates")


class TestLeafClusterTreeIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db_path = self.tmp / "fragments.db"

    def tearDown(self) -> None:
        self._td.cleanup()

    def _insert_card(
        self,
        conn: sqlite3.Connection,
        cid: str,
        *,
        room: str,
        headline: str,
        share: str,
        private: str = "",
        tags: Sequence[str] = (),
        cluster_id: str | None = None,
        is_key: int = 0,
        salience: float = 0.0,
        ts: str = "2026-10-10T10:00:00Z",
    ) -> None:
        conn.execute(
            """
            INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, f"s_{cid}", ts, room, headline, share, private),
        )
        conn.execute(
            """
            INSERT INTO cards_fts (card_id, headline, share, private)
            VALUES (?, ?, ?, ?)
            """,
            (
                cid,
                db._jieba_seg(headline),
                db._jieba_seg(share),
                db._jieba_seg(private),
            ),
        )
        for tag in tags:
            conn.execute(
                "INSERT INTO card_tags (card_id, tag) VALUES (?, ?)",
                (cid, tag),
            )
        if cluster_id is not None:
            conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
                (cid, cluster_id),
            )
            conn.execute(
                "INSERT INTO card_salience (card_id, salience, is_key) VALUES (?, ?, ?)",
                (cid, salience, is_key),
            )

    def _insert_cluster(
        self,
        conn: sqlite3.Connection,
        cluster_id: str,
        parent_cluster_id: str | None,
        level: int,
        summary: str = "",
    ) -> None:
        conn.execute(
            "INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES (?, ?, ?, ?)",
            (cluster_id, summary, parent_cluster_id, level),
        )

    def test_build_index_gates_dedups_filters_generic_and_blocks_l1(self) -> None:
        # Hierarchy:
        #   root (L1) -> branch (L2) -> sub (L3) -> leaf_a (L4), leaf_b (L4)
        #   root (L1) -> leaf_l2 (L2)
        meta = [
            ("root", None, 1),
            ("branch", "root", 2),
            ("sub", "branch", 3),
            ("leaf_a", "sub", 4),
            ("leaf_b", "sub", 4),
            ("leaf_l2", "root", 2),
        ]
        # leaf_a has 2 cards: card c1 has BOTH alias "黑魔" and canon "黑魔法师" -> dedups to cnt=1, ratio=0.5 >= 0.25 (kept!)
        # leaf_big has 10 cards: "偶发词" appears in 1 card -> cnt=1 < 2 and ratio=0.1 < 0.25 (dropped!)
        # "日常" is stop term (dropped!)
        # "泛用词" appears in 25 leaves (> max(20, 0.25*N)) -> generic (dropped!)
        meta.extend((f"g{i}", "root", 2) for i in range(25))
        meta.append(("leaf_big", "branch", 3))

        cluster_cards: list[tuple[str, str]] = [
            ("leaf_a", "c1"),
            ("leaf_a", "c2"),
            ("leaf_b", "c3"),
            ("leaf_l2", "c4"),
        ]
        cluster_terms: list[tuple[str, str, str]] = [
            ("leaf_a", "c1", "黑魔"),
            ("leaf_a", "c1", "黑魔法师"),
            ("leaf_a", "c1", "日常"),
            ("leaf_a", "c2", "ff14"),
            ("leaf_a", "c1", "ff14"),
            ("leaf_b", "c3", "ff14"),
            ("leaf_l2", "c4", "单独词"),
        ]
        for i in range(10):
            cid = f"big_{i}"
            cluster_cards.append(("leaf_big", cid))
            cluster_terms.append(("leaf_big", cid, "泛用词"))
            if i == 0:
                cluster_terms.append(("leaf_big", cid, "偶发词"))
            if i < 2:
                cluster_terms.append(("leaf_big", cid, "够次数"))
        for i in range(25):
            cl = f"g{i}"
            cluster_cards.append((cl, f"gc{i}"))
            cluster_terms.append((cl, f"gc{i}", "泛用词"))

        idx = build_leaf_cluster_index(
            cluster_cards,
            cluster_terms,
            meta,
            alias_rows=[("黑魔", "黑魔法师")],
            stop_terms={"日常"},
            min_term_count=2,
            min_term_ratio=0.25,
            generic_frac=0.25,
        )
        # Dedup check: 黑魔法师 count in leaf_a must be 1, not 2.
        la_entry = [e for e in idx.postings["黑魔法师"] if e[0] == "leaf_a"]
        self.assertEqual(len(la_entry), 1)
        self.assertEqual(la_entry[0][1], 1)

        # Gate check: 够次数 (cnt=2 in 10 cards, ratio=0.2) kept; 偶发词 (cnt=1, ratio=0.1) dropped.
        self.assertIn("够次数", idx.postings)
        self.assertNotIn("偶发词", idx.postings)
        self.assertNotIn("日常", idx.postings)
        self.assertNotIn("泛用词", idx.postings)

        # Level-1 cluster MUST NEVER be in parent_children.
        self.assertNotIn("root", idx.parent_children)
        self.assertIn("sub", idx.parent_children)
        self.assertEqual(idx.parent_children["sub"], ("leaf_a", "leaf_b"))
        self.assertIn("branch", idx.parent_children)
        self.assertEqual(idx.parent_children["branch"], ("leaf_a", "leaf_b", "leaf_big"))
        self.assertIsNone(idx.leaves["leaf_l2"].l2_ancestor_id)

    def test_score_leaf_clusters_resonance_mute_and_l2_sibling_expansion(self) -> None:
        # Build hierarchy:
        #   root (L1) -> b_eval (L2) -> l_f1 (L3), l_f2 (L3), l_piv (L3)
        #   root (L1) -> b_life (L2) -> l_bath (L3)
        meta = [
            ("root", None, 1),
            ("b_eval", "root", 2),
            ("l_f1", "b_eval", 3),
            ("l_f2", "b_eval", 3),
            ("l_piv", "b_eval", 3),
            ("b_life", "root", 2),
            ("l_bath", "b_life", 3),
            ("l_muted", "b_eval", 3),
        ]
        # Add filler clusters so IDF is meaningfully > 1.
        meta.extend((f"fill_{i}", "root", 2) for i in range(12))

        cards: list[tuple[str, str]] = []
        terms: list[tuple[str, str, str]] = []
        for cl, tags, n in [
            ("l_f1", ["fellowship", "英语", "考试"], 4),
            ("l_f2", ["fellowship", "申请"], 4),
            ("l_piv", ["pivotal", "rl"], 3),
            ("l_muted", ["fellowship", "英语"], 3),
            ("l_bath", ["洗澡", "热水器"], 4),
        ]:
            for i in range(n):
                cid = f"{cl}_{i}"
                cards.append((cl, cid))
                for t in tags:
                    terms.append((cl, cid, t))
        for i in range(12):
            cl = f"fill_{i}"
            cards.append((cl, f"{cl}_0"))
            terms.append((cl, f"{cl}_0", f"topic_{i}"))

        idx = build_leaf_cluster_index(cards, terms, meta, min_term_count=2, min_term_ratio=0.25)

        # Multi-term resonance + sibling expansion: fellowship hits l_f1 and l_f2 under b_eval (L2)
        # -> l_piv (sibling under b_eval) gets expanded with decay, while l_muted is excluded.
        scored = score_leaf_clusters(
            idx,
            [(["洗澡", "fellowship", "英语", "考试"], 1.0)],
            muted_cluster_ids={"l_muted"},
            min_score=1.5,
            top_clusters=4,
            sibling_decay=0.5,
        )
        scored_ids = [cid for cid, _ in scored]
        self.assertEqual(scored_ids[0], "l_f1")
        self.assertNotIn("l_muted", scored_ids)
        self.assertIn("l_piv", scored_ids)
        # l_f1 (3 matched terms) must strictly outrank l_bath (1 matched term).
        score_map = dict(scored)
        self.assertGreater(score_map["l_f1"], score_map.get("l_bath", 0.0))

        # High min_score filters weak hits cleanly.
        self.assertEqual(
            score_leaf_clusters(idx, [(["洗澡"], 1.0)], min_score=999.0, top_clusters=4),
            [],
        )

    def test_fuse_rrf_candidates_dual_fallback_resonance_and_scale(self) -> None:
        a = _cand("a", cluster_id="", score=10.0)
        b = _cand("b", cluster_id="c2", score=9.0)
        c = _cand("c", cluster_id="c3", score=8.0)
        d = _cand("d", cluster_id="c4", score=7.0)
        a_tree = RuntimeCandidate(
            card_id="a", timestamp=a.timestamp, headline=a.headline, room=a.room,
            cluster_id="c1", score=5.0, tags="t1",
        )
        # Card 'a' appears in both lists -> resonance beats rank-0 of single list.
        fused = fuse_rrf_candidates(
            [(1.2, [c, a_tree]), (1.0, [a, b, d])],
            k=10,
            limit=3,
        )
        self.assertEqual([x.card_id for x in fused], ["a", "c", "b"])
        self.assertEqual(fused[0].cluster_id, "c1")
        self.assertEqual(fused[0].tags, "t1")
        # Scale check: rank-0 single-list weight (1.2) exceeds momentum_base_score (0.65).
        single = fuse_rrf_candidates([(1.2, [c]), (1.0, [])], k=10, limit=5)
        self.assertEqual([x.card_id for x in single], ["c"])
        self.assertAlmostEqual(single[0].score, 1.2, places=6)
        self.assertGreater(single[0].score, RuntimeConfig().momentum_base_score)

    def test_privacy_isolation_and_turn1_tree_rrf_recall(self) -> None:
        conn = db.connect(self.db_path)
        try:
            self._insert_cluster(conn, "root", None, 1, "root")
            self._insert_cluster(conn, "b_eval", "root", 2, "eval")
            self._insert_cluster(conn, "l_fellow", "b_eval", 3, "fellowship")
            self._insert_cluster(conn, "l_lasr", "b_eval", 3, "lasr")
            self._insert_cluster(conn, "l_b_priv", "root", 2, "b_priv")

            # Room A fellowship cluster (two cards with 'fellowship' + '英语')
            self._insert_card(
                conn, "a_f1", room="room-a", headline="申请记录", share="讨论了申请节奏",
                tags=["fellowship", "英语"], cluster_id="l_fellow", is_key=1, salience=5.0,
            )
            self._insert_card(
                conn, "a_f2", room="room-a", headline="口语复盘", share="准备面试材料",
                tags=["fellowship", "英语"], cluster_id="l_fellow", is_key=0, salience=1.0,
            )
            # Room A lasr sibling cluster under same L2 b_eval (NO literal 'fellowship'!)
            self._insert_card(
                conn, "a_lasr_key", room="room-a", headline="LASR考场", share="当时题太紧没写完",
                tags=["fellowship", "lasr"], cluster_id="l_lasr", is_key=1, salience=6.0,
            )
            self._insert_card(
                conn, "a_lasr_2", room="room-a", headline="LASR复盘", share="复盘时间分配",
                tags=["fellowship", "lasr"], cluster_id="l_lasr", is_key=0, salience=2.0,
            )
            # Room B private cards must NOT leak into room-a's index.
            self._insert_card(
                conn, "b_p1", room="room-b", headline="B私事1", share="",
                private="私密", tags=["fellowship", "秘密词"], cluster_id="l_b_priv", is_key=1,
            )
            self._insert_card(
                conn, "b_p2", room="room-b", headline="B私事2", share="",
                private="私密", tags=["fellowship", "秘密词"], cluster_id="l_b_priv", is_key=1,
            )
            conn.commit()
        finally:
            conn.close()

        ro = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            idx_a = load_leaf_cluster_index(ro, policy.parse_view("room-a"))
            idx_b = load_leaf_cluster_index(ro, policy.parse_view("room-b"))
        finally:
            ro.close()

        self.assertIn("l_fellow", idx_a.leaves)
        self.assertNotIn("l_b_priv", idx_a.leaves)
        self.assertNotIn("秘密词", idx_a.postings)
        self.assertIn("秘密词", idx_b.postings)

        self.assertEqual(RuntimeConfig().candidate_limit, 8)

        cfg_tree = config.Config(
            rooms=(config.RoomConfig(name="room-a", outputs=("runtime_inject",)),),
            settings={
                "runtime_inject": {
                    "enabled": True,
                    "candidate_limit": 8,
                    "max_inject": 4,
                    "tree_enabled": True,
                    "tree_min_score": 0.5,
                }
            },
        )
        res = run_runtime_inject(
            "英语好差fellowship考伤了",
            "room-a",
            db_path=self.db_path,
            state_file=self.tmp / "state_tree.json",
            conversation_id="conv-tree-on",
            cfg_override=cfg_tree,
            no_llm=True,
            log_path=self.tmp / "tree.log",
        )
        self.assertIn("a_f1", res.selected_ids)
        self.assertIn("a_lasr_key", res.selected_ids)
        self.assertNotIn("b_p1", res.selected_ids)

    def test_leaf_cluster_cache_reuses_and_invalidates_on_db_change(self) -> None:
        conn = db.connect(self.db_path)
        try:
            self._insert_cluster(conn, "root", None, 1, "root")
            self._insert_cluster(conn, "l1", "root", 2, "l1")
            self._insert_card(conn, "c1", room="room-a", headline="h1", share="s1", tags=["甲词", "乙词"], cluster_id="l1")
            self._insert_card(conn, "c2", room="room-a", headline="h2", share="s2", tags=["甲词", "乙词"], cluster_id="l1")
            conn.commit()
        finally:
            conn.close()

        cache = LeafClusterCache()
        view = policy.parse_view("room-a")
        ro = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            with patch("runtime_inject.tree_index.load_leaf_cluster_index", wraps=load_leaf_cluster_index) as spy:
                idx1 = cache.get(ro, self.db_path, view)
                idx2 = cache.get(ro, self.db_path, view)
                self.assertEqual(spy.call_count, 1)
                self.assertIs(idx1, idx2)
        finally:
            ro.close()

        rw = db.connect(self.db_path)
        try:
            self._insert_card(rw, "c3", room="room-a", headline="h3", share="s3", tags=["丙词"], cluster_id="l1")
            self._insert_card(rw, "c4", room="room-a", headline="h4", share="s4", tags=["丙词"], cluster_id="l1")
            rw.commit()
        finally:
            rw.close()

        ro = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            with patch("runtime_inject.tree_index.load_leaf_cluster_index", wraps=load_leaf_cluster_index) as spy:
                idx3 = cache.get(ro, self.db_path, view)
                self.assertEqual(spy.call_count, 1)
                self.assertIn("丙词", idx3.postings)
        finally:
            ro.close()

    def test_daemon_server_wires_tree_cache(self) -> None:
        conn = db.connect(self.db_path)
        try:
            self._insert_cluster(conn, "root", None, 1, "root")
            self._insert_cluster(conn, "l1", "root", 2, "l1")
            self._insert_card(conn, "d1", room="room-a", headline="h1", share="冻疮", tags=["冻疮", "喜辽妥"], cluster_id="l1")
            self._insert_card(conn, "d2", room="room-a", headline="h2", share="冻疮", tags=["冻疮", "喜辽妥"], cluster_id="l1")
            conn.commit()
        finally:
            conn.close()

        sock_path = self.tmp / "rt.sock"
        cfg = config.Config(
            rooms=(config.RoomConfig(name="room-a", outputs=("runtime_inject",)),),
            settings={"runtime_inject": {"enabled": True, "tree_enabled": True}},
        )
        server = RuntimeDaemonServer(
            socket_path=sock_path,
            db_path=self.db_path,
            cfg_override=cfg,
            log_path=self.tmp / "daemon.log",
        )
        try:
            self.assertIsInstance(server.tree_cache, LeafClusterCache)
            server.tree_cache.warm_up(
                self.db_path,
                [policy.parse_view("room-a")],
                opener=lambda p: sqlite3.connect(f"file:{p}?mode=ro", uri=True),
            )
            ro = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            try:
                with patch("runtime_inject.tree_index.load_leaf_cluster_index") as spy:
                    idx = server.tree_cache.get(ro, self.db_path, policy.parse_view("room-a"))
                    spy.assert_not_called()
                    self.assertIn("喜辽妥", idx.postings)
            finally:
                ro.close()
        finally:
            server.server_close()
            server.cleanup_socket()


class TestHysteresisAutoMute(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db_path = self.tmp / "fragments.db"
        self.muted_path = self.tmp / "muted.json"

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_legacy_json_migration_and_three_key_save(self) -> None:
        self.muted_path.write_text(
            json.dumps({"muted_card_ids": ["s2", "s1"]}),
            encoding="utf-8",
        )
        seeds, autos = load_mute_state(self.muted_path)
        self.assertEqual(seeds, {"s1", "s2"})
        self.assertEqual(autos, set())

        save_mute_state(self.muted_path, seeds, {"a1", "s1"})
        raw = json.loads(self.muted_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["seed_card_ids"], ["s1", "s2"])
        self.assertEqual(raw["auto_muted_card_ids"], ["a1"])
        self.assertEqual(raw["muted_card_ids"], ["a1", "s1", "s2"])
        self.assertEqual(load_muted_card_ids(self.muted_path), {"a1", "s1", "s2"})

    def test_hysteresis_infect_deadband_clear_and_anti_self_lock(self) -> None:
        seeds = {"seed_inf1", "seed_inf2", "seed_inf3", "seed_db", "seed_clr"}
        autos = {"auto_db", "auto_clr", "auto_lock1", "auto_lock2", "auto_orphan"}
        clusters = {
            # 3/4 = 0.75 >= 0.7 with seed -> infect new1
            "c_infect": ["seed_inf1", "seed_inf2", "seed_inf3", "new1"],
            # 2/4 = 0.50 in [0.3, 0.7) with seed -> keep auto_db, do NOT infect db_new1/2
            "c_deadband": ["seed_db", "auto_db", "db_new1", "db_new2"],
            # 2/10 = 0.20 < 0.3 with seed -> clear auto_clr, keep seed_clr untouched
            "c_clear": ["seed_clr", "auto_clr"] + [f"clean_{i}" for i in range(8)],
            # 2/2 = 1.00 BUT zero seed anchor -> anti-self-lock clears BOTH auto cards!
            "c_noselflock": ["auto_lock1", "auto_lock2"],
        }
        next_auto, stats = propagate_hysteresis_mutes(
            seeds, autos, clusters, infect_ratio=0.7, clear_ratio=0.3
        )
        self.assertEqual(next_auto, {"new1", "auto_db"})
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["removed"], 4)  # auto_clr, auto_lock1, auto_lock2, auto_orphan
        self.assertEqual(stats["infected_clusters"], 1)
        self.assertEqual(stats["cleared_clusters"], 2)  # c_clear, c_noselflock

    def test_cli_sync_mutes_and_unmute_card(self) -> None:
        conn = db.connect(self.db_path)
        try:
            for cid in ("e1", "e2", "e3", "e_new", "l_auto"):
                conn.execute(
                    """
                    INSERT INTO cards (card_id, session_id, timestamp, room, headline, share, private)
                    VALUES (?, ?, '2026-10-10T10:00:00Z', 'room-a', ?, ?, '')
                    """,
                    (cid, f"s_{cid}", cid, cid),
                )
            conn.execute("INSERT INTO clusters (cluster_id, summary, level) VALUES ('c_eng', 'eng', 0)")
            for cid in ("e1", "e2", "e3", "e_new"):
                conn.execute(
                    "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'c_eng', 'primary')",
                    (cid,),
                )
            conn.execute("INSERT INTO clusters (cluster_id, summary, level) VALUES ('c_life', 'life', 0)")
            conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('l_auto', 'c_life', 'primary')"
            )
            conn.commit()
        finally:
            conn.close()

        # e1, e2, e3 are seeds (3/4=0.75 -> infect e_new); l_auto has no seed -> cleared.
        save_mute_state(self.muted_path, {"e1", "e2", "e3"}, {"l_auto"})
        rc = runtime_main([
            "--sync-mutes",
            "--db", str(self.db_path),
            "--muted-file", str(self.muted_path),
        ])
        self.assertEqual(rc, 0)
        seeds, autos = load_mute_state(self.muted_path)
        self.assertEqual(seeds, {"e1", "e2", "e3"})
        self.assertEqual(autos, {"e_new"})

        rc2 = runtime_main([
            "--unmute-card", "e_new", "e3",
            "--muted-file", str(self.muted_path),
        ])
        self.assertEqual(rc2, 0)
        seeds2, autos2 = load_mute_state(self.muted_path)
        self.assertEqual(seeds2, {"e1", "e2"})
        self.assertEqual(autos2, set())


class TestRuntimeInjectRefactorRegressions(unittest.TestCase):
    def test_all_submodule_type_hints_resolve(self) -> None:
        for info in pkgutil.iter_modules(runtime_inject.__path__, "runtime_inject."):
            mod = importlib.import_module(info.name)
            for name, obj in inspect.getmembers(mod):
                if getattr(obj, "__module__", None) != mod.__name__:
                    continue
                if inspect.isfunction(obj):
                    typing.get_type_hints(obj)
                elif inspect.isclass(obj):
                    typing.get_type_hints(obj)
                    for mname, mobj in inspect.getmembers(obj, predicate=inspect.isfunction):
                        with self.subTest(module=mod.__name__, cls=name, method=mname):
                            typing.get_type_hints(mobj)

    def test_mute_collection_inputs_and_malformed_json_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            muted_path = Path(td) / "muted.json"
            save_mute_state(muted_path, {"a": 1, "b": 2}.keys(), {"c": 3}.keys())
            self.assertEqual(load_mute_state(muted_path), ({"a", "b"}, {"c"}))

            save_muted_card_ids(muted_path, {"x": 1}.keys())
            self.assertEqual(load_mute_state(muted_path), ({"x"}, set()))

            for bad_val in ("not-a-list", {"a": 1}):
                muted_path.write_text(
                    json.dumps({"seed_card_ids": bad_val, "auto_muted_card_ids": bad_val}),
                    encoding="utf-8",
                )
                with self.subTest(bad_val=bad_val):
                    self.assertEqual(load_mute_state(muted_path), (set(), set()))

            for bad_raw in ("not-a-list", {"a": 1}, b"bytes", bytearray(b"buf")):
                save_mute_state(muted_path, bad_raw, bad_raw)  # type: ignore[arg-type]
                with self.subTest(bad_raw=bad_raw):
                    self.assertEqual(load_mute_state(muted_path), (set(), set()))

        next_auto, _ = propagate_hysteresis_mutes(
            {"s1": 1, "s2": 1, "s3": 1}.keys(),
            {"a1": 1}.keys(),
            {"cl": ["s1", "s2", "s3", "new1"]},
        )
        self.assertEqual(next_auto, {"new1"})

    def test_ledger_transitions_copy_all_mutable_fields(self) -> None:
        orig = ConversationLedger(
            turn=3,
            last_step_count=10,
            context_anchor_step=2,
            last_top_ids=["c1"],
            last_top_clusters=["cl1"],
            recent_context_snapshot="snap",
            cooldown={"s1": 2},
            rejected_cooldown={"r1": 1},
            pruned_momentum=["p1"],
        )
        cases = [
            prune_momentum_seeds(orig, {"s1": {"n1"}}, set()),
            record_injected(orig, ["c2"]),
            record_rejected(orig, ["r2"]),
        ]
        for updated in cases:
            self.assertIsNot(updated, orig)
            updated.last_top_ids.append("mut")
            updated.last_top_clusters.append("mut")
            updated.cooldown["mut"] = 99
            updated.rejected_cooldown["mut"] = 99
            updated.pruned_momentum.append("mut")
            self.assertEqual(orig.last_top_ids, ["c1"])
            self.assertEqual(orig.last_top_clusters, ["cl1"])
            self.assertEqual(orig.cooldown, {"s1": 2})
            self.assertEqual(orig.rejected_cooldown, {"r1": 1})
            self.assertEqual(orig.pruned_momentum, ["p1"])


class TestRuntimeInjectOcr(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db_path = self.tmp / "memory.db"
        self.state_file = self.tmp / "state.json"
        _make_temp_db(self.db_path)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _make_fake_ocr_script(self, body: str) -> Path:
        script = self.tmp / "fake_ocr.py"
        script.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
        return script

    def _make_cfg(self, *, ocr_binary: Path | None = None, ocr_enabled: bool = True) -> config.Config:
        settings: dict[str, object] = {
            "runtime_inject": {
                "enabled": True,
                "ocr_enabled": ocr_enabled,
                "ocr_binary": str(ocr_binary) if ocr_binary is not None else "",
                "ocr_timeout_seconds": 2.0,
                "ocr_max_images": 5,
                "ocr_max_chars_per_image": 240,
                "ocr_max_chars": 600,
                "exclude_recent_hours": 24,
                "min_query_chars": 4,
            }
        }
        return config.Config(
            rooms=(config.RoomConfig(name="room-a", outputs=("runtime_inject",)),),
            settings=settings,
        )

    def test_extract_transcript_image_paths_filters_and_dedups(self) -> None:
        entry = {
            "type": "USER_INPUT",
            "media": [
                {"mime_type": "image/png", "uri": "file:///tmp/a.png"},
                {"mime_type": "IMAGE/JPEG", "uri": "/tmp/b.jpg"},
                {"mime_type": "image/png", "uri": "/tmp/a.png"},
                {"mime_type": "application/pdf", "uri": "/tmp/doc.pdf"},
                {"mime_type": "image/webp", "uri": "   "},
                "not-a-dict",
            ],
        }
        self.assertEqual(extract_transcript_image_paths(entry), ("/tmp/a.png", "/tmp/b.jpg"))
        self.assertEqual(extract_transcript_image_paths({}), ())

    def test_normalize_and_format_message_with_ocr(self) -> None:
        self.assertEqual(normalize_ocr_text("  hello\n\t  world  ", max_chars=20), "hello world")
        self.assertEqual(normalize_ocr_text("abcdef", max_chars=4), "abcd")

        msg_single = ContextMessage(role="user", text="看这张", step_index=1, media_paths=("/a.png",))
        out_single = format_message_with_ocr(msg_single, {"/a.png": "炖肉\n钝刀"})
        self.assertEqual(out_single.text, "看这张\n[Image OCR] 炖肉 钝刀")
        self.assertEqual(out_single.media_paths, ("/a.png",))

        # Multi-image fair budget split.
        msg_multi = ContextMessage(
            role="user",
            text="",
            step_index=2,
            media_paths=("/1.png", "/2.png"),
        )
        out_multi = format_message_with_ocr(
            msg_multi,
            {"/1.png": "A" * 200, "/2.png": "B" * 200},
            max_chars_per_image=200,
            max_total_chars=140,
        )
        self.assertTrue(out_multi.text.startswith("[Image OCR] "))
        ocr_body = out_multi.text[len("[Image OCR] ") :]
        self.assertLessEqual(len(ocr_body), 140)
        parts = ocr_body.split(" | ")
        self.assertEqual(len(parts), 2)
        self.assertEqual(len(parts[0]), 70)
        self.assertEqual(len(parts[1]), 67)

        # Empty OCR passthrough returns original message unchanged.
        self.assertIs(format_message_with_ocr(msg_single, {"/a.png": "   "}), msg_single)

    def test_merge_current_user_message_preserves_media_and_image_only_turn(self) -> None:
        img_only = ContextMessage(role="user", text="", step_index=0, media_paths=("/x.png",))
        merged_empty = merge_current_user_message([img_only], "")
        self.assertEqual(merged_empty, [img_only])

        tail_with_media = ContextMessage(
            role="user",
            text="看图",
            step_index=2,
            media_paths=("/y.png",),
        )
        deduped = merge_current_user_message([tail_with_media], "看图")
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].media_paths, ("/y.png",))

    def test_ocr_cache_hit_mtime_invalidation_and_lru_eviction(self) -> None:
        cache = OcrCache(max_entries=2)
        cache.put(("a", 1, 10), "text-a")
        cache.put(("b", 1, 10), "text-b")
        # Touch 'a' so 'b' becomes LRU.
        self.assertEqual(cache.get(("a", 1, 10)), "text-a")
        cache.put(("c", 1, 10), "text-c")
        self.assertIsNone(cache.get(("b", 1, 10)))
        self.assertEqual(cache.get(("a", 1, 10)), "text-a")
        self.assertEqual(cache.get(("c", 1, 10)), "text-c")
        self.assertEqual(len(cache), 2)

        # Real file mtime change invalidates cache entry.
        img = self.tmp / "sample.png"
        img.write_bytes(b"v1")
        calls_file = self.tmp / "calls.txt"
        script = self._make_fake_ocr_script(
            f"import json, pathlib, sys\n"
            f"cf = pathlib.Path({str(calls_file)!r})\n"
            f"n = int(cf.read_text()) if cf.exists() else 0\n"
            f"cf.write_text(str(n + 1))\n"
            f"print(json.dumps([{{'path': p, 'text': f'run-{{n + 1}}'}} for p in sys.argv[1:]]))\n"
        )
        real_cache = OcrCache(max_entries=8)
        r1 = ocr_images([str(img)], binary=script, cache=real_cache)
        r2 = ocr_images([str(img)], binary=script, cache=real_cache)
        self.assertEqual(r1[str(img)], "run-1")
        self.assertEqual(r2[str(img)], "run-1")
        self.assertEqual(calls_file.read_text(), "1")

        img.write_bytes(b"v2-longer")
        r3 = ocr_images([str(img)], binary=script, cache=real_cache)
        self.assertEqual(r3[str(img)], "run-2")
        self.assertEqual(calls_file.read_text(), "2")

    def test_ocr_images_fail_open_on_missing_timeout_and_bad_json(self) -> None:
        img = self.tmp / "img.png"
        img.write_bytes(b"fake")

        self.assertEqual(ocr_images([str(img)], binary=None), {})
        self.assertIsNone(resolve_ocr_binary(str(self.tmp / "does-not-exist")))

        bad_json = self._make_fake_ocr_script("print('not-json')")
        self.assertEqual(ocr_images([str(img)], binary=bad_json), {})

        slow = self._make_fake_ocr_script("import time; time.sleep(2.0)")
        self.assertEqual(ocr_images([str(img)], binary=slow, timeout_seconds=0.1), {})

    def test_transcript_reading_populates_media_paths(self) -> None:
        tr = self.tmp / "transcript.jsonl"
        rows = [
            {
                "type": "USER_INPUT",
                "step_index": 0,
                "content": "<USER_REQUEST>\n看图\n</USER_REQUEST>",
                "media": [{"mime_type": "image/png", "uri": "file:///tmp/pic1.png"}],
            },
            {
                "type": "USER_INPUT",
                "step_index": 1,
                "content": "<USER_REQUEST>\n\n</USER_REQUEST>",
                "media": [{"mime_type": "image/jpeg", "uri": "/tmp/pic2.jpg"}],
            },
        ]
        tr.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        msgs = read_recent_transcript_messages(tr, max_turns=4)
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0].media_paths, ("/tmp/pic1.png",))
        self.assertEqual(msgs[1].text, "")
        self.assertEqual(msgs[1].media_paths, ("/tmp/pic2.jpg",))

    def test_run_runtime_inject_uses_ocr_and_reuses_cache(self) -> None:
        img = self.tmp / "shot.png"
        img.write_bytes(b"png-bytes")
        calls_file = self.tmp / "ocr_calls.txt"
        fake_ocr = self._make_fake_ocr_script(
            f"import json, pathlib, sys\n"
            f"cf = pathlib.Path({str(calls_file)!r})\n"
            f"n = int(cf.read_text()) if cf.exists() else 0\n"
            f"cf.write_text(str(n + 1))\n"
            f"print(json.dumps([{{'path': p, 'text': '上次炖肉那把钝刀'}} for p in sys.argv[1:]]))\n"
        )
        tr = self.tmp / "transcript.jsonl"
        tr.write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "content": "<USER_REQUEST>\n看图\n</USER_REQUEST>",
                    "media": [{"mime_type": "image/png", "uri": str(img)}],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        cfg = self._make_cfg(ocr_binary=fake_ocr)
        cache = OcrCache()

        res1 = run_runtime_inject(
            "看图",
            "room-a",
            db_path=self.db_path,
            state_file=self.state_file,
            conversation_id="conv-ocr-1",
            transcript_path=tr,
            cfg_override=cfg,
            ocr_cache=cache,
            no_llm=True,
        )
        self.assertEqual(res1.reason, "trigger")
        self.assertIn("c_old_a", res1.selected_ids)
        self.assertEqual(calls_file.read_text(), "1")

        # Second pass with the same transcript/image should hit OcrCache.
        res2 = run_runtime_inject(
            "看图",
            "room-a",
            db_path=self.db_path,
            state_file=self.tmp / "state2.json",
            conversation_id="conv-ocr-2",
            transcript_path=tr,
            cfg_override=cfg,
            ocr_cache=cache,
            no_llm=True,
        )
        self.assertEqual(res2.reason, "trigger")
        self.assertIn("c_old_a", res2.selected_ids)
        self.assertEqual(calls_file.read_text(), "1")

    def test_image_only_turn_with_empty_ocr_returns_skipped_noise(self) -> None:
        img = self.tmp / "blank.png"
        img.write_bytes(b"blank")
        empty_ocr = self._make_fake_ocr_script(
            "import json, sys; print(json.dumps([{'path': p, 'text': ''} for p in sys.argv[1:]]))"
        )
        tr = self.tmp / "transcript_blank.jsonl"
        tr.write_text(
            json.dumps(
                {
                    "type": "USER_INPUT",
                    "step_index": 0,
                    "content": "<USER_REQUEST>\n</USER_REQUEST>",
                    "media": [{"mime_type": "image/png", "uri": str(img)}],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        res = run_runtime_inject(
            "",
            "room-a",
            db_path=self.db_path,
            state_file=self.state_file,
            conversation_id="conv-ocr-empty",
            transcript_path=tr,
            cfg_override=self._make_cfg(ocr_binary=empty_ocr),
            no_llm=True,
        )
        self.assertEqual(res.reason, "skipped_noise")
        self.assertEqual(res.selected_ids, [])


if __name__ == "__main__":
    unittest.main()
