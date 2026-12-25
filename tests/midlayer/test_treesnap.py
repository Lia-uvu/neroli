"""中期层 treesnap 的正确性回归。

守四件事：
  1. diff 的叶子层身份匹配能把 new / continued / merged / split 四类事件各自分对。
  2. snapshot 把当前 clusters/cluster_members 原样拷成一夜，并按 keep_nights 清过期夜。
  3. policy.where 可见性矩阵与 SQL 过滤保持一致。
  4. 多尺度海马体全景树渲染：同期共爆中层节点合并、本房亲历 vs 他房共享加权、
     card_access 取用回暖、远近景深虚化、新卡保底进中印记，以及跨房私密 tag 绝不泄露。

临时库、绝不碰 data/fragments.db。
"""
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402
import policy  # noqa: E402
import treesnap  # noqa: E402
from policy import Field, View, parse_view  # noqa: E402


def _tmp_conn():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    return db.connect(Path(tmp.name)), Path(tmp.name)


def _put_snapshot(conn, night: str, leaves: dict[str, list[str]]):
    """把 {leaf_cluster_id: [card_id...]} 直接写成一夜快照（全是无子叶子）。"""
    for cid, cards in leaves.items():
        conn.execute(
            "INSERT INTO tree_snapshots (night, cluster_id, parent_cluster_id, level, summary) VALUES (?, ?, NULL, 1, '')",
            (night, cid),
        )
        for card_id in cards:
            conn.execute(
                "INSERT INTO tree_snapshot_members (night, cluster_id, card_id, role) VALUES (?, ?, ?, 'primary')",
                (night, cid, card_id),
            )
    conn.commit()


class DiffEventsTest(unittest.TestCase):
    def test_four_event_types(self):
        conn, path = _tmp_conn()
        try:
            _put_snapshot(conn, "n1", {
                "O_cont":   ["c1", "c2", "c3"],
                "O_merge1": ["c10", "c11"],
                "O_merge2": ["c12", "c13"],
                "O_split":  ["c20", "c21", "c22", "c23"],
            })
            _put_snapshot(conn, "n2", {
                "N_cont":   ["c1", "c2", "c3", "c4"],
                "N_merged": ["c10", "c11", "c12", "c13"],
                "N_a":      ["c20", "c21"],
                "N_b":      ["c22", "c23"],
                "N_new":    ["c30", "c31"],
            })
            ev = treesnap.diff(conn, "n2", "n1")

            self.assertTrue(
                any(e["cluster_id"] == "N_new" for e in ev["new"]),
                f"new 未识别: {ev['new']}",
            )
            cont = [e for e in ev["continued"] if e["from"] == "O_cont"]
            self.assertEqual(len(cont), 1)
            self.assertEqual(cont[0]["cluster_id"], "N_cont")
            self.assertEqual(cont[0]["added"], ["c4"])
            merged = [e for e in ev["merged"] if e["cluster_id"] == "N_merged"]
            self.assertEqual(len(merged), 1)
            self.assertEqual(set(merged[0]["from"]), {"O_merge1", "O_merge2"})
            split = [e for e in ev["split"] if e["cluster_id"] == "O_split"]
            self.assertEqual(len(split), 1)
            self.assertEqual(set(split[0]["into"]), {"N_a", "N_b"})
        finally:
            conn.close()
            path.unlink(missing_ok=True)


class SnapshotPruneTest(unittest.TestCase):
    def test_snapshot_copies_and_prunes(self):
        conn, path = _tmp_conn()
        try:
            conn.execute("INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c1','x',NULL,1)")
            conn.execute("INSERT INTO clusters (cluster_id, summary, parent_cluster_id, level) VALUES ('c2','y','c1',2)")
            for card_id in ("k1", "k2", "k3"):
                conn.execute(
                    "INSERT INTO cards (card_id, session_id, headline, room) VALUES (?, 's', 't', 'room')",
                    (card_id,),
                )
                conn.execute("INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, 'c2', 'primary')", (card_id,))
            conn.commit()

            s1 = treesnap.snapshot(conn, night="2026-01-01", keep_nights=2)
            self.assertEqual(s1["clusters"], 2)
            self.assertEqual(s1["primary_members"], 3)
            treesnap.snapshot(conn, night="2026-01-02", keep_nights=2)
            treesnap.snapshot(conn, night="2026-01-03", keep_nights=2)

            nights = treesnap.snapshot_nights(conn)
            self.assertEqual(nights, ["2026-01-03", "2026-01-02"])
            self.assertEqual(treesnap.prev_night(conn, "2026-01-03"), "2026-01-02")
        finally:
            conn.close()
            path.unlink(missing_ok=True)


class VisibleClauseTest(unittest.TestCase):
    def test_literal_parity(self):
        self.assertEqual(
            policy.where(parse_view("room"), Field.CARD_ROW, "c"),
            ("(c.room = ? OR NULLIF(TRIM(COALESCE(c.share, '')), '') IS NOT NULL)", ["room"]),
        )
        self.assertEqual(
            policy.where(parse_view("other-room"), Field.CARD_ROW, "cards"),
            ("(cards.room = ? OR NULLIF(TRIM(COALESCE(cards.share, '')), '') IS NOT NULL)", ["other-room"]),
        )
        self.assertEqual(policy.where(View.ALL, Field.CARD_ROW, "c"), ("1=1", []))

    def test_functional_filter(self):
        conn, path = _tmp_conn()
        try:
            rows = [
                ("room_own", "room", ""),
                ("room_shared", "room", "s"),
                ("other-room_own", "other-room", ""),
                ("other-room_shared", "other-room", "s"),
            ]
            for cid, room, share in rows:
                conn.execute(
                    "INSERT INTO cards (card_id, session_id, headline, share, room) VALUES (?, 's', 't', ?, ?)",
                    (cid, share, room),
                )
            conn.commit()
            clause, params = policy.where(parse_view("room"), Field.CARD_ROW, "c")
            visible = {
                r["card_id"]
                for r in conn.execute(
                    f"SELECT card_id FROM cards c WHERE {clause}", params
                ).fetchall()
            }
            self.assertEqual(visible, {"room_own", "room_shared", "other-room_shared"})
        finally:
            conn.close()
            path.unlink(missing_ok=True)


class MultiscaleHippocampusRenderTest(unittest.TestCase):
    def _seed_cluster(self, conn, cid, parent, level, summary):
        conn.execute(
            "INSERT INTO clusters (cluster_id, parent_cluster_id, level, summary) VALUES (?, ?, ?, ?)",
            (cid, parent, level, summary),
        )

    def _seed_card(
        self,
        conn,
        card_id,
        cluster_id,
        *,
        ts,
        room="room",
        headline="",
        share="",
        private="",
        tags=(),
        salience=None,
        is_key=0,
        key_scope="share",
    ):
        db.insert_card(
            conn,
            {
                "card_id": card_id,
                "session_id": f"sess-{card_id}",
                "turns": [1, 1],
                "headline": headline or card_id,
                "share": share,
                "private": private,
                "timestamp": ts,
                "room": room,
                "tags": list(tags),
            },
        )
        conn.execute(
            "INSERT INTO cluster_members (card_id, cluster_id, role) VALUES (?, ?, 'primary')",
            (card_id, cluster_id),
        )
        if salience is not None:
            conn.execute(
                "INSERT INTO card_salience (card_id, salience, is_key, key_scope) VALUES (?, ?, ?, ?)",
                (card_id, salience, is_key, key_scope),
            )

    def _link_entities(self, conn):
        rows = conn.execute("SELECT DISTINCT tag FROM card_tags").fetchall()
        for idx, r in enumerate(rows, 1):
            conn.execute(
                "INSERT OR IGNORE INTO entities (entity_id, canonical_name) VALUES (?, ?)",
                (idx, r["tag"]),
            )
            conn.execute(
                "INSERT OR IGNORE INTO tag_entity_map (tag, entity_id) VALUES (?, ?)",
                (r["tag"], idx),
            )

    def test_coburst_rollup_blur_access_and_privacy_isolation(self):
        conn, path = _tmp_conn()
        now = dt.datetime(2026, 11, 27, 0, 0, tzinfo=dt.UTC)
        try:
            # 根1: 半年多前的一场发布大事件（被切碎成 3 个同期共爆子叶），外加一个更老但被 recall 翻热的旧叶
            self._seed_cluster(conn, "r_proj", None, 1, "项目")
            self._seed_cluster(conn, "m_launch", "r_proj", 2, "发布(9) 部署(8)")
            self._seed_cluster(conn, "l_s1", "m_launch", 3, "部署(3)")
            self._seed_cluster(conn, "l_s2", "m_launch", 3, "回归(3)")
            self._seed_cluster(conn, "l_s3", "m_launch", 3, "文档(3)")
            for i in range(4):
                self._seed_card(
                    conn, f"h1#{i}", "l_s1",
                    ts=f"2026-05-2{5+i}T10:00:00+00:00",
                    headline=f"部署流程 {i}", share=f"部署 {i}",
                    tags=["部署", "发布"], salience=(2.5 if i == 1 else -2.0), is_key=(1 if i == 1 else 0),
                )
                self._seed_card(
                    conn, f"h2#{i}", "l_s2",
                    ts=f"2026-05-2{6+i}T10:00:00+00:00",
                    headline=f"回归测试 {i}", share=f"回归 {i}",
                    tags=["回归", "发布"], salience=(3.0 if i == 2 else -2.0), is_key=(1 if i == 2 else 0),
                )
                self._seed_card(
                    conn, f"h3#{i}", "l_s3",
                    ts=f"2026-05-2{7+i}T10:00:00+00:00",
                    headline=f"文档定稿 {i}", share=f"文档 {i}",
                    tags=["文档", "发布"], salience=(3.5 if i == 0 else -2.0), is_key=(1 if i == 0 else 0),
                )

            # 旧叶但近期被 recall 翻热
            self._seed_cluster(conn, "l_recalled", "r_proj", 2, "旧设计(4)")
            self._seed_card(
                conn, "rec#1", "l_recalled",
                ts="2026-06-01T10:00:00+00:00",
                headline="六月的旧设计关键卡：这是一段超过四十八个字符的完整标题用于验证 recalled 区域不再把标题截断到半句", share="旧设计",
                tags=["旧设计"], salience=2.0, is_key=1,
            )
            for k in range(3):
                conn.execute(
                    "INSERT INTO card_access (card_id, viewer, source, ts) VALUES (?, 'room', 'search', ?)",
                    ("rec#1", f"2026-11-2{4+k}T10:00:00+00:00"),
                )

            # 根2: 近期本房强枝 vs 他房私有枝（私密 tag 不得泄漏到 room）
            self._seed_cluster(conn, "r_tech", None, 1, "技术")
            self._seed_cluster(conn, "l_room_hot", "r_tech", 2, "neroli(6)")
            for i in range(6):
                self._seed_card(
                    conn, f"dh#{i}", "l_room_hot",
                    ts=f"2026-11-2{1+i}T10:00:00+00:00",
                    room="room", headline=f"主线进展 {i}", share=f"主线 {i}",
                    tags=["neroli", "架构"],
                    salience=(3.0 if i == 2 else -2.0), is_key=(1 if i == 2 else 0),
                )

            # 外房私有枝（room 绝不可见其私密 tag 与卡片）
            self._seed_cluster(conn, "l_other_priv", "r_tech", 2, "机密词(4)")
            for i in range(4):
                self._seed_card(
                    conn, f"lp#{i}", "l_other_priv",
                    ts=f"2026-11-2{2+i}T10:00:00+00:00",
                    room="other-room", headline=f"外房私密标题 {i}", share="", private=f"秘密 {i}",
                    tags=["外房机密tag"], salience=2.0, is_key=1,
                )

            # 创建许多低峰冷叶来拉开相对分档比例（保证 strong/mid/cold 都有分布）
            self._seed_cluster(conn, "r_cold", None, 1, "日常杂项")
            for idx in range(40):
                cid = f"l_cold_{idx:02d}"
                self._seed_cluster(conn, cid, "r_cold", 2, f"杂项{idx}(1)")
                self._seed_card(
                    conn, f"cold#{idx}", cid,
                    ts="2026-04-10T10:00:00+00:00",
                    room="room", headline=f"冷卡 {idx}", share=f"冷卡 {idx}",
                    tags=[f"日常词{idx}"], salience=-2.0, is_key=0,
                )

            self._link_entities(conn)
            conn.commit()

            report_room = treesnap.render_report(
                conn, night="2026-11-27", viewer=parse_view("room"), now=now
            )
            # 1. m_launch 作为同期共爆中层节点合并出现，且带稀疏月度分布与子主题
            self.assertIn('<leaf id="m_launch" n="12" hist="05:12" merged="3"', report_room)
            self.assertIn("[room] 文档定稿 0", report_room)
            # 2. 近期强叶 l_room_hot 清晰展开关键卡（无折叠噪音），并附带房间标记
            self.assertIn('<leaf id="l_room_hot" n="6" hist="11:6"', report_room)
            self.assertNotIn("折叠", report_room)
            self.assertIn("[room] 主线进展 2", report_room)
            # 3. card_access 翻热卡在顶部 <recalled> 与枝条属性出现
            self.assertIn("<recalled>", report_room)
            self.assertIn(
                "rec#1 r=3 [room] 六月的旧设计关键卡：这是一段超过四十八个字符的完整标题用于验证 recalled 区域不再把标题截断到半句",
                report_room,
            )
            # 4. other-room 私有卡及其私密 tag 绝不出现在 room 视角里
            self.assertNotIn("外房私密标题", report_room)
            self.assertNotIn("外房机密tag", report_room)
            self.assertNotIn("l_other_priv", report_room)
            # 5. 冷枝收拢在 <cold> 标签中
            self.assertIn("<cold ", report_room)

            # other-room 视角可以看到自己的私有枝
            report_other = treesnap.render_report(
                conn, night="2026-11-27", viewer=parse_view("other-room"), now=now
            )
            self.assertIn("外房机密tag", report_other)
        finally:
            conn.close()
            path.unlink(missing_ok=True)

    def test_leaf_own_ratio_attribute(self):
        conn, path = _tmp_conn()
        now = dt.datetime(2026, 11, 27, 0, 0, tzinfo=dt.UTC)
        try:
            # 1. 混合 merged 叶子：2 个同爆子叶，共 8 张（2 张 room + 6 张 other-room share）
            self._seed_cluster(conn, "r_mix", None, 1, "混合话题")
            self._seed_cluster(conn, "m_mix", "r_mix", 2, "联合项目(8)")
            self._seed_cluster(conn, "l_m1", "m_mix", 3, "子枝一(4)")
            self._seed_cluster(conn, "l_m2", "m_mix", 3, "子枝二(4)")
            for i in range(4):
                self._seed_card(
                    conn, f"m1#{i}", "l_m1",
                    ts=f"2026-08-1{i}T10:00:00+00:00",
                    room=("room" if i == 0 else "other-room"),
                    headline=f"联合一 {i}", share=f"共享一 {i}",
                    tags=["联合"], salience=1.0, is_key=(1 if i == 1 else 0),
                )
                self._seed_card(
                    conn, f"m2#{i}", "l_m2",
                    ts=f"2026-08-1{i}T12:00:00+00:00",
                    room=("room" if i == 0 else "other-room"),
                    headline=f"联合二 {i}", share=f"共享二 {i}",
                    tags=["联合"], salience=1.0, is_key=(1 if i == 2 else 0),
                )

            # 2. 混合普通（非 merged）叶子：4 张（3 张 room + 1 张 other-room share）
            self._seed_cluster(conn, "l_crisp_mix", "r_mix", 2, "近期混卡(4)")
            for i in range(4):
                self._seed_card(
                    conn, f"cm#{i}", "l_crisp_mix",
                    ts=f"2026-11-2{i+1}T10:00:00+00:00",
                    room=("other-room" if i == 0 else "room"),
                    headline=f"混卡 {i}", share=f"混卡共享 {i}",
                    tags=["近期"], salience=1.0, is_key=(1 if i == 0 else 0),
                )

            # 3. 纯旁观叶子：4 张全为 other-room 共享卡
            self._seed_cluster(conn, "l_bystander", "r_mix", 2, "旁观枝(4)")
            for i in range(4):
                self._seed_card(
                    conn, f"by#{i}", "l_bystander",
                    ts=f"2026-11-2{i+1}T11:00:00+00:00",
                    room="other-room",
                    headline=f"旁观 {i}", share=f"旁观共享 {i}",
                    tags=["旁观"], salience=1.0, is_key=(1 if i == 0 else 0),
                )

            # 4. 纯本房叶子：4 张全为 room 卡
            self._seed_cluster(conn, "l_pure_own", "r_mix", 2, "纯本房(4)")
            for i in range(4):
                self._seed_card(
                    conn, f"po#{i}", "l_pure_own",
                    ts=f"2026-11-2{i+1}T12:00:00+00:00",
                    room="room",
                    headline=f"纯本房 {i}", share=f"纯本房 {i}",
                    tags=["本房"], salience=1.0, is_key=(1 if i == 0 else 0),
                )

            self._link_entities(conn)
            conn.commit()

            report_room = treesnap.render_report(
                conn, night="2026-11-27", viewer=parse_view("room"), now=now
            )
            self.assertIn('<leaf id="m_mix" n="8" own="2/8" hist="08:8" merged="2"', report_room)
            self.assertIn('<leaf id="l_crisp_mix" n="4" own="3/4" hist="11:4"', report_room)
            self.assertIn('<leaf id="l_bystander" n="4" own="0/4" hist="11:4"', report_room)
            self.assertIn('<leaf id="l_pure_own" n="4" hist="11:4"', report_room)
            # topic / group 不应出现 own
            topic_line = next(
                ln for ln in report_room.splitlines() if '<topic id="r_mix"' in ln
            )
            self.assertNotIn("own=", topic_line)

            # View.ALL 视角不标 own
            report_all = treesnap.render_report(
                conn, night="2026-11-27", viewer=View.ALL, now=now
            )
            self.assertNotIn("own=", report_all)
        finally:
            conn.close()
            path.unlink(missing_ok=True)

    def test_private_key_scope_only_highlights_for_owner_and_all(self):
        conn, path = _tmp_conn()
        now = dt.datetime(2026, 11, 27, 0, 0, tzinfo=dt.UTC)
        try:
            self._seed_cluster(conn, "r_priv", None, 1, "情绪")
            self._seed_cluster(conn, "l_priv", "r_priv", 2, "危机(5)")
            for i in range(5):
                is_priv_key = (i == 1)
                self._seed_card(
                    conn,
                    f"pk#{i}",
                    "l_priv",
                    ts=f"2026-11-2{i+1}T10:00:00+00:00",
                    room="den",
                    headline=f"状态记录 {i}",
                    share=f"常规记录 {i}",
                    private="深夜崩溃信号" if is_priv_key else "",
                    tags=["情绪"],
                    salience=(3.0 if is_priv_key else -2.0),
                    is_key=(1 if is_priv_key else 0),
                    key_scope=("private" if is_priv_key else "share"),
                )
            self._link_entities(conn)
            conn.commit()

            report_den = treesnap.render_report(
                conn, night="2026-11-27", viewer=parse_view("den"), now=now
            )
            self.assertIn("★ 11-22 [den] 状态记录 1 (pk#1)", report_den)

            report_all = treesnap.render_report(
                conn, night="2026-11-27", viewer=View.ALL, now=now
            )
            self.assertIn("★ 11-22 [den] 状态记录 1 (pk#1)", report_all)

            report_other = treesnap.render_report(
                conn, night="2026-11-27", viewer=parse_view("greenhouse"), now=now
            )
            self.assertNotIn("★ 11-22 [den] 状态记录 1 (pk#1)", report_other)
            self.assertNotIn("pk#1", report_other)
        finally:
            conn.close()
            path.unlink(missing_ok=True)

    def test_snapshot_diff_freshness_and_mid_leaf_expansion(self):
        conn, path = _tmp_conn()
        now = dt.datetime(2026, 12, 14, 5, 0, tzinfo=dt.UTC)
        try:
            # 高分强枝占满 strong_n，让 l_mid 稳稳落入 mid 档
            self._seed_cluster(conn, "r_main", None, 1, "主线")
            for idx in range(20):
                cid = f"l_strong_{idx:02d}"
                self._seed_cluster(conn, cid, "r_main", 2, f"强枝{idx}(5)")
                for j in range(5):
                    self._seed_card(
                        conn,
                        f"st{idx}#{j}",
                        cid,
                        ts=f"2026-12-1{j}T10:00:00+00:00",
                        room="den",
                        headline=f"强枝 {idx}-{j}",
                        share=f"强枝 {idx}-{j}",
                        tags=[f"强{idx}"],
                        salience=2.0,
                        is_key=1,
                    )

            # 目标 mid 枝：昨夜快照里已有 2 张旧卡；今日重聚后新增 3 张（含 1 张昨夜零点前）
            self._seed_cluster(conn, "l_mid", "r_main", 2, "流星雨(5)")
            self._seed_card(
                conn, "old#1", "l_mid",
                ts="2026-05-07T17:10:00+00:00",
                room="den", headline="五月旧卡", share="五月旧卡",
                tags=["流星雨"], salience=-5.0, is_key=0,
            )
            self._seed_card(
                conn, "old#2", "l_mid",
                ts="2026-10-10T16:26:00+00:00",
                room="den", headline="十月旧卡", share="十月旧卡",
                tags=["流星雨"], salience=-1.0, is_key=0,
            )
            # 昨夜快照（只含强枝和 old#1/#2）
            treesnap.snapshot(conn, night="2026-12-13")

            # 本轮重聚新加入的 3 张卡（包含 12-13 23:18 CST 零点前的关键卡）
            self._seed_card(
                conn, "new#1", "l_mid",
                ts="2026-12-13T15:18:00+00:00",
                room="den", headline="流星雨第一张（零点前）", share="第一张",
                tags=["流星雨"], salience=1.4, is_key=1,
            )
            self._seed_card(
                conn, "new#2", "l_mid",
                ts="2026-12-13T16:03:00+00:00",
                room="den", headline="流星雨第二张（零点后）", share="第二张",
                tags=["流星雨"], salience=-3.0, is_key=0,
            )
            self._seed_card(
                conn, "new#3", "l_mid",
                ts="2026-12-13T16:47:00+00:00",
                room="den", headline="流星雨第三张（最新）", share="第三张",
                tags=["流星雨"], salience=0.7, is_key=0,
            )
            self._link_entities(conn)
            conn.commit()

            report = treesnap.render_report(
                conn,
                night="2026-12-14",
                viewer=parse_view("den"),
                fresh_after_night="2026-12-13",
                fresh_from_success=True,
                now=now,
            )
            self.assertIn('since="2026-12-13" since_new="3"', report)
            self.assertNotIn("recent72h=", report)
            self.assertIn('<leaf id="l_mid" n="5" hist="05:1,10:1,12:3" new="3"', report)
            self.assertIn("★ 12-13 [den] 流星雨第一张（零点前） (new#1)", report)
            self.assertIn("✦ 12-14 [den] 流星雨第二张（零点后） (new#2)", report)
            self.assertIn("→ 12-14 [den] 流星雨第三张（最新） (new#3)", report)
        finally:
            conn.close()
            path.unlink(missing_ok=True)

    def test_tonight_night_uses_cfg_timezone(self) -> None:
        from types import SimpleNamespace

        cfg = SimpleNamespace(settings={"timezone": "UTC"})
        got = treesnap.tonight_night(cfg=cfg)
        self.assertRegex(got, r"^\d{4}-\d{2}-\d{2}$")


if __name__ == "__main__":
    unittest.main()
