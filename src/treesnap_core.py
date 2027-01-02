"""Pure multiscale tree scoring, co-burst cutting, and XML rendering (PURE_CORE).

Zero database, policy, config, network, or filesystem I/O. All viewer permissions
and timezone settings are passed in as explicit parameters or predicates.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from collections import Counter
from collections.abc import Callable
from typing import Any


def parse_utc(ts: str | None) -> dt.datetime | None:
    """Parse an ISO timestamp string into an aware UTC datetime, or None."""
    if not ts:
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def local_date(ts: str | None, tz: dt.tzinfo) -> str:
    """ISO timestamp -> local YYYY-MM-DD date string; returns '—' when missing."""
    if not ts:
        return "—"
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts[:10]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(tz).strftime("%Y-%m-%d")


def fresh_cutoff(prev: str, tz: dt.tzinfo) -> str:
    """Fresh boundary: next local midnight after ``prev`` night, as UTC ISO."""
    boundary = dt.datetime.strptime(prev, "%Y-%m-%d").replace(tzinfo=tz) + dt.timedelta(days=1)
    return boundary.astimezone(dt.UTC).isoformat()


def clean_summary_tags(summary: str, topn: int) -> str:
    """Strip ``(count)`` suffixes from a cluster summary and keep top-N slash-joined tags."""
    parts = [re.sub(r"\(\d+\)", "", w).strip() for w in (summary or "").split()]
    cleaned = [p for p in parts if p][:topn]
    return "/".join(cleaned) or "(无标签)"


def xml_attr(val: str) -> str:
    """Escape XML attribute special characters."""
    return (
        val.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def format_hist(
    cards: list[dict[str, Any]],
    *,
    tz: dt.tzinfo,
    multi_year: bool,
) -> str:
    """Format monthly card counts as compact ``MM:N`` or ``YY-MM:N`` CSV."""
    counts: Counter[str] = Counter()
    for c in cards:
        ld = local_date(c.get("timestamp"), tz)
        if len(ld) >= 7 and ld != "—":
            counts[ld[:7]] += 1
    if not counts:
        return ""
    return ",".join(
        f"{ym[2:] if multi_year else ym[5:]}:{counts[ym]}"
        for ym in sorted(counts)
    )


def compute_subtree_cards(
    clusters: dict[str, dict[str, Any]],
    children: dict[str | None, list[str]],
    direct_cards: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Collect deduplicated chronological cards for every cluster subtree."""
    sub_cards: dict[str, list[dict[str, Any]]] = {}

    def _collect(cid: str) -> list[dict[str, Any]]:
        if cid in sub_cards:
            return sub_cards[cid]
        seen: dict[str, dict[str, Any]] = {}
        for c in direct_cards.get(cid, []):
            seen[c["card_id"]] = c
        for ch in children.get(cid, []):
            for c in _collect(ch):
                seen[c["card_id"]] = c
        ordered = sorted(
            seen.values(), key=lambda x: ((x.get("timestamp") or ""), x["card_id"])
        )
        sub_cards[cid] = ordered
        return ordered

    for cid in clusters:
        _collect(cid)
    return sub_cards


def render_memory_tree(
    *,
    night: str,
    viewer_label: str,
    viewer_all_rooms: bool,
    clusters: dict[str, dict[str, Any]],
    children: dict[str | None, list[str]],
    direct_cards: dict[str, list[dict[str, Any]]],
    card_entities: dict[str, list[str]],
    acc_by_card: dict[str, list[tuple[str, str]]],
    fresh_baseline: str | None,
    baseline_card_ids: set[str] | None,
    since_cutoff: str,
    now_utc: dt.datetime,
    tz: dt.tzinfo,
    cold_start: bool,
    is_key_fn: Callable[[dict[str, Any]], bool],
    is_own_room_fn: Callable[[str], bool],
    is_own_viewer_fn: Callable[[str], bool],
) -> str:
    """Render the multiscale ``<memory_tree>`` XML snapshot from pre-loaded data."""
    def is_fresh_card(c: dict[str, Any]) -> bool:
        if baseline_card_ids is not None:
            return c["card_id"] not in baseline_card_ids
        return (c.get("timestamp") or "") >= since_cutoff

    def age_days(ts: str | None) -> float:
        parsed = parse_utc(ts)
        if parsed is None:
            return 180.0
        return max(0.0, (now_utc - parsed).total_seconds() / 86400.0)

    sub_cards = compute_subtree_cards(clusters, children, direct_cards)

    def cluster_tags(cid: str, topn: int = 4) -> str:
        cards = sub_cards.get(cid, [])
        counts: Counter[str] = Counter()
        for c in cards:
            for ent in card_entities.get(c["card_id"], ()):
                counts[ent] += 1
        if counts:
            top_ents = [ent for ent, _ in counts.most_common(topn)]
            return "/".join(top_ents)
        return clean_summary_tags(clusters[cid]["summary"], topn)

    def card_weight(c: dict[str, Any]) -> float:
        sal_w = 1.5 if is_key_fn(c) else (1.0 if c["salience"] is None else 0.7)
        room_w = 1.0 if (viewer_all_rooms or is_own_room_fn(c["room"])) else 0.4
        return sal_w * room_w

    def score_node(cid: str) -> dict[str, Any] | None:
        cards = sub_cards.get(cid, [])
        if not cards:
            return None
        ages = [age_days(c.get("timestamp")) for c in cards]
        ws = [card_weight(c) for c in cards]
        key_cnt = sum(1 for c in cards if is_key_fn(c))
        fresh_cnt = sum(1 for c in cards if is_fresh_card(c))

        best_peak = 0.0
        best_peak_age = ages[-1]
        best_peak_date = local_date(cards[-1].get("timestamp"), tz)
        for i, ai in enumerate(ages):
            dens = sum(
                ws[j] * math.exp(-abs(ai - ages[j]) / 7.0)
                for j in range(len(ages))
            )
            if dens > best_peak:
                best_peak = dens
                best_peak_age = ai
                best_peak_date = local_date(cards[i].get("timestamp"), tz)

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
                        viewer_all_rooms
                        or acc_viewer == "*"
                        or is_own_viewer_fn(acc_viewer)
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
            local_date(c.get("timestamp"), tz) for c in cards if c.get("timestamp")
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

    # 预计算全局年份范围与节点属性/冷枝渲染辅助
    all_visible_cards = [c for cards in direct_cards.values() for c in cards]
    years = {
        ld[:4]
        for c in all_visible_cards
        for ld in (local_date(c.get("timestamp"), tz),)
        if len(ld) >= 4 and ld != "—"
    }
    multi_year = len(years) > 1
    all_months = sorted(
        {
            ld[:7]
            for c in all_visible_cards
            for ld in (local_date(c.get("timestamp"), tz),)
            if len(ld) >= 7 and ld != "—"
        }
    )
    span_str = f"{all_months[0]}..{all_months[-1]}" if all_months else "—"

    def _node_attrs(
        cid: str, *, merged: int | None = None, show_own: bool = False
    ) -> str:
        st = stats[cid]
        cards = sub_cards[cid]
        parts = [f'id="{xml_attr(cid)}"', f'n="{st["n"]}"']
        if show_own and not viewer_all_rooms:
            own_cnt = sum(1 for c in cards if is_own_room_fn(c.get("room") or ""))
            if own_cnt < st["n"]:
                parts.append(f'own="{own_cnt}/{st["n"]}"')
        hist = format_hist(cards, tz=tz, multi_year=multi_year)
        if hist:
            parts.append(f'hist="{hist}"')
        if st["fresh"]:
            parts.append(f'new="{st["fresh"]}"')
        if st["reads"] and st["latest_read_age"] <= 30.0:
            parts.append(f'r="{st["reads"]}"')
        if merged is not None:
            parts.append(f'merged="{merged}"')
        parts.append(f'tags="{xml_attr(cluster_tags(cid, 4))}"')
        return " ".join(parts)

    def _cold_line(cold_ids: list[str], indent: str) -> str:
        cold_cards = sum(stats[c]["n"] for c in cold_ids)
        parts = [
            f"{c}({format_hist(sub_cards[c], tz=tz, multi_year=multi_year) or stats[c]['d1']}){cluster_tags(c, 2)}"
            for c in cold_ids[:8]
        ]
        if len(cold_ids) > 8:
            parts.append(f"+{len(cold_ids) - 8} more")
        return f'{indent}<cold n="{cold_cards}" items="{xml_attr("; ".join(parts))}"/>'

    seen_fresh_ids = {
        c["card_id"]
        for cards in sub_cards.values()
        for c in cards
        if is_fresh_card(c)
    }
    total_fresh = len(seen_fresh_ids)

    root_attrs = [
        f'night="{xml_attr(night)}"',
        f'view="{xml_attr(viewer_label)}"',
        f'span="{xml_attr(span_str)}"',
    ]
    if cold_start:
        root_attrs.append('mode="cold-start"')
    if fresh_baseline:
        root_attrs.append(f'since="{xml_attr(fresh_baseline)}"')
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

    if cold_start:
        # 冷启动：关闭时间衰减、共爆合并与比例截断，按原树展示全部含 is_key/未打分卡的叶子
        cold_display_by_leaf: dict[str, list[dict[str, Any]]] = {
            cid: [
                c
                for c in sub_cards[cid]
                if is_key_fn(c) or c["salience"] is None
            ]
            for cid, st in stats.items()
            if st["is_leaf"]
        }
        active_leaf_ids = {
            cid for cid, cards in cold_display_by_leaf.items() if cards
        }
        has_active_cold_cache: dict[str, bool] = {}

        def has_active_cold(cid: str) -> bool:
            if cid in has_active_cold_cache:
                return has_active_cold_cache[cid]
            res = (cid in active_leaf_ids) or any(
                has_active_cold(ch) for ch in children.get(cid, ()) if ch in stats
            )
            has_active_cold_cache[cid] = res
            return res

        def fmt_leaf_cold_start(cid: str, indent: str) -> list[str]:
            out = [f"{indent}<leaf {_node_attrs(cid, show_own=True)}>"]
            for c in cold_display_by_leaf[cid]:
                ld = local_date(c.get("timestamp"), tz)
                if ld == "—":
                    dstr = ""
                elif multi_year:
                    dstr = f"{ld[2:]} "
                else:
                    dstr = f"{ld[5:]} "
                mark = "★" if is_key_fn(c) else "·"
                rstr = f"[{c['room']}] " if c.get("room") else ""
                out.append(f"{indent}  {mark} {dstr}{rstr}{c['headline']} ({c['card_id']})")
            out.append(f"{indent}</leaf>")
            return out

        def walk_cold(cid: str, depth: int) -> None:
            if cid not in stats:
                return
            indent = "  " * (depth + 1)
            if stats[cid]["is_leaf"]:
                if cid in active_leaf_ids:
                    lines.extend(fmt_leaf_cold_start(cid, indent))
                return

            ch_list = [ch for ch in children.get(cid, ()) if ch in stats]
            active_ch = [ch for ch in ch_list if has_active_cold(ch)]
            cold_ch = [ch for ch in ch_list if not has_active_cold(ch)]

            if depth > 0 and len(active_ch) == 1 and not cold_ch:
                walk_cold(active_ch[0], depth)
                return

            if depth > 0 and not has_active_cold(cid):
                return

            tag_name = "topic" if depth == 0 else "group"
            lines.append(f"{indent}<{tag_name} {_node_attrs(cid)}>")
            active_ch.sort(key=lambda ch: (-stats[ch]["score"], ch))
            for ch in active_ch:
                walk_cold(ch, depth + 1)
            if cold_ch:
                cold_ch.sort(key=lambda ch: (-stats[ch]["score"], ch))
                lines.append(_cold_line(cold_ch, indent + "  "))
            lines.append(f"{indent}</{tag_name}>")

        roots = [r for r in children.get(None, ()) if r in stats]
        roots.sort(key=lambda r: (-stats[r]["score"], r))
        for r in roots:
            walk_cold(r, 0)

        lines.append("</memory_tree>")
        return "\n".join(lines) + "\n"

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

    def short_date(ts: str | None) -> str:
        d = local_date(ts, tz)
        return "" if d == "—" else d[5:]

    def fmt_leaf_crisp(cid: str, indent: str) -> list[str]:
        cards = sub_cards[cid]
        latest_id = cards[-1]["card_id"]
        key_cards = [c for c in cards if is_key_fn(c)]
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
            mark = "★" if is_key_fn(c) else ("✦" if is_fresh else "·")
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

        key_cands = [c for c in cards if is_key_fn(c)] or list(cards)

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
                ld = local_date(c.get("timestamp"), tz)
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
                f"{d}({format_hist(sub_cards[d], tz=tz, multi_year=multi_year)}){cluster_tags(d, 2)}"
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
