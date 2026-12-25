"""Platter recall, cold-card sampling, and cluster navigation."""
from __future__ import annotations

import datetime as dt
import random
import sqlite3
from collections.abc import Collection, Sequence
from typing import Any

import policy
from policy import Field, View
from timefmt import format_local_timestamp

from .cards import (
    _cluster_lineage,
    _cluster_summaries,
    _community_agg,
    _effective_is_key,
    _is_hidden_private_key,
    _load_card_details,
    _load_salience,
    _primary_clusters_for_cards,
    _subtree_ids,
    communities,
    history_search,
)
from .access import _require_view
from .search import resolve_tag_terms, search_resilient
from .types import CardHit, Community, SearchDiagnostics, _time_filters

TIER1_SALIENCE = 0.0
TIER2_SALIENCE = -1.5
SHORT_LINE_NO_FOLD = 3


def _fetch_scoped_cards_chrono(
    conn: sqlite3.Connection,
    view: View,
    *,
    cluster_ids: Collection[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    rooms: Collection[str] | None = None,
    limit: int | None = None,
) -> list[CardHit]:
    """Fetch R1-visible cards matching optional cluster/time/room filters in chronological order."""
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(rooms, "c")
    t_clauses, t_params = _time_filters(since, until, "c")
    clauses = [vis_sql, rm_sql, *t_clauses]
    params: list[Any] = [*vis_params, *rm_params, *t_params]

    if cluster_ids is not None:
        cids = sorted(set(cluster_ids))
        if not cids:
            return []
        ph = ",".join("?" for _ in cids)
        clauses.append(
            f"EXISTS (SELECT 1 FROM cluster_members cmf WHERE cmf.card_id = c.card_id AND cmf.role = 'primary' AND cmf.cluster_id IN ({ph}))"
        )
        params.extend(cids)

    limit_sql = ""
    order_dir = "ASC"
    if limit is not None:
        limit_sql = " LIMIT ?"
        order_dir = "DESC"
        params.append(limit)

    rows = conn.execute(
        f"""
        SELECT c.card_id, c.timestamp, c.headline, c.room
        FROM cards c
        WHERE {' AND '.join(clauses)}
        ORDER BY c.timestamp {order_dir}, c.card_id {order_dir}
        {limit_sql}
        """,
        params,
    ).fetchall()
    hits = [CardHit(r["card_id"], r["timestamp"], r["headline"], r["room"]) for r in rows]
    if limit is not None:
        hits.reverse()
    return hits


def _build_platter_timeline(
    cards_chrono: Sequence[CardHit],
    *,
    view: View,
    hit_map: dict[str, CardHit],
    salience_map: dict[str, tuple[float, bool, int | None, str]],
    expanded_ids: set[str],
    select: str,
    strong_hit_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Build 3-tier chronological platter timeline with collapsed consecutive Tier 3 gaps."""
    if not cards_chrono:
        return []
    latest_id = cards_chrono[-1].card_id
    short_line = len(cards_chrono) <= SHORT_LINE_NO_FOLD
    unfold_hits = strong_hit_ids if strong_hit_ids is not None else set(hit_map)

    timeline_items: list[dict[str, Any]] = []
    fold_count = 0
    fold_start = ""
    fold_end = ""

    def _flush_fold() -> None:
        nonlocal fold_count, fold_start, fold_end
        if fold_count > 0:
            timeline_items.append(
                {
                    "folded": fold_count,
                    "date_range": [fold_start, fold_end],
                }
            )
            fold_count = 0
            fold_start = ""
            fold_end = ""

    for c in cards_chrono:
        cid = c.card_id
        sal_info = salience_map.get(cid)
        sal = sal_info[0] if sal_info is not None else None
        is_key = _effective_is_key(view, c.room, sal_info)
        hidden_priv_key = _is_hidden_private_key(view, c.room, sal_info)
        hit = hit_map.get(cid)
        is_hit = hit is not None

        if cid in expanded_ids:
            tier = "body"
        elif (
            select == "full"
            or short_line
            or cid in unfold_hits
            or is_key
            or cid == latest_id
            or sal is None
            or (not hidden_priv_key and sal >= TIER2_SALIENCE)
        ):
            tier = "headline"
        else:
            tier = "folded"

        if tier == "folded":
            d = (c.local_time or "")[:10]
            if fold_count == 0:
                fold_start = d
            fold_end = d
            fold_count += 1
            continue

        _flush_fold()
        timeline_items.append(
            {
                "card_id": cid,
                "timestamp": c.timestamp,
                "local_time": c.local_time,
                "room": c.room,
                "headline": c.headline,
                "tier": tier,
                "is_key": is_key,
                "salience": round(sal, 2) if sal is not None else None,
                "matched": is_hit,
                "why": hit.why if hit is not None else "",
            }
        )

    _flush_fold()
    return timeline_items


def _pack_line_dict(
    cluster_id: str | None,
    summary: str,
    path: list[dict[str, Any]],
    cards_chrono: Sequence[CardHit],
    *,
    view: View,
    hit_map: dict[str, CardHit],
    salience_map: dict[str, tuple[float, bool, int | None, str]],
    expanded_ids: set[str],
    select: str,
    cluster_total_cards: int | None = None,
    strong_hit_ids: set[str] | None = None,
) -> dict[str, Any]:
    dates = [c.local_time[:10] for c in cards_chrono if c.local_time]
    return {
        "cluster_id": cluster_id,
        "summary": summary,
        "path": path,
        "window_cards": len(cards_chrono),
        "total_cards": cluster_total_cards if cluster_total_cards is not None else len(cards_chrono),
        "hit_count": sum(1 for c in cards_chrono if c.card_id in hit_map),
        "key_count": sum(
            1 for c in cards_chrono if _effective_is_key(view, c.room, salience_map.get(c.card_id))
        ),
        "date_range": [dates[0], dates[-1]] if dates else ["", ""],
        "timeline": _build_platter_timeline(
            cards_chrono,
            view=view,
            hit_map=hit_map,
            salience_map=salience_map,
            expanded_ids=expanded_ids,
            select=select,
            strong_hit_ids=strong_hit_ids,
        ),
    }


def _sample_platter(
    conn: sqlite3.Connection,
    view: View,
    *,
    since: str | None,
    until: str | None,
    rooms: Collection[str] | None,
    cluster_subtree: set[str] | None,
    tag_terms: Collection[str] | None = None,
    sample_count: int,
    expand: int,
    seed: int | None,
    include_raw: bool = False,
) -> dict[str, Any]:
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(rooms, "c")
    t_clauses, t_params = _time_filters(since, until, "c")
    clauses = [vis_sql, rm_sql, *t_clauses]
    params: list[Any] = [*vis_params, *rm_params, *t_params]

    if cluster_subtree is not None:
        if not cluster_subtree:
            return {"kind": "sample", "select": "sample", "total_in_scope": 0, "cards": [], "expanded_cards": []}
        ph = ",".join("?" for _ in cluster_subtree)
        clauses.append(
            f"EXISTS (SELECT 1 FROM cluster_members cmf WHERE cmf.card_id = c.card_id AND cmf.role = 'primary' AND cmf.cluster_id IN ({ph}))"
        )
        params.extend(sorted(cluster_subtree))

    if tag_terms is not None:
        t_list = sorted(set(tag_terms))
        if not t_list:
            return {"kind": "sample", "select": "sample", "total_in_scope": 0, "cards": [], "expanded_cards": []}
        tph = ",".join("?" for _ in t_list)
        clauses.append(
            f"EXISTS (SELECT 1 FROM card_tags ctf WHERE ctf.card_id = c.card_id AND ctf.tag IN ({tph}))"
        )
        params.extend(t_list)

    unscoped = since is None and until is None and rooms is None and cluster_subtree is None
    extra_old = " AND c.timestamp < datetime('now', '-7 days')" if unscoped else ""

    base_sql = f"""
        SELECT c.card_id, c.timestamp, c.headline, c.room,
               COALESCE(a.n, 0) AS n_access
        FROM cards c
        LEFT JOIN (
            SELECT card_id, COUNT(*) AS n FROM card_access GROUP BY card_id
        ) a ON a.card_id = c.card_id
        WHERE {' AND '.join(clauses)}{extra_old}
        ORDER BY n_access ASC, c.card_id ASC
    """
    candidates = conn.execute(base_sql, params).fetchall()
    if not candidates and unscoped:
        candidates = conn.execute(
            base_sql.replace(extra_old, ""), params
        ).fetchall()

    cluster_map = _primary_clusters_for_cards(conn, [r["card_id"] for r in candidates])
    rng = random.Random(seed)
    by_access: dict[int, list[sqlite3.Row]] = {}
    for r in candidates:
        by_access.setdefault(int(r["n_access"]), []).append(r)

    chosen: list[sqlite3.Row] = []
    used_clusters: set[str] = set()
    deferred: list[sqlite3.Row] = []
    for ac in sorted(by_access):
        bucket = list(by_access[ac])
        rng.shuffle(bucket)
        for r in bucket:
            cid = r["card_id"]
            cl = cluster_map.get(cid)
            if cl and cl in used_clusters:
                deferred.append(r)
                continue
            if cl:
                used_clusters.add(cl)
            chosen.append(r)
            if len(chosen) >= sample_count:
                break
        if len(chosen) >= sample_count:
            break
    if len(chosen) < sample_count:
        for r in deferred:
            chosen.append(r)
            if len(chosen) >= sample_count:
                break

    chosen_ids = [r["card_id"] for r in chosen]
    salience_map = _load_salience(conn, chosen_ids)
    cl_sums = _cluster_summaries(conn, [cluster_map[cid] for cid in chosen_ids if cid in cluster_map])
    details = (
        _load_card_details(conn, view, chosen_ids[:expand], include_raw=include_raw)
        if expand > 0
        else {}
    )

    cards_out = []
    for r in chosen:
        cid = r["card_id"]
        cl_id = cluster_map.get(cid)
        sal = salience_map.get(cid)
        cards_out.append(
            {
                "card_id": cid,
                "timestamp": r["timestamp"],
                "local_time": format_local_timestamp(r["timestamp"]),
                "room": r["room"],
                "headline": r["headline"],
                "cluster_id": cl_id,
                "cluster_summary": cl_sums.get(cl_id, "") if cl_id else "",
                "is_key": _effective_is_key(view, r["room"], sal),
                "salience": round(sal[0], 2) if sal is not None else None,
                "why": "还没翻过" if r["n_access"] == 0 else f"翻过 {r['n_access']} 次",
            }
        )

    return {
        "kind": "sample",
        "select": "sample",
        "total_in_scope": len(candidates),
        "cards": cards_out,
        "expanded_cards": [details[cid] for cid in chosen_ids[:expand] if cid in details],
    }


def _rank_and_select_branches(
    grouped: dict[str, list[CardHit]],
    strong_ids: set[str],
    diag: SearchDiagnostics,
    *,
    line_budget: int,
    search_mode: str,
    warning: str | None,
) -> tuple[list[str], list[dict[str, Any]], dict[str, float], str | None]:
    """Score hit clusters, pick top winning branches + runner-ups, and emit low-confidence warning."""
    card_weights = (1.0, 0.45, 0.25, 0.15, 0.10)
    cl_score_map: dict[str, float] = {}
    cl_strong_count: dict[str, int] = {}
    for cl, cl_hits in grouped.items():
        sorted_hits = sorted(cl_hits, key=lambda h: h.score, reverse=True)
        topk = sum(w * h.score for w, h in zip(card_weights, sorted_hits))
        cz_bonus = max(0.0, diag.cluster_cz.get(cl, 0.0) - 3.2) * 0.45
        cl_score_map[cl] = topk + cz_bonus
        cl_strong_count[cl] = sum(1 for h in cl_hits if h.card_id in strong_ids)

    ranked_clusters = sorted(
        grouped,
        key=lambda cl: (-cl_score_map[cl], -cl_strong_count[cl], cl),
    )

    selected_cids: list[str] = []
    other_branches: list[dict[str, Any]] = []
    if ranked_clusters:
        top1 = cl_score_map[ranked_clusters[0]]
        min_extra = 2.0 if diag.semantic_count > 0 else 1.2
        selected_cids.append(ranked_clusters[0])
        for cl in ranked_clusters[1:line_budget]:
            if cl_score_map[cl] >= max(min_extra, 0.65 * top1):
                selected_cids.append(cl)
        for cl in ranked_clusters[len(selected_cids) :]:
            if len(other_branches) >= 3:
                break
            if cl_score_map[cl] >= 0.35 * top1:
                best_hit = max(
                    grouped[cl],
                    key=lambda h: (h.score, h.timestamp or "", h.card_id),
                )
                other_branches.append(
                    {
                        "cluster_id": cl,
                        "hit_count": len(grouped[cl]),
                        "top_hit": {
                            "card_id": best_hit.card_id,
                            "timestamp": best_hit.timestamp,
                            "local_time": best_hit.local_time,
                            "room": best_hit.room,
                            "headline": best_hit.headline,
                        },
                    }
                )
        if (
            warning is None
            and search_mode != "term_fallback"
            and diag.semantic_count > 0
            and diag.exact_and_count == 0
            and diag.top_semantic_z < 4.2
            and top1 < 3.5
        ):
            warning = "命中置信度偏低，未直接命中关键词；可换近义词或改按时间范围浏览。"

    return selected_cids, other_branches, cl_score_map, warning


def _allocate_query_expands(
    selected_cids: list[str],
    line_cards: dict[str, list[CardHit]],
    hit_map: dict[str, CardHit],
    strong_ids: set[str],
    salience_map: dict[str, tuple[float, bool, int | None, str]],
    cl_score_map: dict[str, float],
    other_hits: list[CardHit],
    *,
    view: View,
    expand: int,
) -> tuple[list[str], set[str]]:
    """Concentrate expand budget on winning branch(es) by relevance and card salience."""
    expanded_order: list[str] = []
    expanded_set: set[str] = set()

    def _card_priority(c: CardHit) -> tuple[Any, ...]:
        hit = hit_map.get(c.card_id)
        is_strong = c.card_id in strong_ids
        sal_info = salience_map.get(c.card_id)
        is_key = _effective_is_key(view, c.room, sal_info)
        hidden_priv = _is_hidden_private_key(view, c.room, sal_info)
        sal = sal_info[0] if (sal_info is not None and not hidden_priv) else -999.0
        return (
            is_strong and is_key,
            is_strong,
            hit is not None and is_key,
            hit is not None,
            hit.score if hit is not None else -1.0,
            is_key,
            sal,
            c.timestamp or "",
        )

    ranked_per_line = {
        cl: sorted(line_cards[cl], key=_card_priority, reverse=True)
        for cl in selected_cids
    }
    if len(selected_cids) == 1:
        cl = selected_cids[0]
        for c in ranked_per_line[cl]:
            if len(expanded_order) >= expand:
                break
            if c.card_id not in expanded_set:
                expanded_set.add(c.card_id)
                expanded_order.append(c.card_id)
    else:
        for cl in selected_cids:
            if len(expanded_order) >= expand:
                break
            if ranked_per_line[cl]:
                cid = ranked_per_line[cl][0].card_id
                if cid not in expanded_set:
                    expanded_set.add(cid)
                    expanded_order.append(cid)

        remaining_candidates: list[tuple[float, CardHit]] = []
        for cl in selected_cids:
            cl_sc = cl_score_map.get(cl, 0.0)
            for c in ranked_per_line[cl]:
                if c.card_id not in expanded_set and (
                    c.card_id in hit_map or _effective_is_key(view, c.room, salience_map.get(c.card_id))
                ):
                    remaining_candidates.append((cl_sc, c))
        remaining_candidates.sort(
            key=lambda item: (_card_priority(item[1]), item[0]),
            reverse=True,
        )
        for _, c in remaining_candidates:
            if len(expanded_order) >= expand:
                break
            if c.card_id not in expanded_set:
                expanded_set.add(c.card_id)
                expanded_order.append(c.card_id)

    for h in other_hits:
        if len(expanded_order) >= expand:
            break
        if h.card_id not in expanded_set:
            expanded_set.add(h.card_id)
            expanded_order.append(h.card_id)

    return expanded_order, expanded_set


def _recall_query_platter(
    conn: sqlite3.Connection,
    view: View,
    *,
    query: str,
    since: str | None,
    until: str | None,
    cluster_subtree: set[str] | None,
    tag_terms: Collection[str] | None = None,
    rooms: Collection[str] | None,
    mode: str,
    select: str,
    max_lines: int | None,
    expand: int,
    include_raw: bool,
    include_history: bool,
    history_limit: int,
) -> dict[str, Any]:
    line_budget = max_lines if max_lines is not None else 3
    diag = SearchDiagnostics()
    hits, search_mode, warning = search_resilient(
        conn,
        view,
        query,
        mode=mode,
        limit=max(line_budget * 10, 30),
        since=since,
        until=until,
        rooms=rooms,
        diagnostics=diag,
    )
    if mode == "auto" and search_mode != "term_fallback":
        meaningful = [h for h in hits if h.score >= 0.5]
        if meaningful:
            hits = meaningful

    if tag_terms is not None:
        t_list = sorted(set(tag_terms))
        if not t_list:
            hits = []
        elif hits:
            tph = ",".join("?" for _ in t_list)
            cph = ",".join("?" for _ in hits)
            allowed_cids = {
                r["card_id"]
                for r in conn.execute(
                    f"SELECT DISTINCT card_id FROM card_tags WHERE tag IN ({tph}) AND card_id IN ({cph})",
                    [*t_list, *(h.card_id for h in hits)],
                ).fetchall()
            }
            hits = [h for h in hits if h.card_id in allowed_cids]

    cluster_map = _primary_clusters_for_cards(conn, [h.card_id for h in hits])
    if cluster_subtree is not None:
        hits = [h for h in hits if cluster_map.get(h.card_id) in cluster_subtree]

    hit_map = {h.card_id: h for h in hits}
    strong_ids = (
        set(diag.strong_hit_ids)
        if diag.strong_hit_ids
        else {h.card_id for h in hits if h.score >= 2.2 or search_mode == "term_fallback"}
    )

    grouped: dict[str, list[CardHit]] = {}
    for h in hits:
        cl = cluster_map.get(h.card_id)
        if cl:
            grouped.setdefault(cl, []).append(h)

    selected_cids, other_branches, cl_score_map, warning = _rank_and_select_branches(
        grouped,
        strong_ids,
        diag,
        line_budget=line_budget,
        search_mode=search_mode,
        warning=warning,
    )

    selected_set = set(selected_cids)
    runner_up_set = {b["cluster_id"] for b in other_branches}
    other_hits = [
        h
        for h in hits
        if cluster_map.get(h.card_id) not in selected_set
        and cluster_map.get(h.card_id) not in runner_up_set
    ][:3]

    line_cards: dict[str, list[CardHit]] = {}
    all_card_ids: set[str] = {h.card_id for h in other_hits}
    for cl in selected_cids:
        chrono = _fetch_scoped_cards_chrono(
            conn,
            view,
            cluster_ids=[cl],
            since=since,
            until=until,
            rooms=rooms,
        )
        seen_c = {c.card_id for c in chrono}
        for h in grouped[cl]:
            if h.card_id not in seen_c:
                chrono.append(h)
        chrono.sort(key=lambda c: (c.timestamp or "", c.card_id))
        line_cards[cl] = chrono
        all_card_ids.update(c.card_id for c in chrono)

    salience_map = _load_salience(conn, sorted(all_card_ids))
    branch_cids = selected_cids + [b["cluster_id"] for b in other_branches]
    cl_sums = _cluster_summaries(conn, branch_cids)
    for b in other_branches:
        b["summary"] = cl_sums.get(b["cluster_id"], "")

    expanded_order, expanded_set = _allocate_query_expands(
        selected_cids,
        line_cards,
        hit_map,
        strong_ids,
        salience_map,
        cl_score_map,
        other_hits,
        view=view,
        expand=expand,
    )
    details = _load_card_details(conn, view, expanded_order, include_raw=include_raw)
    lines_out = [
        _pack_line_dict(
            cl,
            cl_sums.get(cl, ""),
            _cluster_lineage(conn, cl),
            line_cards[cl],
            view=view,
            hit_map=hit_map,
            salience_map=salience_map,
            expanded_ids=expanded_set,
            select=select,
            strong_hit_ids=strong_ids,
        )
        for cl in selected_cids
    ]
    result: dict[str, Any] = {
        "kind": "query",
        "query": query,
        "mode": mode,
        "search_mode": search_mode,
        "select": select,
        "warning": warning,
        "total_hits": len(hits),
        "lines": lines_out,
        "other_branches": other_branches,
        "other_hits": [
            {
                "card_id": h.card_id,
                "timestamp": h.timestamp,
                "local_time": h.local_time,
                "room": h.room,
                "headline": h.headline,
                "why": h.why,
                "is_key": _effective_is_key(view, h.room, salience_map.get(h.card_id)),
                "salience": (
                    round(salience_map[h.card_id][0], 2)
                    if h.card_id in salience_map
                    else None
                ),
            }
            for h in other_hits
        ],
        "expanded_cards": [details[cid] for cid in expanded_order if cid in details],
    }
    if include_history:
        result["history"] = history_search(
            conn, view, query, limit=history_limit, rooms=rooms
        )
    return result


def _allocate_browse_expands(
    selected_branches: Sequence[str | None],
    by_branch: dict[str | None, list[CardHit]],
    salience_map: dict[str, tuple[float, bool, int | None, str]],
    *,
    view: View,
    expand: int,
) -> tuple[list[str], set[str]]:
    """Horizontal expand priority: 1 highest-salience key card per top branch, then fallback."""
    expanded_order: list[str] = []
    expanded_set: set[str] = set()
    for cl in selected_branches:
        if len(expanded_order) >= expand:
            break
        key_cands = [
            c for c in by_branch[cl]
            if _effective_is_key(view, c.room, salience_map.get(c.card_id))
        ]
        if key_cands:
            best = max(
                key_cands,
                key=lambda c: (salience_map[c.card_id][0], c.timestamp or ""),
            )
            expanded_set.add(best.card_id)
            expanded_order.append(best.card_id)
    if len(expanded_order) < expand:
        for cl in selected_branches:
            if len(expanded_order) >= expand:
                break
            if any(c.card_id in expanded_set for c in by_branch[cl]):
                continue
            best = max(
                by_branch[cl],
                key=lambda c: (
                    (
                        salience_map[c.card_id][0]
                        if c.card_id in salience_map
                        and not _is_hidden_private_key(view, c.room, salience_map[c.card_id])
                        else -999.0
                    ),
                    c.timestamp or "",
                ),
            )
            expanded_set.add(best.card_id)
            expanded_order.append(best.card_id)
    return expanded_order, expanded_set


def _query_cluster_full_sizes(
    conn: sqlite3.Connection, view: View, cluster_ids: list[str]
) -> dict[str, int]:
    if not cluster_ids:
        return {}
    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    ph = ",".join("?" for _ in cluster_ids)
    rows = conn.execute(
        f"""
        SELECT cm.cluster_id, COUNT(DISTINCT cm.card_id) AS n
        FROM cluster_members cm
        JOIN cards c ON c.card_id = cm.card_id
        WHERE cm.role = 'primary' AND cm.cluster_id IN ({ph}) AND {vis_sql}
        GROUP BY cm.cluster_id
        """,
        [*cluster_ids, *vis_params],
    ).fetchall()
    return {r["cluster_id"]: int(r["n"]) for r in rows}


def _recall_browse_platter(
    conn: sqlite3.Connection,
    view: View,
    *,
    since: str | None,
    until: str | None,
    cluster_id: str | None,
    cluster_subtree: set[str] | None,
    rooms: Collection[str] | None,
    select: str,
    max_lines: int | None,
    expand: int,
    include_raw: bool,
) -> dict[str, Any]:
    line_budget = max_lines if max_lines is not None else 6
    defaulted_window = since is None and until is None and cluster_id is None
    if defaulted_window:
        since = (
            dt.datetime.now(dt.UTC) - dt.timedelta(hours=168)
        ).isoformat().replace("+00:00", "Z")

    scoped_cards = _fetch_scoped_cards_chrono(
        conn,
        view,
        cluster_ids=cluster_subtree,
        since=since,
        until=until,
        rooms=rooms,
    )
    if not scoped_cards and defaulted_window:
        scoped_cards = _fetch_scoped_cards_chrono(
            conn, view, rooms=rooms, limit=100
        )

    all_cids = [c.card_id for c in scoped_cards]
    cluster_map = _primary_clusters_for_cards(conn, all_cids)
    salience_map = _load_salience(conn, all_cids)

    by_branch: dict[str | None, list[CardHit]] = {}
    for c in scoped_cards:
        by_branch.setdefault(cluster_map.get(c.card_id), []).append(c)

    def _branch_rank(cl: str | None) -> tuple[Any, ...]:
        items = by_branch[cl]
        key_cnt = sum(
            1 for c in items if _effective_is_key(view, c.room, salience_map.get(c.card_id))
        )
        max_sal = max(
            (
                salience_map[c.card_id][0]
                for c in items
                if c.card_id in salience_map
                and not _is_hidden_private_key(view, c.room, salience_map[c.card_id])
            ),
            default=-999.0,
        )
        max_ts = max((c.timestamp or "" for c in items), default="")
        return (cl is not None, key_cnt > 0, key_cnt, len(items), max_sal, max_ts)

    ranked_branches = sorted(by_branch, key=_branch_rank, reverse=True)
    selected_branches = ranked_branches[:line_budget]
    rem_branches = ranked_branches[line_budget:]

    expanded_order, expanded_set = _allocate_browse_expands(
        selected_branches, by_branch, salience_map, view=view, expand=expand
    )
    non_null_cids = [cl for cl in selected_branches if cl is not None]
    cl_sums = _cluster_summaries(conn, non_null_cids)
    cl_full_sizes = _query_cluster_full_sizes(conn, view, non_null_cids)

    lines_out = []
    for cl in selected_branches:
        summary = cl_sums.get(cl, "") if cl else "未归簇新卡"
        path = _cluster_lineage(conn, cl) if cl else []
        lines_out.append(
            _pack_line_dict(
                cl,
                summary,
                path,
                by_branch[cl],
                view=view,
                hit_map={},
                salience_map=salience_map,
                expanded_ids=expanded_set,
                select=select,
                cluster_total_cards=cl_full_sizes.get(cl) if cl else len(by_branch[cl]),
            )
        )

    details = _load_card_details(
        conn, view, expanded_order, include_raw=include_raw
    )
    return {
        "kind": "browse",
        "select": select,
        "total_cards": len(scoped_cards),
        "total_branches": len(ranked_branches),
        "lines": lines_out,
        "remaining_branches": {
            "branch_count": len(rem_branches),
            "card_count": sum(len(by_branch[cl]) for cl in rem_branches),
        },
        "expanded_cards": [details[cid] for cid in expanded_order if cid in details],
    }


def _recall_tag_timeline(
    conn: sqlite3.Connection,
    view: View,
    *,
    tag: str,
    since: str | None,
    until: str | None,
    cluster_subtree: set[str] | None,
    rooms: Collection[str] | None,
    select: str,
    expand: int,
    include_raw: bool,
) -> dict[str, Any]:
    expanded_tags, canonicals, used_fallback = resolve_tag_terms(conn, tag)
    if not expanded_tags:
        return {
            "kind": "tag_timeline",
            "tag": tag,
            "canonical_entities": canonicals,
            "expanded_tags": [],
            "used_fallback": used_fallback,
            "select": select,
            "total_cards": 0,
            "cluster_count": 0,
            "date_range": ["", ""],
            "timeline": [],
            "expanded_cards": [],
        }

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(rooms, "c")
    t_clauses, t_params = _time_filters(since, until, "c")
    tph = ",".join("?" for _ in expanded_tags)
    clauses = [f"t.tag IN ({tph})", vis_sql, rm_sql, *t_clauses]
    params: list[Any] = [*expanded_tags, *vis_params, *rm_params, *t_params]

    if cluster_subtree is not None:
        if not cluster_subtree:
            return {
                "kind": "tag_timeline",
                "tag": tag,
                "canonical_entities": canonicals,
                "expanded_tags": expanded_tags,
                "used_fallback": used_fallback,
                "select": select,
                "total_cards": 0,
                "cluster_count": 0,
                "date_range": ["", ""],
                "timeline": [],
                "expanded_cards": [],
            }
        cph = ",".join("?" for _ in cluster_subtree)
        clauses.append(
            f"EXISTS (SELECT 1 FROM cluster_members cmf WHERE cmf.card_id = c.card_id AND cmf.role = 'primary' AND cmf.cluster_id IN ({cph}))"
        )
        params.extend(sorted(cluster_subtree))

    rows = conn.execute(
        f"""
        SELECT c.card_id, c.timestamp, c.headline, c.room,
               group_concat(t.tag, '、') AS hit_tags
        FROM card_tags t
        JOIN cards c ON c.card_id = t.card_id
        WHERE {' AND '.join(clauses)}
        GROUP BY c.card_id
        ORDER BY c.timestamp ASC, c.card_id ASC
        """,
        params,
    ).fetchall()

    cards_chrono: list[CardHit] = []
    hit_map: dict[str, CardHit] = {}
    q_lower = tag.strip().lower()
    for r in rows:
        hit_tags_str = r["hit_tags"] or ""
        tags_for_card = [x for x in hit_tags_str.split("、") if x]
        why = (
            f"tag: {hit_tags_str}"
            if any(t_item.lower() != q_lower for t_item in tags_for_card)
            else ""
        )
        ch = CardHit(
            card_id=r["card_id"],
            timestamp=r["timestamp"],
            headline=r["headline"],
            room=r["room"],
            why=why,
            matched_via="tag",
        )
        cards_chrono.append(ch)
        if why:
            hit_map[ch.card_id] = ch

    all_cids = [c.card_id for c in cards_chrono]
    cl_map = _primary_clusters_for_cards(conn, all_cids)
    cluster_count = len({cl for cl in cl_map.values() if cl})
    salience_map = _load_salience(conn, all_cids)

    ranked = sorted(
        cards_chrono,
        key=lambda c: (
            _effective_is_key(view, c.room, salience_map.get(c.card_id)),
            (
                salience_map[c.card_id][0]
                if c.card_id in salience_map
                and not _is_hidden_private_key(view, c.room, salience_map[c.card_id])
                else -999.0
            ),
            c.timestamp or "",
            c.card_id,
        ),
        reverse=True,
    )
    expanded_order = [c.card_id for c in ranked[: max(0, expand)]]
    expanded_set = set(expanded_order)
    details = _load_card_details(conn, view, expanded_order, include_raw=include_raw)

    timeline_items = _build_platter_timeline(
        cards_chrono,
        view=view,
        hit_map=hit_map,
        salience_map=salience_map,
        expanded_ids=expanded_set,
        select=select,
        strong_hit_ids=set(),
    )
    for item in timeline_items:
        if "card_id" in item:
            item["cluster_id"] = cl_map.get(item["card_id"])

    dates = [c.local_time[:10] for c in cards_chrono if c.local_time]
    return {
        "kind": "tag_timeline",
        "tag": tag,
        "canonical_entities": canonicals,
        "expanded_tags": expanded_tags,
        "used_fallback": used_fallback,
        "select": select,
        "total_cards": len(cards_chrono),
        "cluster_count": cluster_count,
        "date_range": [dates[0], dates[-1]] if dates else ["", ""],
        "timeline": timeline_items,
        "expanded_cards": [details[cid] for cid in expanded_order if cid in details],
    }


def recall_platter(
    conn: sqlite3.Connection,
    view: View,
    *,
    query: str | None = None,
    tag: str | None = None,
    since: str | None = None,
    until: str | None = None,
    hours: float | None = None,
    cluster_id: str | None = None,
    rooms: Collection[str] | None = None,
    mode: str = "auto",
    select: str | None = None,
    max_lines: int | None = None,
    expand: int = 3,
    seed: int | None = None,
    include_raw: bool = False,
    include_history: bool = False,
    history_limit: int = 5,
) -> dict[str, Any]:
    """Unified vertical (query) + horizontal (time/cluster) + tag + sample recall platter."""
    _require_view(view)
    if mode not in {"auto", "keyword", "semantic"}:
        raise ValueError(f"unknown search mode: {mode!r}")
    tag_clean = tag.strip() if tag and tag.strip() else None
    effective_select = (
        select
        if select is not None
        else ("full" if (cluster_id is not None or tag_clean is not None) else "platter")
    )
    if effective_select not in {"platter", "full", "sample"}:
        raise ValueError(f"unknown select mode: {effective_select!r}")

    if hours is not None and since is None:
        since = (
            dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)
        ).isoformat().replace("+00:00", "Z")

    cluster_subtree: set[str] | None = None
    if cluster_id is not None:
        cluster_subtree = set(_subtree_ids(conn, cluster_id))

    if effective_select == "sample":
        tag_terms = resolve_tag_terms(conn, tag_clean)[0] if tag_clean is not None else None
        sample_count = max_lines if max_lines is not None else max(expand, 3)
        return _sample_platter(
            conn,
            view,
            since=since,
            until=until,
            rooms=rooms,
            cluster_subtree=cluster_subtree,
            tag_terms=tag_terms,
            sample_count=sample_count,
            expand=expand,
            seed=seed,
            include_raw=include_raw,
        )

    if query is not None:
        tag_terms = resolve_tag_terms(conn, tag_clean)[0] if tag_clean is not None else None
        return _recall_query_platter(
            conn,
            view,
            query=query,
            since=since,
            until=until,
            cluster_subtree=cluster_subtree,
            tag_terms=tag_terms,
            rooms=rooms,
            mode=mode,
            select=effective_select,
            max_lines=max_lines,
            expand=expand,
            include_raw=include_raw,
            include_history=include_history,
            history_limit=history_limit,
        )

    if tag_clean is not None:
        return _recall_tag_timeline(
            conn,
            view,
            tag=tag_clean,
            since=since,
            until=until,
            cluster_subtree=cluster_subtree,
            rooms=rooms,
            select=effective_select,
            expand=expand,
            include_raw=include_raw,
        )

    return _recall_browse_platter(
        conn,
        view,
        since=since,
        until=until,
        cluster_id=cluster_id,
        cluster_subtree=cluster_subtree,
        rooms=rooms,
        select=effective_select,
        max_lines=max_lines,
        expand=expand,
        include_raw=include_raw,
    )


def _format_community_entry(c: Community) -> dict[str, Any]:
    return {
        "cluster_id": c.cluster_id,
        "summary": c.summary,
        "level": c.level,
        "is_leaf": c.is_leaf,
        "size": c.size,
        "date_range": [
            format_local_timestamp(c.t_start)[:10],
            format_local_timestamp(c.t_end)[:10],
        ],
    }


def cluster_view(
    conn: sqlite3.Connection,
    view: View,
    *,
    cluster_id: str | None = None,
    select: str | None = None,
    rooms: Collection[str] | None = None,
    since: str | None = None,
    until: str | None = None,
    expand: int = 3,
    include_raw: bool = False,
) -> dict[str, Any] | None:
    """List visible top-level topic clusters or inspect one cluster's lineage, children, and timeline."""
    _require_view(view)
    effective_select = (
        select if select is not None else ("full" if cluster_id is not None else "platter")
    )
    if effective_select not in {"platter", "full"}:
        raise ValueError(f"unknown select mode: {effective_select!r}")
    if cluster_id is None:
        comms = communities(conn, view, parent=None)
        return {
            "kind": "directory",
            "communities": [_format_community_entry(c) for c in comms],
        }

    row = conn.execute(
        "SELECT cluster_id, summary, parent_cluster_id, level FROM clusters WHERE cluster_id = ?",
        (cluster_id,),
    ).fetchone()
    if row is None:
        return None
    children = communities(conn, view, parent=cluster_id)
    sub_ids = _subtree_ids(conn, cluster_id)
    cards_chrono = _fetch_scoped_cards_chrono(
        conn,
        view,
        cluster_ids=sub_ids,
        since=since,
        until=until,
        rooms=rooms,
    )
    if not cards_chrono and not children:
        total_vis, _, _ = _community_agg(conn, view, cluster_id)
        if total_vis == 0:
            return None

    salience_map = _load_salience(conn, [c.card_id for c in cards_chrono])
    ranked = sorted(
        cards_chrono,
        key=lambda c: (
            _effective_is_key(view, c.room, salience_map.get(c.card_id)),
            (
                salience_map[c.card_id][0]
                if c.card_id in salience_map
                and not _is_hidden_private_key(view, c.room, salience_map[c.card_id])
                else -999.0
            ),
            c.timestamp or "",
        ),
        reverse=True,
    )
    expanded_order = [c.card_id for c in ranked[:expand]]
    expanded_set = set(expanded_order)
    details = _load_card_details(conn, view, expanded_order, include_raw=include_raw)
    dates = [c.local_time[:10] for c in cards_chrono if c.local_time]
    return {
        "kind": "cluster",
        "cluster_id": row["cluster_id"],
        "level": int(row["level"]),
        "summary": row["summary"] or "",
        "parent_cluster_id": row["parent_cluster_id"],
        "path": _cluster_lineage(conn, cluster_id),
        "children": [_format_community_entry(c) for c in children],
        "select": effective_select,
        "total_cards": len(cards_chrono),
        "date_range": [dates[0], dates[-1]] if dates else ["", ""],
        "timeline": _build_platter_timeline(
            cards_chrono,
            view=view,
            hit_map={},
            salience_map=salience_map,
            expanded_ids=expanded_set,
            select=effective_select,
        ),
        "expanded_cards": [details[cid] for cid in expanded_order if cid in details],
    }
