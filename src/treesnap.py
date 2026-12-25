"""Midlayer 模块（一）：夜间树快照 + 叶子层身份匹配 + 多尺度海马体全景树渲染。

纯 SQL + 集合运算，不需要模型。

职责边界：本模块只读 clusters / cluster_members / cards / card_tags / tag_entity_map /
entities / card_salience / card_access，写自己的 tree_snapshots / tree_snapshot_members；
只依赖 db / config / policy / timefmt，不 import Index（graph/community/embedding）。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import policy
import treesnap_core
from config import Config, load_settings, stop_tags
from policy import Field, View, parse_view
from timefmt import configured_timezone


def _midlayer_thresholds() -> tuple[float, float]:
    ml = load_settings().get("midlayer", {})
    return float(ml.get("home_min", 0.5)), float(ml.get("split_min", 0.3))


def tonight_night(*, cfg: Config | None = None) -> str:
    """今夜的本地日期字符串（如 2026-07-03）。night 一律用本地时区。"""
    if cfg is not None and isinstance(cfg.settings, dict) and cfg.settings.get("timezone"):
        tz = ZoneInfo(str(cfg.settings["timezone"]))
    else:
        tz = configured_timezone()
    return dt.datetime.now(tz).strftime("%Y-%m-%d")


# ---- 快照 ----

def snapshot(
    conn: sqlite3.Connection,
    night: str | None = None,
    keep_nights: int | None = None,
) -> dict:
    """把当前 clusters / cluster_members 原样拷成 night 的快照，并清理过期夜。

    同夜重跑幂等（先删该夜再拷）。keep_nights 缺省读 settings.midlayer.snapshot_keep_nights。
    """
    night = night or tonight_night()
    if keep_nights is None:
        keep_nights = load_settings().get("midlayer", {}).get("snapshot_keep_nights", 14)

    conn.execute("DELETE FROM tree_snapshot_members WHERE night = ?", (night,))
    conn.execute("DELETE FROM tree_snapshots WHERE night = ?", (night,))
    conn.execute(
        """
        INSERT INTO tree_snapshots (night, cluster_id, parent_cluster_id, level, summary)
        SELECT ?, cluster_id, parent_cluster_id, level, summary FROM clusters
        """,
        (night,),
    )
    conn.execute(
        """
        INSERT INTO tree_snapshot_members (night, cluster_id, card_id, role)
        SELECT ?, cluster_id, card_id, role FROM cluster_members
        """,
        (night,),
    )
    pruned = _prune_snapshots(conn, keep_nights)
    conn.commit()
    n_clusters = conn.execute(
        "SELECT COUNT(*) AS n FROM tree_snapshots WHERE night = ?", (night,)
    ).fetchone()["n"]
    n_members = conn.execute(
        "SELECT COUNT(*) AS n FROM tree_snapshot_members WHERE night = ? AND role='primary'",
        (night,),
    ).fetchone()["n"]
    return {
        "night": night,
        "clusters": n_clusters,
        "primary_members": n_members,
        "pruned_nights": pruned,
    }


def _prune_snapshots(conn: sqlite3.Connection, keep_nights: int) -> list[str]:
    nights = snapshot_nights(conn)
    stale = nights[keep_nights:] if keep_nights and keep_nights > 0 else []
    for n in stale:
        conn.execute("DELETE FROM tree_snapshot_members WHERE night = ?", (n,))
        conn.execute("DELETE FROM tree_snapshots WHERE night = ?", (n,))
    return stale


def snapshot_nights(conn: sqlite3.Connection) -> list[str]:
    """已有快照的夜，新到旧。"""
    return [
        r["night"]
        for r in conn.execute(
            "SELECT DISTINCT night FROM tree_snapshots ORDER BY night DESC"
        ).fetchall()
    ]


def prev_night(conn: sqlite3.Connection, night: str) -> str | None:
    row = conn.execute(
        "SELECT MAX(night) AS p FROM tree_snapshots WHERE night < ?", (night,)
    ).fetchone()
    return row["p"] if row and row["p"] else None


# ---- 叶子层身份匹配 ----

def _leaf_members(conn: sqlite3.Connection, night: str) -> dict[str, set[str]]:
    """该夜每个叶子（快照内无子）的 primary 成员集合。"""
    leaves = {
        r["cluster_id"]
        for r in conn.execute(
            """
            SELECT cluster_id FROM tree_snapshots s
            WHERE night = ? AND NOT EXISTS (
              SELECT 1 FROM tree_snapshots c
              WHERE c.night = s.night AND c.parent_cluster_id = s.cluster_id
            )
            """,
            (night,),
        ).fetchall()
    }
    out: dict[str, set[str]] = {cid: set() for cid in leaves}
    for r in conn.execute(
        "SELECT cluster_id, card_id FROM tree_snapshot_members WHERE night = ? AND role='primary'",
        (night,),
    ).fetchall():
        if r["cluster_id"] in out:
            out[r["cluster_id"]].add(r["card_id"])
    return {cid: members for cid, members in out.items() if members}


def diff(conn: sqlite3.Connection, night: str, prev: str) -> dict:
    """昨夜(prev) → 今夜(night) 的叶子层事件。"""
    home_min, split_min = _midlayer_thresholds()
    old = _leaf_members(conn, prev)
    new = _leaf_members(conn, night)

    home: dict[str, str | None] = {}
    split_targets: dict[str, list[str]] = {}
    for o, o_members in old.items():
        best_n, best_ov = None, 0.0
        targets = []
        for n, n_members in new.items():
            inter = len(o_members & n_members)
            if not inter:
                continue
            ov = inter / len(o_members)
            if ov > best_ov:
                best_n, best_ov = n, ov
            if ov >= split_min:
                targets.append(n)
        home[o] = best_n if best_ov >= home_min else None
        if len(targets) >= 2:
            split_targets[o] = sorted(targets)

    homes_by_n: dict[str, list[str]] = {}
    for o, n in home.items():
        if n is not None:
            homes_by_n.setdefault(n, []).append(o)

    events: dict[str, list] = {"new": [], "continued": [], "merged": [], "split": []}
    for n, n_members in new.items():
        os_list = sorted(homes_by_n.get(n, []))
        if not os_list:
            events["new"].append({"cluster_id": n, "members": sorted(n_members)})
        elif len(os_list) == 1:
            o = os_list[0]
            added = sorted(n_members - old[o])
            events["continued"].append({"cluster_id": n, "from": o, "added": added})
        else:
            events["merged"].append({"cluster_id": n, "from": os_list})
    for o, targets in split_targets.items():
        events["split"].append({"cluster_id": o, "into": targets})
    return events


def lineage(conn: sqlite3.Connection, night: str, prev: str) -> dict[str, list[tuple[str, float]]]:
    """每个今夜叶 N 的来源线：[(昨夜叶 O, 占比 |O∩N|/|O|), ...]，占比降序。空=新线。"""
    old = _leaf_members(conn, prev)
    new = _leaf_members(conn, night)
    out: dict[str, list[tuple[str, float]]] = {}
    for n, n_members in new.items():
        sources = [
            (o, len(o_members & n_members) / len(o_members))
            for o, o_members in old.items()
            if o_members & n_members
        ]
        sources.sort(key=lambda t: t[1], reverse=True)
        out[n] = sources
    return out


def _fresh_cutoff(prev: str) -> str:
    """fresh 分界：prev 快照夜的次日本地零点，转 UTC ISO。"""
    return treesnap_core.fresh_cutoff(prev, configured_timezone())


def _local_date(ts: str | None) -> str:
    """ISO 时间戳 → 本地日期（YYYY-MM-DD）；无时间戳给「—」。"""
    return treesnap_core.local_date(ts, configured_timezone())


def _visible_label(conn: sqlite3.Connection, card_ids: list[str], topn: int = 4) -> str:
    """从给定（已按 viewer 过滤的）卡的实体重新聚合社区标签。"""
    if not card_ids:
        return "(空)"
    ph = ",".join("?" for _ in card_ids)
    stop = sorted(stop_tags())
    stop_ph = ",".join("?" for _ in stop)
    rows = conn.execute(
        f"""
        SELECT e.canonical_name AS ent, COUNT(*) AS c
        FROM card_tags ct
        JOIN tag_entity_map map ON map.tag = ct.tag
        JOIN entities e ON e.entity_id = map.entity_id
        WHERE ct.card_id IN ({ph})
          AND lower(e.canonical_name) NOT IN ({stop_ph})
        GROUP BY e.entity_id ORDER BY c DESC LIMIT ?
        """,
        (*card_ids, *stop, topn),
    ).fetchall()
    return " ".join(f"{r['ent']}({r['c']})" for r in rows) or "(无实体)"


# ---- 多尺度海马体全景树 ----

_parse_utc = treesnap_core.parse_utc
_clean_summary_tags = treesnap_core.clean_summary_tags


def _load_visible_card_entities(
    conn: sqlite3.Connection, viewer: View
) -> dict[str, list[str]]:
    """一次性按 viewer 权限加载可见卡片的去重规范实体，避免跨房泄露私有 tag。"""
    vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
    stop = sorted(stop_tags())
    stop_clause = ""
    params: list[Any] = list(vis_params)
    if stop:
        stop_ph = ",".join("?" for _ in stop)
        stop_clause = f" AND lower(e.canonical_name) NOT IN ({stop_ph})"
        params.extend(stop)
    try:
        rows = conn.execute(
            f"""
            SELECT ct.card_id, e.canonical_name AS ent
            FROM card_tags ct
            JOIN cards c ON c.card_id = ct.card_id
            JOIN tag_entity_map map ON map.tag = ct.tag
            JOIN entities e ON e.entity_id = map.entity_id
            WHERE {vis_sql}{stop_clause}
            """,
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["card_id"], []).append(r["ent"])
    return out


def _load_access_events(conn: sqlite3.Connection) -> dict[str, list[tuple[str, str]]]:
    """读取 card_access 取用事件（只认 source='search'）。缺表时容错返回空。"""
    try:
        rows = conn.execute(
            "SELECT card_id, viewer, ts FROM card_access WHERE source = 'search'"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    out: dict[str, list[tuple[str, str]]] = {}
    for r in rows:
        out.setdefault(r["card_id"], []).append((r["ts"] or "", r["viewer"] or ""))
    return out


def _fresh_baseline_state(
    conn: sqlite3.Connection,
    night: str,
    fresh_after_night: str | None,
    fresh_from_success: bool,
    now_utc: dt.datetime,
) -> tuple[str | None, set[str] | None, str]:
    """确定 fresh 卡判定基准：(fresh_baseline_night, baseline_card_ids, since_cutoff)。"""
    prev = prev_night(conn, night)
    fresh_baseline = (
        fresh_after_night if fresh_from_success else (fresh_after_night or prev)
    )
    baseline_card_ids: set[str] | None = None
    if fresh_baseline:
        has_snap = conn.execute(
            "SELECT 1 FROM tree_snapshots WHERE night = ? LIMIT 1",
            (fresh_baseline,),
        ).fetchone()
        if has_snap is not None:
            snap_rows = conn.execute(
                "SELECT DISTINCT card_id FROM tree_snapshot_members WHERE night = ? AND role = 'primary'",
                (fresh_baseline,),
            ).fetchall()
            baseline_card_ids = {r["card_id"] for r in snap_rows}

    since_cutoff = (
        _fresh_cutoff(fresh_baseline)
        if fresh_baseline
        else (now_utc - dt.timedelta(hours=48)).isoformat()
    )
    return fresh_baseline, baseline_card_ids, since_cutoff


def collect_fresh_card_ids(
    conn: sqlite3.Connection,
    night: str | None = None,
    viewer: View = View.ALL,
    fresh_after_night: str | None = None,
    fresh_from_success: bool = False,
    *,
    now: dt.datetime | None = None,
) -> set[str]:
    """按与 render_report 完全一致的口径，返回当前视角下本轮新卡 ID 集合。"""
    night = night or tonight_night()
    now_utc = _parse_utc(now.isoformat()) if now is not None else dt.datetime.now(dt.UTC)
    assert now_utc is not None
    _, baseline_card_ids, since_cutoff = _fresh_baseline_state(
        conn, night, fresh_after_night, fresh_from_success, now_utc
    )
    vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
    rows = conn.execute(
        f"SELECT c.card_id, c.timestamp FROM cards c WHERE {vis_sql}",
        vis_params,
    ).fetchall()
    if baseline_card_ids is not None:
        return {r["card_id"] for r in rows if r["card_id"] not in baseline_card_ids}
    return {r["card_id"] for r in rows if (r["timestamp"] or "") >= since_cutoff}


def render_report(
    conn: sqlite3.Connection,
    night: str | None = None,
    viewer: View = View.ALL,
    fresh_after_night: str | None = None,
    fresh_from_success: bool = False,
    *,
    cold_start: bool = False,
    now: dt.datetime | None = None,
) -> str:
    """多尺度海马体全景树：幂律时间衰减 + 7日局部高峰 + 同期共爆树割 + 亲历加权 + 远近景深虚化。"""
    night = night or tonight_night()
    now_utc = _parse_utc(now.isoformat()) if now is not None else dt.datetime.now(dt.UTC)
    assert now_utc is not None

    cluster_rows = conn.execute(
        "SELECT cluster_id, parent_cluster_id, level, summary FROM clusters"
    ).fetchall()
    if not cluster_rows:
        return f"（{night} 尚无聚类树数据）\n"

    clusters: dict[str, dict[str, Any]] = {r["cluster_id"]: dict(r) for r in cluster_rows}
    children: dict[str | None, list[str]] = {}
    for cid, c in clusters.items():
        children.setdefault(c["parent_cluster_id"], []).append(cid)

    vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
    has_salience = True
    try:
        card_rows = conn.execute(
            f"""
            SELECT cm.cluster_id, c.card_id, c.timestamp, c.headline, c.room,
                   cs.salience, cs.is_key, cs.key_scope
            FROM cluster_members cm
            JOIN cards c ON c.card_id = cm.card_id
            LEFT JOIN card_salience cs ON cs.card_id = c.card_id
            WHERE cm.role = 'primary' AND {vis_sql}
            ORDER BY c.timestamp ASC, c.card_id ASC
            """,
            vis_params,
        ).fetchall()
    except sqlite3.OperationalError:
        has_salience = False
        card_rows = conn.execute(
            f"""
            SELECT cm.cluster_id, c.card_id, c.timestamp, c.headline, c.room,
                   NULL AS salience, NULL AS is_key, NULL AS key_scope
            FROM cluster_members cm
            JOIN cards c ON c.card_id = cm.card_id
            WHERE cm.role = 'primary' AND {vis_sql}
            ORDER BY c.timestamp ASC, c.card_id ASC
            """,
            vis_params,
        ).fetchall()

    if not card_rows:
        return f"（{night} 对当前视角尚无可见记忆卡）\n"

    direct_cards: dict[str, list[dict[str, Any]]] = {}
    for r in card_rows:
        row_dict = dict(r)
        if not has_salience:
            row_dict["salience"] = None
            row_dict["is_key"] = None
            row_dict["key_scope"] = "share"
        direct_cards.setdefault(row_dict["cluster_id"], []).append(row_dict)

    card_entities = _load_visible_card_entities(conn, viewer)
    acc_by_card = _load_access_events(conn)

    fresh_baseline, baseline_card_ids, since_cutoff = _fresh_baseline_state(
        conn, night, fresh_after_night, fresh_from_success, now_utc
    )

    def effective_is_key(c: dict[str, Any]) -> bool:
        if not c["is_key"]:
            return False
        if (c.get("key_scope") or "share") == "private":
            return policy.can_read_private(viewer, c)
        return True

    return treesnap_core.render_memory_tree(
        night=night,
        viewer_label=viewer.label(),
        viewer_all_rooms=viewer.all_rooms,
        clusters=clusters,
        children=children,
        direct_cards=direct_cards,
        card_entities=card_entities,
        acc_by_card=acc_by_card,
        fresh_baseline=fresh_baseline,
        baseline_card_ids=baseline_card_ids,
        since_cutoff=since_cutoff,
        now_utc=now_utc,
        tz=configured_timezone(),
        cold_start=cold_start,
        is_key_fn=effective_is_key,
        is_own_room_fn=viewer.includes,
        is_own_viewer_fn=viewer.includes,
    )


def _main() -> None:
    import argparse
    from db import connect

    ap = argparse.ArgumentParser(description="treesnap：夜间树快照 / 海马体全景树报告")
    ap.add_argument("--snapshot", action="store_true", help="拷今夜快照并清理过期夜")
    ap.add_argument("--report", action="store_true", help="打印多尺度海马体全景树")
    ap.add_argument("--night", default=None, help="指定夜（默认今夜本地日期）")
    ap.add_argument("--viewer", default="*", help="房间视角（房间名、逗号分隔或 *）")
    ap.add_argument("--cold-start", action="store_true", help="去除时间衰减并放宽展开，用于首次建档")
    args = ap.parse_args()
    conn = connect()
    if args.snapshot:
        print(snapshot(conn, night=args.night))
    if args.report or not args.snapshot:
        print(
            render_report(
                conn,
                night=args.night,
                viewer=parse_view(args.viewer),
                cold_start=args.cold_start,
            )
        )


if __name__ == "__main__":
    _main()
