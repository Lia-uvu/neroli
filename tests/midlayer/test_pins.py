"""Tests for v22 card-only curator pins (`pins.py`), simplified cold-start tree, and submission gating."""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import curator  # noqa: E402
import db  # noqa: E402
import pins  # noqa: E402
import policy  # noqa: E402
import submitcheck  # noqa: E402
import treesnap  # noqa: E402


def _seed_card(
    conn,
    card_id: str,
    *,
    room: str,
    ts: str,
    headline: str,
    share: str = "",
    private: str = "",
    is_key: int | None = 0,
    salience: float | None = 0.0,
) -> None:
    db.insert_card(
        conn,
        {
            "card_id": card_id,
            "session_id": f"sess-{card_id}",
            "turns": [1, 1],
            "headline": headline,
            "share": share,
            "private": private,
            "timestamp": ts,
            "room": room,
            "tags": ["topic"],
        },
    )
    if salience is not None and is_key is not None:
        conn.execute(
            "INSERT OR REPLACE INTO card_salience (card_id, salience, is_key, key_scope) "
            "VALUES (?, ?, ?, 'share')",
            (card_id, salience, is_key),
        )


class CardPinsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "fragments.db"
        self.conn = db.connect(self.db_path)

        personas = self.root / "prompts" / "personas"
        personas.mkdir(parents=True)
        for room in ("greenhouse", "den"):
            (personas / f"{room}.md").write_text(f"{room} persona\n", encoding="utf-8")

        self.gh_dir = self.root / "greenhouse"
        self.den_dir = self.root / "den"
        self.gh_dir.mkdir()
        self.den_dir.mkdir()

        self.cfg = config.from_dicts(
            {
                "rooms": [
                    {"name": "greenhouse", "dir": str(self.gh_dir), "outputs": {"midlayer": True}},
                    {"name": "den", "dir": str(self.den_dir), "outputs": {"midlayer": True}},
                ]
            },
            settings_data={
                "timezone": "Asia/Shanghai",
                "midlayer": {
                    "enabled": True,
                    "digest_max_tokens": 500,
                    "pins_max_cards": 25,
                    "pins_rooms": ["greenhouse"],
                },
            },
            base_dir=self.root,
        )

        _seed_card(
            self.conn, "gh#1", room="greenhouse", ts="2026-11-18T10:00:00+00:00",
            headline="搬进玻璃小温室", share="取名 Fern", private="私密心事", is_key=1, salience=2.5,
        )
        _seed_card(
            self.conn, "gh#2", room="greenhouse", ts="2026-12-16T10:00:00+00:00",
            headline="继续折腾图钉板", share="先在温室试水",
        )
        _seed_card(
            self.conn, "den#1", room="den", ts="2026-12-15T10:00:00+00:00",
            headline="den shared card", share="公开内容", private="den 私密正文",
        )
        _seed_card(
            self.conn, "den#priv", room="den", ts="2026-12-15T11:00:00+00:00",
            headline="den private only", share="", private="仅限 den",
        )
        self.conn.execute("INSERT INTO clusters (cluster_id, summary, level) VALUES ('c1', 'gh', 0)")
        self.conn.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES "
            "('gh#1', 'c1', 'primary'), ('gh#2', 'c1', 'primary')"
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_submitcheck_pin_ops_validation_and_summary(self) -> None:
        self.assertEqual(submitcheck.check({"digest": "短文"}), [])
        self.assertEqual(submitcheck.check({"digest": "短文", "pin_ops": None}), [])
        self.assertEqual(submitcheck.check({"digest": "短文", "pin_ops": {}}), [])
        self.assertEqual(
            submitcheck.check(
                {
                    "digest": "短文",
                    "pin_ops": {"pin": ["gh#1", "den#1"], "unpin": ["gh#2"]},
                }
            ),
            [],
        )
        self.assertIn(
            "图钉操作 +2 / -1",
            submitcheck.summary(
                {"digest": "短文", "pin_ops": {"pin": ["gh#1", "den#1"], "unpin": ["gh#2"]}}
            ),
        )
        self.assertNotIn("图钉操作", submitcheck.summary({"digest": "短文", "pin_ops": {}}))

        bad_cases = [
            {"digest": "短文", "pin_ops": []},
            {"digest": "短文", "pin_ops": "not-a-dict"},
            {"digest": "短文", "pin_ops": {"add": ["gh#1"]}},
            {"digest": "短文", "pin_ops": {"pin": "gh#1"}},
            {"digest": "短文", "pin_ops": {"pin": [""]}},
            {"digest": "短文", "pin_ops": {"unpin": [123]}},
            {"digest": "短文", "pin_ops": {"pin": ["gh#1"], "unpin": [" gh#1 "]}},
        ]
        for case in bad_cases:
            self.assertTrue(submitcheck.check(case), f"expected error for {case}")

    def test_crud_visibility_repin_idempotency_and_rendering(self) -> None:
        gh_view = policy.parse_view("greenhouse")
        # 跨房私有卡不可见
        errs = pins.validate_pin_ops(
            self.conn, "greenhouse", gh_view, {"pin": ["den#priv"]}
        )
        self.assertTrue(errs)
        # 跨房带 share 的卡合法
        self.assertEqual(
            pins.validate_pin_ops(
                self.conn, "greenhouse", gh_view, {"pin": ["gh#1", "den#1"]}
            ),
            [],
        )
        # 未钉选的卡不能 unpin
        self.assertTrue(
            pins.validate_pin_ops(
                self.conn, "greenhouse", gh_view, {"unpin": ["gh#1"]}
            )
        )
        # 空板渲染：常规显示空标签，cold_start 可省略
        self.assertEqual(
            pins.render_pins_xml(self.conn, "greenhouse", gh_view, max_cards=25),
            '<pins count="0" max="25" remaining="25" />',
        )
        self.assertEqual(
            pins.render_pins_xml(
                self.conn, "greenhouse", gh_view, max_cards=25, omit_when_empty=True
            ),
            "",
        )

        # pin 两张卡，按时间正序展开；他房卡 private 被脱敏，本房卡保留 private，无 <new_activity>
        counts = pins.apply_pin_ops(
            self.conn, "greenhouse", "2027-01-02", {"pin": ["den#1", "gh#1", "gh#1"]}
        )
        self.conn.commit()
        self.assertEqual(counts, {"pinned": 2, "unpinned": 0})
        active = pins.list_active_pins(self.conn, "greenhouse")
        self.assertEqual([p["card_id"] for p in active], ["gh#1", "den#1"])
        self.assertEqual(pins.list_active_pins(self.conn, "den"), [])

        # 重复 pin 已活跃卡片应幂等，不改变 pinned_night 或计数
        repeat = pins.apply_pin_ops(
            self.conn, "greenhouse", "2027-01-03", {"pin": ["gh#1"]}
        )
        self.conn.commit()
        self.assertEqual(repeat, {"pinned": 0, "unpinned": 0})
        self.assertEqual(pins.list_active_pins(self.conn, "greenhouse")[0]["pinned_night"], "2027-01-02")

        xml = pins.render_pins_xml(
            self.conn,
            "greenhouse",
            gh_view,
            max_cards=25,
            tz=dt.timezone(dt.timedelta(hours=8)),
        )
        self.assertIn('<pins count="2" max="25" remaining="23">', xml)
        self.assertIn('<card id="gh#1" time="2026-11-18 18:00" room="greenhouse">', xml)
        self.assertIn("headline: 搬进玻璃小温室", xml)
        self.assertIn("share: 取名 Fern", xml)
        self.assertIn("private: 私密心事", xml)
        self.assertIn('<card id="den#1" time="2026-12-15 18:00" room="den">', xml)
        self.assertIn("share: 公开内容", xml)
        self.assertNotIn("den 私密正文", xml)
        self.assertNotIn("<new_activity>", xml)
        self.assertLess(xml.index('id="gh#1"'), xml.index('id="den#1"'))

        # unpin -> archived -> re-pin 应恢复 active 且更新 pinned_night
        counts2 = pins.apply_pin_ops(
            self.conn, "greenhouse", "2027-01-04", {"unpin": ["gh#1"]}
        )
        self.conn.commit()
        self.assertEqual(counts2, {"pinned": 0, "unpinned": 1})
        self.assertEqual([p["card_id"] for p in pins.list_active_pins(self.conn, "greenhouse")], ["den#1"])

        counts3 = pins.apply_pin_ops(
            self.conn, "greenhouse", "2027-01-05", {"pin": ["gh#1"]}
        )
        self.conn.commit()
        self.assertEqual(counts3, {"pinned": 1, "unpinned": 0})
        re_pinned = {p["card_id"]: p for p in pins.list_active_pins(self.conn, "greenhouse")}
        self.assertEqual(re_pinned["gh#1"]["pinned_night"], "2027-01-05")

        # 若已钉选的他房卡后来被撤回 share，可见计数、渲染与上限校验须保持一致（不锁死提交）
        self.conn.execute("UPDATE cards SET share = '' WHERE card_id = 'den#1'")
        self.conn.commit()
        revoked_xml = pins.render_pins_xml(self.conn, "greenhouse", gh_view, max_cards=1)
        self.assertIn('<pins count="1" max="1" remaining="0">', revoked_xml)
        self.assertNotIn('id="den#1"', revoked_xml)
        self.assertEqual([p["card_id"] for p in pins.list_active_pins(self.conn, "greenhouse")], ["gh#1"])
        self.assertEqual(pins.board_usage_after_ops(self.conn, "greenhouse", None), 1)
        self.assertEqual(
            pins.validate_pin_ops(self.conn, "greenhouse", gh_view, None, max_cards=1),
            [],
        )
        self.assertTrue(
            pins.validate_pin_ops(self.conn, "greenhouse", gh_view, {"unpin": ["den#1"]}, max_cards=1)
        )
        for bad_room in ("", " ", "*", "greenhouse,den"):
            with self.assertRaises(ValueError):
                pins.list_active_pins(self.conn, bad_room)

    def test_hard_card_cap_enforced_even_when_pin_ops_omitted(self) -> None:
        gh_view = policy.parse_view("greenhouse")
        pins.apply_pin_ops(
            self.conn, "greenhouse", "2027-01-02", {"pin": ["gh#1", "gh#2"]}
        )
        self.conn.commit()

        # 上限 2 张，无宽限：再加 1 张立即拒绝，超出 1 张
        over_errs = pins.validate_pin_ops(
            self.conn, "greenhouse", gh_view, {"pin": ["den#1"]}, max_cards=2
        )
        self.assertTrue(over_errs)
        self.assertIn("超出 1 张", over_errs[0])

        # 同批 unpin 1 张再 pin 1 张合法
        self.assertEqual(
            pins.validate_pin_ops(
                self.conn,
                "greenhouse",
                gh_view,
                {"unpin": ["gh#2"], "pin": ["den#1"]},
                max_cards=2,
            ),
            [],
        )

        # 动态调低上限到 1 后，即使省略 pin_ops 也要拒绝（现有 2 > 1）
        lowered_errs = pins.validate_pin_ops(
            self.conn, "greenhouse", gh_view, None, max_cards=1
        )
        self.assertTrue(lowered_errs)
        self.assertIn("超出 1 张", lowered_errs[0])

        tight_cfg = config.from_dicts(
            {"rooms": [{"name": "greenhouse", "dir": str(self.gh_dir), "outputs": {"midlayer": True}}]},
            settings_data={
                "timezone": "Asia/Shanghai",
                "midlayer": {
                    "enabled": True,
                    "digest_max_tokens": 500,
                    "pins_max_cards": 1,
                    "pins_rooms": ["greenhouse"],
                },
            },
            base_dir=self.root,
        )
        wb_dir = self.root / "wb_tight"
        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            dest = curator.export_workbench(
                self.conn, "greenhouse", "2027-01-02", self.db_path, cfg=tight_cfg
            )
        rejected = subprocess.run(
            [str(dest / "submit"), "-"],
            input=json.dumps({"digest": "今晚先记到这里。"}, ensure_ascii=False),
            capture_output=True,
            text=True,
        )
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("REJECTED", rejected.stdout)
        self.assertIn("超出 1 张", rejected.stdout)

        accepted = subprocess.run(
            [str(dest / "submit"), "-"],
            input=json.dumps(
                {"digest": "今晚先记到这里。", "pin_ops": {"unpin": ["gh#2"]}},
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(accepted.returncode, 0, accepted.stdout + accepted.stderr)
        self.assertIn("图钉 1/1 张", accepted.stdout)

    def test_workbench_submit_rejects_bad_card_and_disabled_room_pin_ops(self) -> None:
        wb_dir = self.root / "wb"
        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            dest = curator.export_workbench(
                self.conn, "greenhouse", "2027-01-02", self.db_path, cfg=self.cfg
            )
            den_dest = curator.export_workbench(
                self.conn, "den", "2027-01-02", self.db_path, cfg=self.cfg
            )
        self.assertTrue((dest / "pins-view.md").exists())
        self.assertFalse((den_dest / "pins-view.md").exists())

        bad = subprocess.run(
            [str(dest / "submit"), "-"],
            input=json.dumps(
                {"digest": "今晚先记到这里。", "pin_ops": {"pin": ["den#priv"]}},
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertIn("REJECTED", bad.stdout)

        den_bad = subprocess.run(
            [str(den_dest / "submit"), "-"],
            input=json.dumps(
                {"digest": "den 不能交图钉。", "pin_ops": {"pin": ["den#1"]}},
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(den_bad.returncode, 1)
        self.assertIn("未启用图钉板", den_bad.stdout)

        good = subprocess.run(
            [str(dest / "submit"), "-"],
            input=json.dumps(
                {"digest": "今晚先记到这里。", "pin_ops": {"pin": ["gh#1"]}},
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertIn("图钉操作 +1 / -0", good.stdout)
        self.assertIn("图钉 1/25 张", good.stdout)

    def test_run_curation_and_queue_commit_pins_atomically(self) -> None:
        wb_dir = self.root / "wb2"

        class FakeModel:
            name = "fake-neon"

            def __init__(self, cwd: str, room: str) -> None:
                self.cwd = Path(cwd)
                self.room = room

            def run(self, prompt: str) -> str:
                if self.room == "greenhouse":
                    assert "<pins_guide>" in prompt
                    assert "第一次为首页挑图钉卡片" in prompt
                    assert "<pins " not in prompt
                    payload = {
                        "digest": "温室里钉下了第一张卡片。",
                        "pin_ops": {"pin": ["gh#1"]},
                    }
                else:
                    assert "<pins_guide>" not in prompt
                    assert "<pins " not in prompt
                    payload = {"digest": "den 保持原样无图钉。"}
                (self.cwd / "submission.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
                return "ok"

        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            res = curator.run_curation(
                self.conn,
                lambda cwd, room=None: FakeModel(cwd, room or ""),
                night="2027-01-02",
                db_path=self.db_path,
                cfg=self.cfg,
                cold_start=True,
            )
        by_room = {r["room"]: r for r in res}
        self.assertEqual(by_room["greenhouse"]["pin_ops"], {"pinned": 1, "unpinned": 0})
        self.assertNotIn("pin_ops", by_room["den"])
        self.assertEqual([p["card_id"] for p in pins.list_active_pins(self.conn, "greenhouse")], ["gh#1"])
        self.assertEqual(pins.list_active_pins(self.conn, "den"), [])

        # Queue export/import path uses pins_max_cards and enforces the new protocol
        qdir = self.root / "queue"
        prof = config.ModelProfile(
            name="q", provider="queue", model="q-model", queue_dir=qdir
        )
        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            job = curator.export_curate_job(
                self.conn,
                "greenhouse",
                "2027-01-03",
                prof,
                db_path=self.db_path,
                queue_dir=qdir,
                cfg=self.cfg,
                cold_start=True,
            )
        meta = json.loads(Path(job["meta_path"]).read_text(encoding="utf-8"))
        self.assertEqual(meta["pins_max_cards"], 25)
        result_path = qdir / f"{job['job_id']}.json"
        result_path.write_text(
            json.dumps(
                {"digest": "队列回填", "pin_ops": {"pin": ["den#1"], "unpin": ["gh#1"]}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        imported = curator.import_curate_jobs(
            self.conn, cfg=self.cfg, queue_dir=qdir
        )
        self.assertEqual(imported["failed"], [])
        self.assertEqual(imported["imported"][0]["pin_ops"], {"pinned": 1, "unpinned": 1})
        self.assertEqual([p["card_id"] for p in pins.list_active_pins(self.conn, "greenhouse")], ["den#1"])

    def test_treesnap_cold_start_shows_all_key_and_unscored_cards_and_folds_zero_key_leaves(self) -> None:
        # 造一个跨年的树：包含 60 个含 key 的老叶子、1 个含未打分卡的叶子、1 个全 is_key=0 叶子
        self.conn.execute("DELETE FROM cluster_members")
        self.conn.execute("DELETE FROM clusters")
        self.conn.execute("DELETE FROM card_salience")
        self.conn.execute("DELETE FROM cards")
        self.conn.execute("INSERT INTO clusters (cluster_id, summary, level) VALUES ('root', 'all', 1)")

        for i in range(60):
            cid = f"k_{i:02d}"
            self.conn.execute(
                "INSERT INTO clusters (cluster_id, parent_cluster_id, summary, level) VALUES (?, 'root', ?, 2)",
                (cid, f"topic{i}"),
            )
            ts = "2025-03-01T10:00:00+00:00" if i == 0 else "2026-12-15T10:00:00+00:00"
            for j in range(3):
                card_id = f"k{i:02d}#{j}"
                _seed_card(
                    self.conn,
                    card_id,
                    room="greenhouse",
                    ts=ts,
                    headline=f"key {i}-{j}",
                    is_key=1,
                    salience=2.0 + j * 0.1,
                )
                self.conn.execute(
                    "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
                    (card_id, cid),
                )
            # 非关键卡不应出现在冷启动叶内
            non_key_id = f"k{i:02d}#bg"
            _seed_card(
                self.conn,
                non_key_id,
                room="greenhouse",
                ts=ts,
                headline=f"bg {i}",
                is_key=0,
                salience=-0.5,
            )
            self.conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
                (non_key_id, cid),
            )

        # 未打分卡叶子
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, parent_cluster_id, summary, level) VALUES ('unsc', 'root', 'unscored', 2)"
        )
        _seed_card(
            self.conn,
            "u#0",
            room="greenhouse",
            ts="2026-12-16T08:00:00+00:00",
            headline="fresh unscored",
            is_key=None,
            salience=None,
        )
        self.conn.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('u#0', 'unsc', 'primary')"
        )

        # 全员 is_key=0 叶子应压进 <cold>
        self.conn.execute(
            "INSERT INTO clusters (cluster_id, parent_cluster_id, summary, level) VALUES ('bg_only', 'root', 'quiet', 2)"
        )
        _seed_card(
            self.conn,
            "q#0",
            room="greenhouse",
            ts="2026-12-16T09:00:00+00:00",
            headline="quiet bg",
            is_key=0,
            salience=-1.0,
        )
        self.conn.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES ('q#0', 'bg_only', 'primary')"
        )
        self.conn.commit()

        now = dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.UTC)
        normal = treesnap.render_report(
            self.conn, night="2026-12-16", viewer=policy.parse_view("greenhouse"), now=now
        )
        cold = treesnap.render_report(
            self.conn,
            night="2026-12-16",
            viewer=policy.parse_view("greenhouse"),
            cold_start=True,
            now=now,
        )
        self.assertNotIn('mode="cold-start"', normal)
        self.assertIn('mode="cold-start"', cold)
        # 所有 60 个含 key 叶子的全部 3 张 ★ 卡 + 1 张未打分 · 卡都在冷启动树里
        self.assertEqual(cold.count("<leaf "), 61)
        for i in range(60):
            for j in range(3):
                self.assertIn(f"(k{i:02d}#{j})", cold)
            self.assertNotIn(f"(k{i:02d}#bg)", cold)
        # 跨年日期格式 YY-MM-DD
        self.assertIn("★ 25-03-01 [greenhouse] key 0-0 (k00#0)", cold)
        self.assertIn("· 26-12-16 [greenhouse] fresh unscored (u#0)", cold)
        # 全员 is_key=0 叶子压进 <cold>
        self.assertNotIn('<leaf id="bg_only"', cold)
        self.assertIn("bg_only(", cold)
        self.assertIn("<cold ", cold)

    def test_split_pin_prompts_and_view_placement(self) -> None:
        wb_dir = self.root / "wb3"
        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            empty_cold_dest = curator.export_workbench(
                self.conn, "greenhouse", "2027-01-02", self.db_path, cfg=self.cfg, cold_start=True
            )
            cold_prompt_empty = curator._fill_prompt(
                "greenhouse", "2027-01-02", empty_cold_dest, cfg=self.cfg, cold_start=True
            )
            self.assertFalse((empty_cold_dest / "pins-view.md").exists())
            self.assertIn("第一次为首页挑图钉卡片", cold_prompt_empty)
            self.assertNotIn("<pins ", cold_prompt_empty)
            self.assertLess(cold_prompt_empty.index("<pins_guide>"), cold_prompt_empty.index("<tree>"))

            pins.apply_pin_ops(self.conn, "greenhouse", "2027-01-02", {"pin": ["gh#1"]})
            self.conn.commit()

            normal_dest = curator.export_workbench(
                self.conn, "greenhouse", "2027-01-02", self.db_path, cfg=self.cfg, cold_start=False
            )
            normal_prompt = curator._fill_prompt(
                "greenhouse", "2027-01-02", normal_dest, cfg=self.cfg, cold_start=False
            )
            den_dest = curator.export_workbench(
                self.conn, "den", "2027-01-02", self.db_path, cfg=self.cfg, cold_start=False
            )
            den_prompt = curator._fill_prompt(
                "den", "2027-01-02", den_dest, cfg=self.cfg, cold_start=False
            )

        self.assertIn("你最多可以同时钉 **25 张**卡片", normal_prompt)
        self.assertNotIn("第一次为首页挑图钉卡片", normal_prompt)
        self.assertIn('<pins count="1" max="25" remaining="24">', normal_prompt)
        self.assertLess(normal_prompt.index("<pins_guide>"), normal_prompt.index("<tree>"))
        self.assertGreater(normal_prompt.index('<pins count="1"'), normal_prompt.index("</tree>"))
        self.assertLess(normal_prompt.index("</pins>"), normal_prompt.index("<tools>"))
        for placeholder in ("{pins-guide}", "{pins-view}", "{pins-max}", "{pins-section}"):
            self.assertNotIn(placeholder, normal_prompt)
            self.assertNotIn(placeholder, cold_prompt_empty)
            self.assertNotIn(placeholder, den_prompt)
        self.assertNotIn("<pins_guide>", den_prompt)
        self.assertNotIn("<pins ", den_prompt)


if __name__ == "__main__":
    unittest.main()
