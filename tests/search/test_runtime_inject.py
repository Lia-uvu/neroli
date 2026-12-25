"""Unit and integration tests for Neroli runtime pointer injection."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import urllib.error

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))

import config  # noqa: E402
import db  # noqa: E402
from retrieval.runtime import (  # noqa: E402
    call_gate_api,
    load_ledger,
    main as runtime_main,
    run_runtime_inject,
    save_ledger,
)
from retrieval.runtime_core import (  # noqa: E402
    ConversationLedger,
    RuntimeCandidate,
    RuntimeConfig,
    evaluate_candidates,
    filter_recent_candidates,
    format_pointer_block,
    parse_gate_response,
    parse_runtime_config,
    record_injected,
    should_skip_prompt,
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
        cfg = RuntimeConfig(debounce_top_k=3, debounce_top_slots=1, cooldown_turns=3, candidate_limit=5)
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
        custom = parse_runtime_config({
            "runtime_inject": {
                "enabled": False,
                "max_inject": 1,
                "timeout_seconds": 1.5,
                "cooldown_turns": 8,
            }
        })
        self.assertFalse(custom.enabled)
        self.assertEqual(custom.max_inject, 1)
        self.assertEqual(custom.timeout_seconds, 1.5)
        self.assertEqual(custom.cooldown_turns, 8)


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
                    "timeout_seconds": 2.0,
                    "max_tokens": 60,
                    "max_inject": 2,
                    "cooldown_turns": 15,
                    "exclude_recent_hours": 24,
                    "min_query_chars": 4,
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
            patch("retrieval.runtime.urllib.request.urlopen", side_effect=fake_urlopen),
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
        with patch("retrieval.runtime.urllib.request.urlopen") as mock_open:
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
                "retrieval.runtime.urllib.request.urlopen",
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
                "retrieval.runtime.urllib.request.urlopen",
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
            patch("retrieval.runtime.run_runtime_inject") as mock_run,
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
            patch("retrieval.runtime.config.load", return_value=self.cfg),
            patch.dict("os.environ", {"TEST_NEROLI_RUNTIME_KEY": "sk-test"}, clear=False),
            patch(
                "retrieval.runtime.urllib.request.urlopen",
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


if __name__ == "__main__":
    unittest.main()
