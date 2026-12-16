"""Tests for v20 per-room curator pin board (`pins.py`), cold-start rendering, and submission gating."""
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
    is_key: int = 0,
    salience: float = 0.0,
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
    conn.execute(
        "INSERT OR REPLACE INTO card_salience (card_id, salience, is_key, key_scope) "
        "VALUES (?, ?, ?, 'share')",
        (card_id, salience, is_key),
    )


class PinBoardTests(unittest.TestCase):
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
                    "pins_max_tokens": 800,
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
            headline="den shared card", share="公开内容",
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

    def test_submitcheck_pin_ops_validation(self) -> None:
        self.assertEqual(submitcheck.check({"digest": "短文", "pin_ops": []}), [])
        self.assertEqual(
            submitcheck.check(
                {
                    "digest": "短文",
                    "pin_ops": [
                        {"op": "add", "note": "记下这个", "cards": ["gh#1"]},
                        {"op": "update", "id": "p1", "add_cards": ["gh#2"]},
                        {"op": "remove", "id": "p2"},
                    ],
                }
            ),
            [],
        )
        bad_cases = [
            {"digest": "短文", "pin_ops": "not-a-list"},
            {"digest": "短文", "pin_ops": [{"op": "add", "note": "", "cards": ["gh#1"]}]},
            {"digest": "短文", "pin_ops": [{"op": "add", "note": "ok", "cards": []}]},
            {"digest": "短文", "pin_ops": [{"op": "update", "id": "p1"}]},
            {"digest": "短文", "pin_ops": [{"op": "remove", "id": ""}]},
            {"digest": "短文", "pin_ops": [{"op": "drop", "id": "p1"}]},
        ]
        for case in bad_cases:
            self.assertTrue(submitcheck.check(case), f"expected error for {case}")

    def test_crud_visibility_and_non_reused_ids(self) -> None:
        gh_view = policy.parse_view("greenhouse")
        # 跨房私有卡不可见
        errs = pins.validate_pin_ops(
            self.conn,
            "greenhouse",
            gh_view,
            [{"op": "add", "note": "偷看", "cards": ["den#priv"]}],
        )
        self.assertTrue(errs)
        # 跨房带 share 的卡合法
        self.assertEqual(
            pins.validate_pin_ops(
                self.conn,
                "greenhouse",
                gh_view,
                [{"op": "add", "note": "主线", "cards": ["gh#1", "den#1"]}],
            ),
            [],
        )
        # 空板时应带上容量水位，且不带旧图钉
        empty_xml = pins.render_pins_xml(
            self.conn, "greenhouse", gh_view, max_tokens=200
        )
        self.assertIn('<pins empty="true" used_tokens="0" max_tokens="200" remaining_tokens="200" />', empty_xml)

        counts = pins.apply_pin_ops(
            self.conn,
            "greenhouse",
            "2026-12-16",
            [{"op": "add", "note": "温室来历", "cards": ["gh#1"]}],
        )
        self.conn.commit()
        self.assertEqual(counts, {"added": 1, "updated": 0, "removed": 0})
        active = pins.list_active_pins(self.conn, "greenhouse")
        self.assertEqual([p["id"] for p in active], ["p1"])
        self.assertEqual(pins.list_active_pins(self.conn, "den"), [])

        # XML 渲染应标出 used/max/remaining，并能扫出同枝 fresh 新卡 gh#2（不计入 note 池）
        xml = pins.render_pins_xml(
            self.conn, "greenhouse", gh_view, fresh_card_ids={"gh#2"}, max_tokens=200
        )
        self.assertIn('<pins count="1" used_tokens="4" max_tokens="200" remaining_tokens="196">', xml)
        self.assertIn('<pin id="p1"', xml)
        self.assertIn("温室来历", xml)
        self.assertIn("<new_activity>✦ 12-16 [greenhouse] 继续折腾图钉板 (gh#2)</new_activity>", xml)

        # 移除 p1 后再新增应顺延到 p2，不复用 p1
        self.assertEqual(
            pins.validate_pin_ops(
                self.conn,
                "greenhouse",
                gh_view,
                [
                    {"op": "remove", "id": "p1"},
                    {"op": "update", "id": "p1", "note": "conflict"},
                ],
            ).__len__(),
            1,
        )
        counts2 = pins.apply_pin_ops(
            self.conn,
            "greenhouse",
            "2026-12-17",
            [
                {"op": "remove", "id": "p1"},
                {"op": "add", "note": "新钉子", "cards": ["gh#2"]},
            ],
        )
        self.conn.commit()
        self.assertEqual(counts2, {"added": 1, "updated": 0, "removed": 1})
        active2 = pins.list_active_pins(self.conn, "greenhouse")
        self.assertEqual([p["id"] for p in active2], ["p2"])

    def test_workbench_submit_rejects_bad_card_and_accepts_good_pin_ops(self) -> None:
        wb_dir = self.root / "wb"
        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            dest = curator.export_workbench(
                self.conn, "greenhouse", "2026-12-16", self.db_path, cfg=self.cfg
            )
            den_dest = curator.export_workbench(
                self.conn, "den", "2026-12-16", self.db_path, cfg=self.cfg
            )
        self.assertTrue((dest / "pins-view.md").exists())
        self.assertFalse((den_dest / "pins-view.md").exists())

        bad = subprocess.run(
            [str(dest / "submit"), "-"],
            input=json.dumps(
                {
                    "digest": "今晚先记到这里。",
                    "pin_ops": [{"op": "add", "note": "x", "cards": ["den#priv"]}],
                },
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad.returncode, 1)
        self.assertIn("REJECTED", bad.stdout)

        good = subprocess.run(
            [str(dest / "submit"), "-"],
            input=json.dumps(
                {
                    "digest": "今晚先记到这里。",
                    "pin_ops": [{"op": "add", "note": "温室原点", "cards": ["gh#1"]}],
                },
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertIn("含 1 条 pin_ops", good.stdout)
        self.assertIn("图钉板 1 枚约 4/800 token", good.stdout)

    def test_pin_pool_budget_and_dynamic_condense_or_remove(self) -> None:
        gh_view = policy.parse_view("greenhouse")
        pins.apply_pin_ops(
            self.conn,
            "greenhouse",
            "2026-12-16",
            [
                {"op": "add", "note": "旧" * 60, "cards": ["gh#1"]},
                {"op": "add", "note": "老" * 40, "cards": ["gh#2"]},
            ],
        )
        self.conn.commit()

        # max_tokens=100 -> 宽限上限 120；当前 100，再加 30 超出 10
        over_errs = pins.validate_pin_ops(
            self.conn,
            "greenhouse",
            gh_view,
            [{"op": "add", "note": "新" * 30, "cards": ["gh#1"]}],
            max_tokens=100,
        )
        self.assertTrue(over_errs)
        self.assertIn("超出 10", over_errs[0])

        # 同批次里把 p1 浓缩并拔掉 p2，就能腾出空间再加新钉
        self.assertEqual(
            pins.validate_pin_ops(
                self.conn,
                "greenhouse",
                gh_view,
                [
                    {"op": "update", "id": "p1", "note": "合" * 50},
                    {"op": "remove", "id": "p2"},
                    {"op": "add", "note": "新" * 50, "cards": ["gh#2"]},
                ],
                max_tokens=100,
            ),
            [],
        )

        # ./submit 包装脚本也应执行 pins_max_tokens 硬门禁
        tight_cfg = config.from_dicts(
            {"rooms": [{"name": "greenhouse", "dir": str(self.gh_dir), "outputs": {"midlayer": True}}]},
            settings_data={
                "timezone": "Asia/Shanghai",
                "midlayer": {
                    "enabled": True,
                    "digest_max_tokens": 500,
                    "pins_max_tokens": 100,
                    "pins_rooms": ["greenhouse"],
                },
            },
            base_dir=self.root,
        )
        wb_dir = self.root / "wb_tight"
        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            dest = curator.export_workbench(
                self.conn, "greenhouse", "2026-12-16", self.db_path, cfg=tight_cfg
            )
        rejected = subprocess.run(
            [str(dest / "submit"), "-"],
            input=json.dumps(
                {
                    "digest": "今晚先记到这里。",
                    "pin_ops": [{"op": "add", "note": "新" * 30, "cards": ["gh#1"]}],
                },
                ensure_ascii=False,
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("REJECTED", rejected.stdout)
        self.assertIn("超出 10", rejected.stdout)

    def test_run_curation_commits_pins_atomically_and_isolates_den(self) -> None:
        wb_dir = self.root / "wb2"

        class FakeModel:
            name = "fake-neon"

            def __init__(self, cwd: str, room: str) -> None:
                self.cwd = Path(cwd)
                self.room = room

            def run(self, prompt: str) -> str:
                if self.room == "greenhouse":
                    self.assert_prompt_has_pins = "<pin_board>" in prompt
                    payload = {
                        "digest": "温室里记下了第一颗图钉。",
                        "pin_ops": [{"op": "add", "note": "温室来历", "cards": ["gh#1"]}],
                    }
                else:
                    assert "<pin_board>" not in prompt
                    payload = {"digest": "den 保持原样无图钉。"}
                (self.cwd / "submission.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
                return "ok"

        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            res = curator.run_curation(
                self.conn,
                lambda cwd, room=None: FakeModel(cwd, room or ""),
                night="2026-12-16",
                db_path=self.db_path,
                cfg=self.cfg,
                cold_start=True,
            )
        by_room = {r["room"]: r for r in res}
        self.assertEqual(by_room["greenhouse"]["pin_ops"], {"added": 1, "updated": 0, "removed": 0})
        self.assertNotIn("pin_ops", by_room["den"])
        self.assertEqual(len(pins.list_active_pins(self.conn, "greenhouse")), 1)
        self.assertEqual(pins.list_active_pins(self.conn, "den"), [])

    def test_treesnap_cold_start_expands_more_branches(self) -> None:
        # 造 50 个叶子簇，老簇放高 salience，检验 cold_start 展开名额放宽且老簇不因衰减被压扁
        for i in range(50):
            cid = f"c_extra_{i:02d}"
            card_id = f"x#{i:02d}"
            is_old_important = i == 0
            ts = "2026-04-01T10:00:00+00:00" if is_old_important else "2026-12-15T10:00:00+00:00"
            _seed_card(
                self.conn,
                card_id,
                room="greenhouse",
                ts=ts,
                headline=f"event {i}",
                is_key=1 if is_old_important else 0,
                salience=3.0 if is_old_important else 0.2,
            )
            self.conn.execute(
                "INSERT INTO clusters (cluster_id, summary, level) VALUES (?, ?, 0)",
                (cid, f"tag{i}"),
            )
            self.conn.execute(
                "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
                (card_id, cid),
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
        self.assertGreater(cold.count("<leaf "), normal.count("<leaf "))
        self.assertIn("x#00", cold)

    def test_pin_board_prompt_loads_external_markdown_and_cold_start_note(self) -> None:
        wb_dir = self.root / "wb3"
        with mock.patch.object(curator, "CURATOR_DIR", wb_dir):
            dest = curator.export_workbench(
                self.conn, "greenhouse", "2026-12-16", self.db_path, cfg=self.cfg
            )
            normal_prompt = curator._fill_prompt(
                "greenhouse", "2026-12-16", dest, cfg=self.cfg, cold_start=False
            )
            cold_prompt = curator._fill_prompt(
                "greenhouse", "2026-12-16", dest, cfg=self.cfg, cold_start=True
            )

        for prompt in (normal_prompt, cold_prompt):
            self.assertIn("剪贴板", prompt)
            self.assertIn("800 token 的总容量池", prompt)
            self.assertIn("used_tokens=", prompt)
            self.assertIn("remaining_tokens=", prompt)
            self.assertIn("可能会串台或不够准确", prompt)
            self.assertIn('"pin_ops": [', prompt)
            self.assertIn("</pin_board>", prompt)
            self.assertNotIn("{pins-view}", prompt)
            self.assertNotIn("{pins-max}", prompt)
            self.assertNotIn("{cold-start-note}", prompt)

        self.assertNotIn("第一次摆出这块空板子", normal_prompt)
        self.assertIn("第一次摆出这块空板子", cold_prompt)


if __name__ == "__main__":
    unittest.main()
