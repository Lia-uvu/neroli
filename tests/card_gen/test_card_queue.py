"""Tests for asynchronous provider='queue' card generation export/import."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import card_queue  # noqa: E402
import cli  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import gen_cards  # noqa: E402
import tree_cards  # noqa: E402
import tree_topology  # noqa: E402
from loaders import load_conversation_tree  # noqa: E402


class CardQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.den_dir = self.root / "den"
        self.den_dir.mkdir()
        self.queue_dir = self.root / "card-queue"
        personas = self.root / "prompts" / "personas"
        personas.mkdir(parents=True)
        self.persona_path = personas / "den.md"
        self.persona_path.write_text("den persona for queue test\n", encoding="utf-8")

        self.settings_dict = {
            "timezone": "UTC",
            "user": {"name": "Lia", "aliases": ["lia"]},
            "agent": {"name": "Claude", "aliases": ["claude"]},
            "model_profiles": {
                "gemini-app": {
                    "provider": "queue",
                    "model": "gemini-app",
                    "queue_dir": str(self.queue_dir),
                }
            },
            "card_gen": {
                "min_new_turns": 3,
                "min_interval_minutes": 60,
                "min_first_session_turns": 2,
                "max_sessions_per_trigger": 5,
                "model_profile": "gemini-app",
                "init_rounds": 4,
                "grow_rounds": 4,
                "turn_cap": 1600,
            },
            "index": {
                "enabled": False,
                "rebuild_after_cards": False,
            },
            "last24_summary": {
                "enabled": False,
            },
        }
        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "den",
                        "dir": str(self.den_dir),
                        "persona": str(self.persona_path),
                        "outputs": {"cards_last24": True},
                    }
                ],
                "sources": [
                    {
                        "adapter": "porch",
                        "rooms": ["den"],
                        "cards": True,
                        "card_model": "gemini-app",
                        "min_first_session_turns": 2,
                    }
                ],
            },
            self.settings_dict,
            base_dir=self.root,
        )
        self.db_path = self.root / "fragments.db"
        self.conn = db.connect(self.db_path)
        prompt_patcher = mock.patch.object(
            gen_cards, "PROMPT_FILE", ROOT / "prompts" / "gen-cards-prompt.example.md"
        )
        prompt_patcher.start()
        self.addCleanup(prompt_patcher.stop)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _ingest_rounds(
        self,
        num_rounds: int,
        *,
        prefix: str = "r",
        source: str = "porch",
        room: str = "den",
        cfg: config.Config | None = None,
    ) -> str:
        nodes = []
        parent_id: str | None = None
        now = datetime.now(timezone.utc)
        for rnd in range(1, num_rounds + 1):
            u_id = f"{prefix}-u-{rnd}"
            a_id = f"{prefix}-a-{rnd}"
            ts_u = now.replace(microsecond=0).isoformat()
            ts_a = now.replace(microsecond=0).isoformat()
            nodes.append(
                {
                    "native_node_id": u_id,
                    "native_parent_node_id": parent_id,
                    "occurred_at": ts_u,
                    "kind": "message",
                    "source_type": "message",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": f"user turn {rnd}"}],
                    },
                }
            )
            nodes.append(
                {
                    "native_node_id": a_id,
                    "native_parent_node_id": u_id,
                    "occurred_at": ts_a,
                    "kind": "message",
                    "source_type": "message",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": f"assistant turn {rnd}"}],
                    },
                }
            )
            parent_id = a_id
        batch = load_conversation_tree(
            {
                "format": "neroli-conversation-tree-v1",
                "source": source,
                "room": room,
                "nodes": nodes,
                "observations": [],
            },
            Path(f"{prefix}-tree.json"),
            cfg=cfg or self.cfg,
        )
        db.ingest_conversation_tree(self.conn, batch, project_cards=False)
        root_node_id = batch.nodes[0].node_id
        return tree_cards.branch_id_for_anchor(root_node_id)

    def test_single_window_export_and_pending_dedup(self) -> None:
        session_id = self._ingest_rounds(6)

        exported = card_queue.export_card_jobs(self.conn, cfg=self.cfg)
        self.assertEqual(len(exported), 1)
        job = exported[0]
        self.assertEqual(job["session_id"], session_id)
        self.assertEqual(job["room"], "den")
        self.assertEqual(job["model"], "gemini-app")
        self.assertEqual(job["context_start_round"], 1)
        self.assertEqual(job["window_end_round"], 4)
        self.assertIsNone(job["expected_tail_card_id"])

        meta_path = Path(job["meta_path"])
        prompt_path = Path(job["prompt_path"])
        self.assertTrue(meta_path.is_file())
        self.assertTrue(prompt_path.is_file())
        prompt_text = prompt_path.read_text(encoding="utf-8")
        self.assertIn("den persona for queue test", prompt_text)
        self.assertIn("R4", prompt_text)
        self.assertNotIn("R5", prompt_text)

        # Exporting again while the job is still pending must skip the same session.
        again = card_queue.export_card_jobs(self.conn, cfg=self.cfg)
        self.assertEqual(again, [])

    def test_valid_json_import_commits_cards_nodes_audit_and_last24(self) -> None:
        session_id = self._ingest_rounds(4)
        exported = card_queue.export_card_jobs(self.conn, cfg=self.cfg)
        self.assertEqual(len(exported), 1)
        job_id = exported[0]["job_id"]

        result_path = self.queue_dir / f"{job_id}.json"
        result_path.write_text(
            json.dumps(
                [
                    {
                        "turns": "1-2",
                        "headline": "Opening chat",
                        "share": "Shared opening note",
                        "private": "",
                        "tags": ["opening"],
                    },
                    {
                        "turns": "2-4",
                        "headline": "Follow-up discussion",
                        "share": "Shared follow-up note",
                        "private": "Private reflection",
                        "tags": ["followup", "queue"],
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        res = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)
        self.assertEqual(len(res["imported"]), 1)
        self.assertEqual(res["stale"], [])
        self.assertEqual(res["failed"], [])

        # Queue files cleaned up.
        self.assertFalse((self.queue_dir / f"{job_id}.meta.json").exists())
        self.assertFalse((self.queue_dir / f"{job_id}.prompt.md").exists())
        self.assertFalse(result_path.exists())

        # Cards + card_nodes + model_calls verified.
        cards = self.conn.execute(
            "SELECT card_id, turn_start, turn_end, headline, model, source "
            "FROM cards WHERE session_id = ? ORDER BY turn_start",
            (session_id,),
        ).fetchall()
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["model"], "gemini-app")
        self.assertEqual(cards[0]["source"], "porch")
        self.assertEqual((cards[1]["turn_start"], cards[1]["turn_end"]), (2, 4))

        for c in cards:
            node_count = self.conn.execute(
                "SELECT COUNT(*) FROM card_nodes WHERE card_id = ?", (c["card_id"],)
            ).fetchone()[0]
            self.assertGreater(node_count, 0)

        audit_steps = [
            r["step"]
            for r in self.conn.execute("SELECT step FROM model_calls ORDER BY id").fetchall()
        ]
        self.assertEqual(audit_steps, ["gen_cards_attempt", "gen_cards"])

        last24_md = self.den_dir / "cards-last-24.md"
        self.assertTrue(last24_md.is_file())
        last24_text = last24_md.read_text(encoding="utf-8")
        self.assertIn("Opening chat", last24_text)
        self.assertIn("Follow-up discussion", last24_text)

    def test_invalid_json_preserves_old_tail_audits_error_and_keeps_job(self) -> None:
        session_id = self._ingest_rounds(3)
        first = card_queue.export_card_jobs(self.conn, cfg=self.cfg)
        job1 = first[0]["job_id"]
        (self.queue_dir / f"{job1}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "1-3",
                        "headline": "Kept tail card",
                        "share": "Kept fact",
                        "private": "",
                        "tags": ["kept"],
                    }
                ]
            ),
            encoding="utf-8",
        )
        card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)

        # Append rounds 4-6; bypass cooldown with ignore_threshold via export_card_jobs(..., respect_threshold=False).
        self._ingest_rounds(6)
        second = card_queue.export_card_jobs(self.conn, cfg=self.cfg, respect_threshold=False)
        self.assertEqual(len(second), 1)
        job2 = second[0]["job_id"]
        self.assertEqual(second[0]["expected_tail_card_id"], f"{session_id[:8]}#1")

        bad_path = self.queue_dir / f"{job2}.json"
        bad_path.write_text("not parseable card output at all", encoding="utf-8")

        res = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)
        self.assertEqual(res["imported"], [])
        self.assertEqual(len(res["failed"]), 1)

        # Old tail card must still exist untouched.
        cards = self.conn.execute(
            "SELECT card_id, headline FROM cards WHERE session_id = ?", (session_id,)
        ).fetchall()
        self.assertEqual([(c["card_id"], c["headline"]) for c in cards], [(f"{session_id[:8]}#1", "Kept tail card")])

        # Error audited in model_calls, and job files preserved for retry.
        err_row = self.conn.execute(
            "SELECT step, raw_output FROM model_calls ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(err_row["step"], "gen_cards_attempt_error")
        self.assertEqual(err_row["raw_output"], "not parseable card output at all")
        self.assertTrue((self.queue_dir / f"{job2}.meta.json").is_file())
        self.assertTrue((self.queue_dir / f"{job2}.prompt.md").is_file())
        self.assertTrue(bad_path.is_file())

    def test_stale_job_when_tail_card_changed_before_import(self) -> None:
        session_id = self._ingest_rounds(4)
        exported = card_queue.export_card_jobs(self.conn, cfg=self.cfg)
        job_id = exported[0]["job_id"]
        (self.queue_dir / f"{job_id}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "1-4",
                        "headline": "Stale candidate",
                        "share": "Should not overwrite",
                        "private": "",
                        "tags": ["stale"],
                    }
                ]
            ),
            encoding="utf-8",
        )

        # Simulate another channel writing a tail card in the meantime.
        db.insert_card(
            self.conn,
            {
                "card_id": f"{session_id[:8]}#1",
                "session_id": session_id,
                "turns": [1, 4],
                "headline": "Concurrent card",
                "share": "Already committed",
                "private": "",
                "tags": ["concurrent"],
                "room": "den",
                "model": "other-model",
                "source": "porch",
                "raw": "concurrent",
            },
            label="test",
        )
        self.conn.commit()

        res = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)
        self.assertEqual(res["imported"], [])
        self.assertEqual(len(res["stale"]), 1)
        self.assertFalse((self.queue_dir / f"{job_id}.meta.json").exists())
        self.assertFalse((self.queue_dir / f"{job_id}.prompt.md").exists())
        self.assertFalse((self.queue_dir / f"{job_id}.json").exists())

        row = self.conn.execute(
            "SELECT headline FROM cards WHERE session_id = ?", (session_id,)
        ).fetchone()
        self.assertEqual(row["headline"], "Concurrent card")

    def test_multi_window_progression_across_export_import_cycles(self) -> None:
        session_id = self._ingest_rounds(7)

        # Window 1: rounds 1..4 (init_rounds=4).
        exp1 = card_queue.export_card_jobs(self.conn, cfg=self.cfg)
        self.assertEqual(len(exp1), 1)
        self.assertEqual(exp1[0]["context_start_round"], 1)
        self.assertEqual(exp1[0]["window_end_round"], 4)
        job1 = exp1[0]["job_id"]
        (self.queue_dir / f"{job1}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "1-2",
                        "headline": "First topic",
                        "share": "Topic one summary",
                        "private": "",
                        "tags": ["t1"],
                    },
                    {
                        "turns": "2-4",
                        "headline": "Second topic draft",
                        "share": "Topic two draft",
                        "private": "",
                        "tags": ["t2"],
                    },
                ]
            ),
            encoding="utf-8",
        )
        res1 = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)
        self.assertEqual(len(res1["imported"]), 1)

        # Window 2: re-feeds from frozen tail boundary round 2..5 (4 rounds from round 2).
        exp2 = card_queue.export_card_jobs(self.conn, cfg=self.cfg, respect_threshold=False)
        self.assertEqual(len(exp2), 1)
        self.assertEqual(exp2[0]["expected_tail_card_id"], f"{session_id[:8]}#2")
        self.assertEqual(exp2[0]["context_start_round"], 2)
        self.assertEqual(exp2[0]["window_end_round"], 5)
        prompt2 = Path(exp2[0]["prompt_path"]).read_text(encoding="utf-8")
        self.assertIn("Topic one summary", prompt2)
        self.assertIn("R2", prompt2)
        self.assertIn("R5", prompt2)

        job2 = exp2[0]["job_id"]
        (self.queue_dir / f"{job2}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "2-5",
                        "headline": "Second topic expanded",
                        "share": "Topic two expanded",
                        "private": "",
                        "tags": ["t2"],
                    }
                ]
            ),
            encoding="utf-8",
        )
        res2 = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)
        self.assertEqual(len(res2["imported"]), 1)

        # Window 3: advances past already-covered R5 to remaining R6..R7 even if Window 2 didn't split.
        exp3 = card_queue.export_card_jobs(self.conn, cfg=self.cfg, respect_threshold=False)
        self.assertEqual(len(exp3), 1)
        self.assertEqual(exp3[0]["context_start_round"], 2)
        self.assertEqual(exp3[0]["window_end_round"], 7)

    def test_auto_cards_with_queue_profile_exports_without_sync_runner(self) -> None:
        session_id = self._ingest_rounds(4)

        buf = io.StringIO()
        with mock.patch("config.load", return_value=self.cfg), \
                mock.patch("cli.build_model_from_profile", side_effect=AssertionError("sync runner called")), \
                redirect_stdout(buf):
            rc = cli.run(["cards", "--db", str(self.db_path), "--auto"])

        self.assertEqual(rc, 0)
        self.assertIn("exported 1 queue jobs", buf.getvalue())
        metas = list(self.queue_dir.glob("*.meta.json"))
        self.assertEqual(len(metas), 1)
        meta = json.loads(metas[0].read_text(encoding="utf-8"))
        self.assertEqual(meta["session_id"], session_id)

    def test_import_card_jobs_surfaces_degraded_index_in_cli(self) -> None:
        session_id = self._ingest_rounds(3)
        exported = card_queue.export_card_jobs(self.conn, cfg=self.cfg, respect_threshold=False)
        self.assertEqual(len(exported), 1)
        job_id = exported[0]["job_id"]
        (self.queue_dir / f"{job_id}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "1-3",
                        "headline": "Queue card",
                        "share": "Shared summary",
                        "private": "",
                        "tags": ["tag-a"],
                    }
                ]
            ),
            encoding="utf-8",
        )
        degraded = {
            "status": "rebuilt",
            "resolve": {
                "status": "resolve_failed",
                "error": "API request failed with HTTP 402: Insufficient Balance",
            },
            "vector_index": {"status": "ok"},
        }
        buf = io.StringIO()
        with mock.patch("config.load", return_value=self.cfg), \
                mock.patch("pipeline.finalize_card_updates", return_value=degraded), \
                redirect_stdout(buf):
            rc = cli.run(["cards", "--db", str(self.db_path), "--import-jobs"])

        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn(f"imported {job_id}", out)
        self.assertIn("rebuilt index:", out)
        self.assertIn("resolve_failed", out)
        self.assertIn("HTTP 402", out)

    def test_import_card_jobs_auto_enqueues_last24_when_cards_last24_changes(self) -> None:
        import last24

        l24_queue_dir = self.root / "last24-queue" / "den"
        workbenches = self.root / "last24-wb"
        settings = dict(self.settings_dict)
        settings["model_profiles"] = {
            **self.settings_dict["model_profiles"],
            "gemini-last24-den": {
                "provider": "queue",
                "model": "gemini-app",
                "queue_dir": str(l24_queue_dir),
            },
        }
        settings["last24_summary"] = {
            "enabled": True,
            "agent_name": "Summarizer",
            "model_profile": "gemini-last24-den",
            "max_chars": 300,
        }
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "den",
                        "dir": str(self.den_dir),
                        "persona": str(self.persona_path),
                        "last24_model": "gemini-last24-den",
                        "outputs": {"cards_last24": True, "last24_summary": True},
                    }
                ],
                "sources": [
                    {
                        "adapter": "porch",
                        "rooms": ["den"],
                        "cards": True,
                        "card_model": "gemini-app",
                        "min_first_session_turns": 2,
                    }
                ],
            },
            settings_data=settings,
            base_dir=self.root,
        )

        self._ingest_rounds(3)
        exported = card_queue.export_card_jobs(self.conn, cfg=cfg, respect_threshold=False)
        self.assertEqual(len(exported), 1)
        job_id = exported[0]["job_id"]
        (self.queue_dir / f"{job_id}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "1-3",
                        "headline": "Fresh card for last24",
                        "share": "Shared summary",
                        "private": "",
                        "tags": ["tag-a"],
                    }
                ]
            ),
            encoding="utf-8",
        )
        with mock.patch.object(last24, "WORKBENCH_DIR", workbenches):
            res = card_queue.import_card_jobs(self.conn, cfg=cfg, no_index=True)

        self.assertEqual(len(res["imported"]), 1)
        self.assertEqual(len(res.get("last24_queued", [])), 1)
        self.assertEqual(res["last24_queued"][0]["job_id"], "last24-den")
        self.assertTrue((l24_queue_dir / "last24-den.meta.json").is_file())
        self.assertTrue((l24_queue_dir / "last24-den.prompt.md").is_file())

    def test_batch_export_session_ids_uncarded_trees_decomposes_once(self) -> None:
        loft_dir = self.root / "loft"
        loft_dir.mkdir()
        loft_persona = self.root / "prompts" / "personas" / "loft.md"
        loft_persona.write_text("loft persona\n", encoding="utf-8")
        cfg = config.from_dicts(
            {
                "rooms": [
                    {
                        "name": "den",
                        "dir": str(self.den_dir),
                        "persona": str(self.persona_path),
                        "outputs": {"cards_last24": True},
                    },
                    {
                        "name": "loft",
                        "dir": str(loft_dir),
                        "persona": str(loft_persona),
                        "outputs": {"cards_last24": False},
                    },
                ],
                "sources": [
                    {
                        "adapter": "claude-ai",
                        "rooms": ["den"],
                        "cards": False,
                        "card_model": "gemini-app",
                    },
                    {
                        "adapter": "porch",
                        "rooms": ["loft"],
                        "cards": True,
                        "card_model": "gemini-app",
                    },
                ],
            },
            self.settings_dict,
            base_dir=self.root,
        )
        sid1 = self._ingest_rounds(3, prefix="cai-1", source="claude-ai", room="den", cfg=cfg)
        sid2 = self._ingest_rounds(3, prefix="cai-2", source="claude-ai", room="den", cfg=cfg)
        sid3 = self._ingest_rounds(3, prefix="cai-3", source="claude-ai", room="den", cfg=cfg)
        self._ingest_rounds(3, prefix="loft-1", source="porch", room="loft", cfg=cfg)

        with mock.patch.object(
            tree_topology, "decompose_forest", wraps=tree_topology.decompose_forest
        ) as spy:
            exported = card_queue.export_card_jobs(
                self.conn,
                cfg=cfg,
                profile_name="gemini-app",
                session_ids=[sid1, sid2, sid3],
                max_jobs=10,
                respect_threshold=False,
            )

        self.assertEqual([j["session_id"] for j in exported], [sid1, sid2, sid3])
        self.assertEqual(spy.call_count, 1)

    def test_import_card_jobs_uncarded_session_uses_scoped_forest_only(self) -> None:
        sid = self._ingest_rounds(3, prefix="imp-1", source="porch", room="den")
        exported = card_queue.export_card_jobs(
            self.conn, cfg=self.cfg, respect_threshold=False
        )
        self.assertEqual(len(exported), 1)
        job_id = exported[0]["job_id"]
        (self.queue_dir / f"{job_id}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "1-3",
                        "headline": "Scoped import",
                        "share": "Shared note",
                        "private": "",
                        "tags": ["scoped"],
                    }
                ]
            ),
            encoding="utf-8",
        )

        with mock.patch.object(
            tree_topology, "decompose_forest", wraps=tree_topology.decompose_forest
        ) as spy:
            res = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)

        self.assertEqual(len(res["imported"]), 1)
        self.assertEqual(res["imported"][0]["session_id"], sid)
        self.assertGreaterEqual(spy.call_count, 1)
        for call in spy.call_args_list:
            self.assertIsNotNone(call.kwargs.get("source_rooms"))

    def test_resolve_tree_branch_with_room_scope_never_scans_full_db(self) -> None:
        self._ingest_rounds(2, prefix="scoped-1", source="porch", room="den")

        with mock.patch.object(
            tree_topology, "decompose_forest", wraps=tree_topology.decompose_forest
        ) as spy:
            branch, _ = tree_cards.resolve_tree_branch(
                self.conn, "nonexistent-session", room="den"
            )
            self.assertIsNone(branch)

            branch2, _ = tree_cards.resolve_tree_branch(
                self.conn, "nonexistent-session", source="porch", room="den"
            )
            self.assertIsNone(branch2)

            branch3, _ = tree_cards.resolve_tree_branch(
                self.conn, "nonexistent-session", room="empty-room"
            )
            self.assertIsNone(branch3)

        for call in spy.call_args_list:
            self.assertIsNotNone(call.kwargs.get("source_rooms"))

    def test_plan_tail_rewrite_skips_frozen_round_when_tail_starts_after_prev_end(self) -> None:
        sid = self._ingest_rounds(6, prefix="plan-gap", source="porch", room="den")
        plan_gap = gen_cards._plan_tail_rewrite(
            sid,
            [
                {"card_id": f"{sid[:8]}#1", "session_id": sid, "turn_start": 1, "turn_end": 4},
                {"card_id": f"{sid[:8]}#2", "session_id": sid, "turn_start": 5, "turn_end": 6},
            ],
            initial_context_round=1,
        )
        self.assertEqual(plan_gap.context_start_round, 5)

        plan_overlap = gen_cards._plan_tail_rewrite(
            sid,
            [
                {"card_id": f"{sid[:8]}#1", "session_id": sid, "turn_start": 1, "turn_end": 2},
                {"card_id": f"{sid[:8]}#2", "session_id": sid, "turn_start": 2, "turn_end": 4},
            ],
            initial_context_round=1,
        )
        self.assertEqual(plan_overlap.context_start_round, 2)

    def test_import_drops_frozen_prefix_duplicate_and_advances_tail_to_window_end(self) -> None:
        sid = self._ingest_rounds(7, prefix="dup-loop", source="porch", room="den")
        exp1 = card_queue.export_card_jobs(self.conn, cfg=self.cfg, respect_threshold=False)
        self.assertEqual(len(exp1), 1)
        (self.queue_dir / f"{exp1[0]['job_id']}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "1-4",
                        "headline": "Opening topic",
                        "share": "Opening",
                        "private": "",
                        "tags": ["open"],
                    },
                    {
                        "turns": "5-6",
                        "headline": "Tail topic",
                        "share": "Tail",
                        "private": "",
                        "tags": ["tail"],
                    },
                ]
            ),
            encoding="utf-8",
        )
        res1 = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)
        self.assertEqual(len(res1["imported"]), 1)

        exp2 = card_queue.export_card_jobs(self.conn, cfg=self.cfg, respect_threshold=False)
        self.assertEqual(len(exp2), 1)
        self.assertEqual(exp2[0]["context_start_round"], 5)
        self.assertEqual(exp2[0]["window_end_round"], 7)

        (self.queue_dir / f"{exp2[0]['job_id']}.json").write_text(
            json.dumps(
                [
                    {
                        "turns": "4-4",
                        "headline": "Duplicate frozen round 4",
                        "share": "Dup",
                        "private": "",
                        "tags": ["dup"],
                    },
                    {
                        "turns": "5-6",
                        "headline": "Tail topic updated",
                        "share": "Tail updated",
                        "private": "",
                        "tags": ["tail"],
                    },
                ]
            ),
            encoding="utf-8",
        )
        res2 = card_queue.import_card_jobs(self.conn, cfg=self.cfg, no_index=True)
        self.assertEqual(len(res2["imported"]), 1)

        cards = self.conn.execute(
            "SELECT card_id, turn_start, turn_end, headline FROM cards WHERE session_id = ? ORDER BY turn_start",
            (sid,),
        ).fetchall()
        self.assertEqual(
            [(c["turn_start"], c["turn_end"], c["headline"]) for c in cards],
            [(1, 4, "Opening topic"), (5, 7, "Tail topic updated")],
        )
        branch, _ = tree_cards.resolve_tree_branch(self.conn, sid, source="porch", room="den")
        self.assertIsNotNone(branch)
        self.assertEqual(tree_cards.branch_uncovered_rounds(self.conn, branch), [])


if __name__ == "__main__":
    unittest.main()
