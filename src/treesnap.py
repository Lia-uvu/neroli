"""Midlayer 模块（一）：夜间树快照 + 叶子层身份匹配 + 多尺度海马体全景树渲染。

纯 SQL + 集合运算，不需要模型。

职责边界：本模块只读 clusters / cluster_members / cards / card_tags / tag_entity_map /
entities / card_salience / card_access，写自己的 tree_snapshots / tree_snapshot_members；
只依赖 db / config / policy / timefmt，不 import Index（graph/community/embedding）。
"""
from __future__ import annotations

import datetime as dt
import math
import re
import sqlite3
from collections import Counter
from typing import Any
from zoneinfo import ZoneInfo

import policy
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
    boundary = dt.datetime.strptime(prev, "%Y-%m-%d").replace(
        tzinfo=configured_timezone()
    ) + dt.timedelta(days=1)
    return boundary.astimezone(dt.UTC).isoformat()


def _local_date(ts: str | None) -> str:
    """ISO 时间戳 → 本地日期（YYYY-MM-DD）；无时间戳给「—」。"""
    if not ts:
        return "—"
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts[:10]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(configured_timezone()).strftime("%Y-%m-%d")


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

def _parse_utc(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _clean_summary_tags(summary: str, topn: int) -> str:
    parts = [re.sub(r"\(\d+\)", "", w).strip() for w in (summary or "").split()]
    cleaned = [p for p in parts if p][:topn]
    return "/".join(cleaned) or "(无标签)"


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

    def is_fresh_card(c: dict[str, Any]) -> bool:
        if baseline_card_ids is not None:
            return c["card_id"] not in baseline_card_ids
        return (c.get("timestamp") or "") >= since_cutoff

    def age_days(ts: str | None) -> float:
        parsed = _parse_utc(ts)
        if parsed is None:
            return 180.0
        return max(0.0, (now_utc - parsed).total_seconds() / 86400.0)

    # 自底向上收集子树卡片（按 card_id 去重防重复归属）
    sub_cards: dict[str, list[dict[str, Any]]] = {}

    def get_sub_cards(cid: str) -> list[dict[str, Any]]:
        if cid in sub_cards:
            return sub_cards[cid]
        seen: dict[str, dict[str, Any]] = {}
        for c in direct_cards.get(cid, []):
            seen[c["card_id"]] = c
        for ch in children.get(cid, []):
            for c in get_sub_cards(ch):
                seen[c["card_id"]] = c
        ordered = sorted(
            seen.values(), key=lambda x: ((x.get("timestamp") or ""), x["card_id"])
        )
        sub_cards[cid] = ordered
        return ordered

    for cid in clusters:
        get_sub_cards(cid)

    def cluster_tags(cid: str, topn: int = 4) -> str:
        cards = sub_cards.get(cid, [])
        counts: Counter[str] = Counter()
        for c in cards:
            for ent in card_entities.get(c["card_id"], ()):
                counts[ent] += 1
        if counts:
            top_ents = [ent for ent, _ in counts.most_common(topn)]
            return "/".join(top_ents)
        return _clean_summary_tags(clusters[cid]["summary"], topn)

    def effective_is_key(c: dict[str, Any]) -> bool:
        if not c["is_key"]:
            return False
        if (c.get("key_scope") or "share") == "private":
            return policy.can_read_private(viewer, c)
        return True

    def card_weight(c: dict[str, Any]) -> float:
        sal_w = 1.5 if effective_is_key(c) else (1.0 if c["salience"] is None else 0.7)
        room_w = 1.0 if (viewer.all_rooms or viewer.includes(c["room"])) else 0.4
        return sal_w * room_w

    def score_node(cid: str) -> dict[str, Any] | None:
        cards = sub_cards.get(cid, [])
        if not cards:
            return None
        ages = [age_days(c.get("timestamp")) for c in cards]
        ws = [card_weight(c) for c in cards]
        key_cnt = sum(1 for c in cards if effective_is_key(c))
        fresh_cnt = sum(1 for c in cards if is_fresh_card(c))

        best_peak = 0.0
        best_peak_age = ages[-1]
        best_peak_date = _local_date(cards[-1].get("timestamp"))
        for i, ai in enumerate(ages):
            dens = sum(
                ws[j] * math.exp(-abs(ai - ages[j]) / 7.0)
                for j in range(len(ages))
            )
            if dens > best_peak:
                best_peak = dens
                best_peak_age = ai
                best_peak_date = _local_date(cards[i].get("timestamp"))

        if cold_start:
            act_w = sum(ws)
        else:
            act_w = sum(w * ((1.0 + a / 10.0) ** -0.45) for w, a in zip(ws, ages))
        read_cnt = 0
        act_r = 0.0
        latest_read_age = 9999.0
        for c in cards:
            for ats, acc_viewer in acc_by_card.get(c["card_id"], ()):
                read_cnt += 1
                ra = age_days(ats)
                if ra < latest_read_age:
                    latest_read_age = ra
                rw = (
                    1.5
                    if (
                        viewer.all_rooms
                        or acc_viewer == "*"
                        or viewer.includes(acc_viewer)
                    )
                    else 0.6
                )
                act_r += rw if cold_start else rw * ((1.0 + ra / 10.0) ** -0.45)

        peak_decayed = (
            best_peak
            if cold_start
            else best_peak * ((1.0 + best_peak_age / 21.0) ** -0.35)
        )
        has_unscored = any(c["salience"] is None for c in cards)
        backbone = 1.0 if (key_cnt > 0 or has_unscored or len(cards) < 4) else 0.7
        burst = best_peak / max(sum(ws), 1e-6)
        imprint = (peak_decayed + 0.35 * act_r + 1.2 * math.log1p(act_w)) * backbone

        local_dates = [
            _local_date(c.get("timestamp")) for c in cards if c.get("timestamp")
        ]
        return {
            "cid": cid,
            "level": int(clusters[cid]["level"]),
            "is_leaf": not any(
                sub_cards.get(ch) for ch in children.get(cid, ())
            ),
            "n": len(cards),
            "keys": key_cnt,
            "fresh": fresh_cnt,
            "peak": best_peak,
            "peak_date": best_peak_date,
            "peak_age": best_peak_age,
            "act_w": act_w,
            "act_r": act_r,
            "reads": read_cnt,
            "latest_read_age": latest_read_age,
            "latest_age": min(ages),
            "burst": burst,
            "score": imprint,
            "d0": local_dates[0] if local_dates else "—",
            "d1": local_dates[-1] if local_dates else "—",
        }

    stats: dict[str, dict[str, Any]] = {}
    for cid in clusters:
        st = score_node(cid)
        if st is not None:
            stats[cid] = st

    if not stats:
        return f"（{night} 对当前视角尚无可见记忆卡）\n"

    # 非根内部节点的同期共爆检验
    for cid, st in stats.items():
        if st["is_leaf"]:
            st["synergy"] = 1.0
            st["coburst_kids"] = 1
            continue
        kids = [ch for ch in children.get(cid, ()) if ch in stats]
        max_kp = max((stats[ch]["peak"] for ch in kids), default=1e-6)
        st["synergy"] = st["peak"] / max(max_kp, 1e-6)
        pa = st["peak_age"]
        contribs = []
        for ch in kids:
            dens = sum(
                card_weight(c) * math.exp(-abs(pa - age_days(c.get("timestamp"))) / 7.0)
                for c in sub_cards[ch]
            )
            contribs.append(dens)
        st["coburst_kids"] = sum(
            1 for d in contribs if d >= max(1.2, 0.15 * st["peak"])
        )

    def ancestors(cid: str) -> set[str]:
        out: set[str] = set()
        cur = clusters[cid]["parent_cluster_id"]
        while cur:
            out.add(cur)
            cur = clusters[cur]["parent_cluster_id"]
        return out

    def descendants(cid: str) -> set[str]:
        out: set[str] = set()
        stack = list(children.get(cid, ()))
        while stack:
            x = stack.pop()
            out.add(x)
            stack.extend(children.get(x, ()))
        return out

    # 多尺度互不重叠树割
    pool = [
        s
        for s in stats.values()
        if s["is_leaf"]
        or (
            clusters[s["cid"]]["parent_cluster_id"] is not None
            and s["coburst_kids"] >= 2
            and s["synergy"] >= 1.35
            and s["burst"] >= 0.12
        )
    ]
    pool.sort(key=lambda s: (-s["score"], s["cid"]))

    units: list[dict[str, Any]] = []
    blocked: set[str] = set()
    for s in pool:
        cid = s["cid"]
        if cid in blocked:
            continue
        units.append(s)
        blocked.add(cid)
        blocked.update(ancestors(cid))
        blocked.update(descendants(cid))

    n_u = len(units)
    if cold_start:
        strong_n = min(n_u, max(20, min(40, round(n_u * 0.20))))
        mid_n = min(n_u - strong_n, max(24, min(60, round(n_u * 0.30))))
    else:
        strong_n = min(n_u, max(14, min(28, round(n_u * 0.14))))
        mid_n = min(n_u - strong_n, max(16, min(32, round(n_u * 0.16))))
    unit_tier: dict[str, str] = {}
    for idx, u in enumerate(units):
        if idx < strong_n:
            unit_tier[u["cid"]] = "strong"
        elif idx < strong_n + mid_n or u["fresh"] > 0:
            unit_tier[u["cid"]] = "mid"
        else:
            unit_tier[u["cid"]] = "cold"

    all_visible_cards = [c for cards in direct_cards.values() for c in cards]
    years = {
        ld[:4]
        for c in all_visible_cards
        for ld in (_local_date(c.get("timestamp")),)
        if len(ld) >= 4 and ld != "—"
    }
    multi_year = len(years) > 1
    all_months = sorted(
        {
            ld[:7]
            for c in all_visible_cards
            for ld in (_local_date(c.get("timestamp")),)
            if len(ld) >= 7 and ld != "—"
        }
    )
    span_str = f"{all_months[0]}..{all_months[-1]}" if all_months else "—"

    def _xml_attr(val: str) -> str:
        return (
            val.replace("&", "&amp;")
            .replace('"', "&quot;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    def _format_hist(cards: list[dict[str, Any]]) -> str:
        counts: Counter[str] = Counter()
        for c in cards:
            ld = _local_date(c.get("timestamp"))
            if len(ld) >= 7 and ld != "—":
                counts[ld[:7]] += 1
        if not counts:
            return ""
        return ",".join(
            f"{ym[2:] if multi_year else ym[5:]}:{counts[ym]}"
            for ym in sorted(counts)
        )

    def _node_attrs(
        cid: str, *, merged: int | None = None, show_own: bool = False
    ) -> str:
        st = stats[cid]
        cards = sub_cards[cid]
        parts = [f'id="{_xml_attr(cid)}"', f'n="{st["n"]}"']
        if show_own and not viewer.all_rooms:
            own_cnt = sum(1 for c in cards if viewer.includes(c.get("room") or ""))
            if own_cnt < st["n"]:
                parts.append(f'own="{own_cnt}/{st["n"]}"')
        hist = _format_hist(cards)
        if hist:
            parts.append(f'hist="{hist}"')
        if st["fresh"]:
            parts.append(f'new="{st["fresh"]}"')
        if st["reads"] and st["latest_read_age"] <= 30.0:
            parts.append(f'r="{st["reads"]}"')
        if merged is not None:
            parts.append(f'merged="{merged}"')
        parts.append(f'tags="{_xml_attr(cluster_tags(cid, 4))}"')
        return " ".join(parts)

    def _cold_line(cold_ids: list[str], indent: str) -> str:
        cold_cards = sum(stats[c]["n"] for c in cold_ids)
        parts = [
            f"{c}({_format_hist(sub_cards[c]) or stats[c]['d1']}){cluster_tags(c, 2)}"
            for c in cold_ids[:8]
        ]
        if len(cold_ids) > 8:
            parts.append(f"+{len(cold_ids) - 8} more")
        return f'{indent}<cold n="{cold_cards}" items="{_xml_attr("; ".join(parts))}"/>'

    def short_date(ts: str | None) -> str:
        d = _local_date(ts)
        return "" if d == "—" else d[5:]

    def fmt_leaf_crisp(cid: str, indent: str) -> list[str]:
        cards = sub_cards[cid]
        latest_id = cards[-1]["card_id"]
        key_cards = [c for c in cards if effective_is_key(c)]
        keep_keys = {
            c["card_id"]
            for c in sorted(
                key_cards,
                key=lambda x: (
                    x["salience"] if x["salience"] is not None else 0.0,
                    x.get("timestamp") or "",
                ),
                reverse=True,
            )[:4]
        }
        out = [f"{indent}<leaf {_node_attrs(cid, show_own=True)}>"]
        for c in cards:
            cid_c = c["card_id"]
            is_fresh = is_fresh_card(c)
            show = (
                len(cards) <= 3
                or cid_c in keep_keys
                or cid_c == latest_id
                or is_fresh
                or c["salience"] is None
            )
            if not show:
                continue
            d = short_date(c.get("timestamp"))
            mark = "★" if effective_is_key(c) else ("✦" if is_fresh else "·")
            dstr = f"{d} " if d else ""
            rstr = f"[{c['room']}] " if c.get("room") else ""
            out.append(f"{indent}  {mark} {dstr}{rstr}{c['headline']} ({cid_c})")
        out.append(f"{indent}</leaf>")
        return out

    def _recency_key(cid: str) -> tuple[str, float, str]:
        d1 = stats[cid]["d1"]
        return (d1 if d1 != "—" else "", stats[cid]["score"], cid)

    def fmt_unit_block(cid: str, tier: str, indent: str) -> list[str]:
        st = stats[cid]
        cards = sub_cards[cid]
        dist_age = (
            min(st["peak_age"], 10.0)
            if (st["fresh"] >= 2 or st["latest_read_age"] <= 7.0)
            else st["peak_age"]
        )

        desc_leaves = [
            d for d in descendants(cid) if d in stats and stats[d]["is_leaf"]
        ]
        desc_leaves.sort(key=lambda d: (-stats[d]["score"], d))

        if tier == "strong" and not st["is_leaf"] and (
            st["peak_age"] <= 21.0 or st["fresh"] >= 2
        ):
            def leaf_zoom_key(d: str) -> tuple[bool, float, str]:
                ls = stats[d]
                is_recent = (
                    ls["fresh"] > 0
                    or ls["latest_age"] <= 14.0
                    or ls["latest_read_age"] <= 14.0
                )
                return (not is_recent, -ls["score"], d)

            substantive = [
                d for d in desc_leaves
                if stats[d]["n"] >= 4 or stats[d]["fresh"] > 0 or stats[d]["keys"] > 0
            ]
            pool_leaves = substantive or desc_leaves
            zoom_candidates = sorted(pool_leaves, key=leaf_zoom_key)
            fresh_leaves = [d for d in zoom_candidates if stats[d]["fresh"] > 0]
            hot_leaves = list(dict.fromkeys([*fresh_leaves, *zoom_candidates[:4]]))
            hot_leaves.sort(key=_recency_key, reverse=True)
            hot_set = set(hot_leaves)
            quiet_leaves = [d for d in desc_leaves if d not in hot_set]
            out = [f"{indent}<group {_node_attrs(cid)}>"]
            for dl in hot_leaves:
                out.extend(fmt_leaf_crisp(dl, indent + "  "))
            if quiet_leaves:
                out.append(_cold_line(quiet_leaves, indent + "  "))
            out.append(f"{indent}</group>")
            return out

        if (
            tier == "strong"
            and st["is_leaf"]
            and dist_age <= 21.0
            and (st["n"] >= 4 or st["fresh"] > 0 or st["keys"] > 0)
        ):
            return fmt_leaf_crisp(cid, indent)

        if tier == "strong":
            max_keys = 2 if dist_age <= 60.0 else 1
            show_latest = (
                dist_age <= 60.0 or st["fresh"] > 0 or st["latest_age"] <= 7.0
            )
        else:
            max_keys = 1
            show_latest = dist_age <= 21.0 or st["fresh"] > 0

        merged_cnt = len(desc_leaves) if not st["is_leaf"] else None
        out = [f"{indent}<leaf {_node_attrs(cid, merged=merged_cnt, show_own=True)}>"]

        key_cands = [c for c in cards if effective_is_key(c)] or list(cards)

        def anchor_rank(c: dict[str, Any]) -> float:
            sal = float(c["salience"]) if c["salience"] is not None else 0.0
            near_peak = math.exp(
                -abs(age_days(c.get("timestamp")) - st["peak_age"]) / 21.0
            )
            return sal + 1.2 * near_peak

        key_cands.sort(key=anchor_rank, reverse=True)
        picked_anchors: list[dict[str, Any]] = []
        used_subleaves: set[str] = set()
        for c in key_cands:
            if len(picked_anchors) >= max_keys:
                break
            if (
                not st["is_leaf"]
                and c["cluster_id"] in used_subleaves
                and len(key_cands) > max_keys
            ):
                continue
            picked_anchors.append(c)
            used_subleaves.add(c["cluster_id"])
        for c in key_cands:
            if len(picked_anchors) >= max_keys:
                break
            if c not in picked_anchors:
                picked_anchors.append(c)
        picked_anchors.sort(
            key=lambda c: ((c.get("timestamp") or ""), c["card_id"])
        )

        anchor_ids = {c["card_id"] for c in picked_anchors}
        latest = cards[-1]
        show_latest_card = show_latest and latest["card_id"] not in anchor_ids
        latest_id = latest["card_id"] if show_latest_card else None

        display_cards: list[dict[str, Any]] = list(picked_anchors)
        seen_display = set(anchor_ids)
        if show_latest_card:
            display_cards.append(latest)
            seen_display.add(latest["card_id"])
        for c in cards:
            if c["card_id"] not in seen_display and is_fresh_card(c):
                display_cards.append(c)
                seen_display.add(c["card_id"])
        display_cards.sort(
            key=lambda c: ((c.get("timestamp") or ""), c["card_id"])
        )

        for c in display_cards:
            cid_c = c["card_id"]
            rstr = f"[{c['room']}] " if c.get("room") else ""
            if cid_c in anchor_ids:
                ld = _local_date(c.get("timestamp"))
                if ld == "—":
                    dstr = ""
                elif dist_age > 60.0:
                    dstr = f"{ld[:7]} "
                else:
                    dstr = f"{ld[5:]} "
                out.append(f"{indent}  ★ {dstr}{rstr}{c['headline']} ({cid_c})")
            else:
                ld = short_date(c.get("timestamp"))
                dstr = f"{ld} " if ld else ""
                mark = "→" if cid_c == latest_id else "✦"
                out.append(f"{indent}  {mark} {dstr}{rstr}{c['headline']} ({cid_c})")

        if not st["is_leaf"] and (
            (tier == "strong" and len(desc_leaves) >= 4) or dist_age > 60.0
        ):
            sub_items = [
                f"{d}({_format_hist(sub_cards[d])}){cluster_tags(d, 2)}"
                for d in desc_leaves[:5]
            ]
            if len(desc_leaves) > 5:
                sub_items.append(f"+{len(desc_leaves) - 5} more")
            out.append(f"{indent}  sub: {'; '.join(sub_items)}")

        out.append(f"{indent}</leaf>")
        return out

    active_unit_ids = {cid for cid, t in unit_tier.items() if t != "cold"}
    has_active_cache: dict[str, bool] = {}

    def has_active(cid: str) -> bool:
        if cid in has_active_cache:
            return has_active_cache[cid]
        res = (cid in active_unit_ids) or any(
            has_active(ch) for ch in children.get(cid, ()) if ch in stats
        )
        has_active_cache[cid] = res
        return res

    seen_fresh_ids = {
        c["card_id"]
        for cards in sub_cards.values()
        for c in cards
        if is_fresh_card(c)
    }
    total_fresh = len(seen_fresh_ids)

    root_attrs = [
        f'night="{_xml_attr(night)}"',
        f'view="{_xml_attr(viewer.label())}"',
        f'span="{_xml_attr(span_str)}"',
    ]
    if fresh_baseline:
        root_attrs.append(f'since="{_xml_attr(fresh_baseline)}"')
        root_attrs.append(f'since_new="{total_fresh}"')
    else:
        root_attrs.append(f'new="{total_fresh}"')
    lines = [f'<memory_tree {" ".join(root_attrs)}>']

    # 近期被 recall 查看较多的可见卡
    recent_reads: list[tuple[int, str, str, str]] = []
    seen_cards_all = {
        c["card_id"]: (c.get("room") or "", c["headline"])
        for cards in sub_cards.values()
        for c in cards
    }
    for card_id, (room_name, headline) in seen_cards_all.items():
        ev_list = acc_by_card.get(card_id, ())
        recent_n = sum(1 for ats, _ in ev_list if age_days(ats) <= 14.0)
        if recent_n > 0:
            recent_reads.append((recent_n, card_id, room_name, headline))
    if recent_reads:
        recent_reads.sort(key=lambda t: (-t[0], t[1]))
        lines.append("  <recalled>")
        for n, cid, rm, hl in recent_reads[:5]:
            rpart = f"[{rm}] " if rm else ""
            lines.append(f"    {cid} r={n} {rpart}{hl}")
        lines.append("  </recalled>")

    def walk(cid: str, depth: int) -> None:
        if cid not in stats:
            return
        indent = "  " * (depth + 1)
        if cid in unit_tier:
            t = unit_tier[cid]
            if t != "cold":
                lines.extend(fmt_unit_block(cid, t, indent))
            return

        ch_list = [ch for ch in children.get(cid, ()) if ch in stats]
        active_ch = [ch for ch in ch_list if has_active(ch)]
        cold_ch = [ch for ch in ch_list if not has_active(ch)]

        # 跳过只有单一活跃子枝、且无冷枝的冗余中间壳
        if depth > 0 and len(active_ch) == 1 and not cold_ch:
            walk(active_ch[0], depth)
            return

        if depth > 0 and not has_active(cid):
            return

        tag_name = "topic" if depth == 0 else "group"
        lines.append(f"{indent}<{tag_name} {_node_attrs(cid)}>")

        active_ch.sort(key=_recency_key, reverse=True)
        for ch in active_ch:
            walk(ch, depth + 1)
        if cold_ch:
            cold_ch.sort(key=lambda ch: (-stats[ch]["score"], ch))
            lines.append(_cold_line(cold_ch, indent + "  "))

        lines.append(f"{indent}</{tag_name}>")

    roots = [r for r in children.get(None, ()) if r in stats]
    roots.sort(key=lambda r: (-stats[r]["score"], r))
    for r in roots:
        walk(r, 0)

    lines.append("</memory_tree>")
    return "\n".join(lines) + "\n"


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
