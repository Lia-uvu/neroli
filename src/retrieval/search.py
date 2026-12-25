"""Lexical, tag, semantic, and hybrid retrievers for Neroli."""
from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

import config
import policy
from db import _jieba_query_exprs, _quote_fts
from policy import Field, View

from .access import _require_view
from .types import (
    CardHit,
    SearchDiagnostics,
    SearchOpts,
    _clean_snip,
    _time_filters,
)

_QUERY_STOPWORDS: frozenset[str] = frozenset({
    "的", "了", "在", "是", "我", "你", "她", "他", "它", "们", "这", "那",
    "有", "和", "与", "就", "都", "也", "还", "不", "没", "很", "太", "真",
    "把", "被", "让", "给", "对", "从", "到", "去", "来", "过", "着", "上",
    "下", "里", "中", "个", "种", "些", "什么", "怎么", "怎样", "怎么样",
    "为什么", "哪", "哪里", "哪个", "多少", "一下", "一点", "一个", "一些",
    "上次", "之前", "以前", "最近", "今天", "昨天", "明天", "时候", "事情",
    "东西", "问题", "关于", "相关", "the", "a", "an", "is", "are", "was",
    "to", "of", "in", "on", "for", "with", "and", "or", "about", "what", "how",
})


def _filter_content_tokens(flat_tokens: Sequence[str]) -> list[str]:
    """Drop function stopwords and stray single-CJK chars when substantive tokens exist."""
    deduped = list(dict.fromkeys(t.strip() for t in flat_tokens if t and t.strip()))
    kept = [t for t in deduped if t.lower() not in _QUERY_STOPWORDS]
    substantive = [t for t in kept if len(t) >= 2 or t.isascii()]
    return substantive if substantive else kept


def _fts_retriever(
    conn: sqlite3.Connection, view: View, query: str, opts: SearchOpts
) -> list[CardHit]:
    exprs, flat_tokens = _jieba_query_exprs(query)
    if opts.diagnostics is not None:
        opts.diagnostics.query_terms = list(dict.fromkeys(flat_tokens))
    if not exprs:
        return []
    and_expr = " AND ".join(exprs)
    content_tokens = _filter_content_tokens(flat_tokens)
    or_expr = " OR ".join(f"{_quote_fts(t)}*" for t in content_tokens)

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    priv_sql, priv_params = policy.where(view, Field.PRIVATE, "c")
    rm_sql, rm_params = policy.room_filter_sql(opts.rooms, "c")
    t_clauses, t_params = _time_filters(opts.since, opts.until, "c")

    def _run_fts(match_expr: str, scope_sql: str, scope_params: list[Any]) -> list[sqlite3.Row]:
        clauses = ["cards_fts MATCH ?", scope_sql, rm_sql, *t_clauses]
        params = [match_expr, *scope_params, *rm_params, *t_params, opts.limit]
        return conn.execute(
            f"""
            SELECT c.card_id, c.timestamp, c.headline, c.room, bm25(cards_fts) AS rank,
                   snippet(cards_fts, -1, '【', '】', '…', 8) AS snip
            FROM cards_fts f
            JOIN cards c ON c.card_id = f.card_id
            WHERE {' AND '.join(clauses)}
            ORDER BY rank
            LIMIT ?
            """,
            params,
        ).fetchall()

    def _both_routes(expr: str) -> list[sqlite3.Row]:
        rows = _run_fts(f"{{headline share}} : ({expr})", vis_sql, list(vis_params))
        rows += _run_fts(f"{{private}} : ({expr})", priv_sql, list(priv_params))
        return rows

    def _dedupe_rows(rows: list[sqlite3.Row], seen: set[str]) -> list[sqlite3.Row]:
        best: dict[str, tuple[float, sqlite3.Row]] = {}
        for r in rows:
            cid = r["card_id"]
            if cid in seen:
                continue
            prev = best.get(cid)
            if prev is None or r["rank"] < prev[0]:
                best[cid] = (r["rank"], r)
        return [r for _, r in sorted(best.values(), key=lambda t: t[0])]

    exact_rows = _dedupe_rows(_both_routes(and_expr), set())[: opts.limit]
    if opts.diagnostics is not None:
        opts.diagnostics.exact_and_count = len(exact_rows)

    seen_ids = {r["card_id"] for r in exact_rows}
    or_rows: list[sqlite3.Row] = []
    or_limit = opts.or_threshold if opts.or_threshold is not None else opts.limit
    if len(exact_rows) < or_limit and content_tokens:
        or_rows = _dedupe_rows(_both_routes(or_expr), seen_ids)[
            : or_limit - len(exact_rows)
        ]
        if opts.diagnostics is not None:
            opts.diagnostics.or_fallback_count = len(or_rows)

    out: list[CardHit] = []
    for base_score, batch in ((200.0, exact_rows), (100.0, or_rows)):
        for idx, r in enumerate(batch):
            snip = _clean_snip(r["snip"] or "")
            if snip.replace("【", "").replace("】", "").strip("…") in (r["headline"] or ""):
                snip = ""
            out.append(
                CardHit(
                    card_id=r["card_id"],
                    timestamp=r["timestamp"],
                    headline=r["headline"],
                    room=r["room"],
                    why=snip,
                    score=base_score - idx * 0.01,
                    matched_via="fts",
                )
            )
    return out


def resolve_tag_terms(
    conn: sqlite3.Connection, raw_tag: str
) -> tuple[list[str], list[str], bool]:
    """Resolve a tag or entity name into matching ``card_tags`` via ``tag_entity_map``.

    Returns ``(matched_tags, canonical_entities, used_fallback)``.
    Tier 1: case-insensitive exact match on ``entities.canonical_name``,
    ``tag_entity_map.tag``, and ``card_tags.tag`` (with sibling expansion).
    Tier 2 (only when Tier 1 hits zero ``card_tags``): substring ``LIKE`` on
    ``card_tags.tag`` followed by entity sibling expansion.
    """
    term = raw_tag.strip()
    if not term:
        return [], [], False

    entity_ids: set[int] = set()
    canonicals: set[str] = set()
    for r in conn.execute(
        "SELECT entity_id, canonical_name FROM entities WHERE LOWER(canonical_name) = LOWER(?)",
        (term,),
    ).fetchall():
        entity_ids.add(int(r["entity_id"]))
        canonicals.add(r["canonical_name"])

    for r in conn.execute(
        """
        SELECT e.entity_id, e.canonical_name
        FROM tag_entity_map m
        JOIN entities e ON e.entity_id = m.entity_id
        WHERE LOWER(m.tag) = LOWER(?)
        """,
        (term,),
    ).fetchall():
        entity_ids.add(int(r["entity_id"]))
        canonicals.add(r["canonical_name"])

    candidates: set[str] = {
        r["tag"]
        for r in conn.execute(
            "SELECT DISTINCT tag FROM card_tags WHERE LOWER(tag) = LOWER(?)",
            (term,),
        ).fetchall()
    }
    if entity_ids:
        ph = ",".join("?" for _ in sorted(entity_ids))
        for r in conn.execute(
            f"SELECT tag FROM tag_entity_map WHERE entity_id IN ({ph})",
            sorted(entity_ids),
        ).fetchall():
            candidates.add(r["tag"])

    if candidates:
        ph_c = ",".join("?" for _ in sorted(candidates))
        present = sorted(
            r["tag"]
            for r in conn.execute(
                f"SELECT DISTINCT tag FROM card_tags WHERE tag IN ({ph_c})",
                sorted(candidates),
            ).fetchall()
        )
        if present:
            return present, sorted(canonicals), False

    # Tier 2: substring fallback on card_tags, then expand through tag_entity_map
    sub_tags = {
        r["tag"]
        for r in conn.execute(
            "SELECT DISTINCT tag FROM card_tags WHERE LOWER(tag) LIKE LOWER(?)",
            (f"%{term}%",),
        ).fetchall()
    }
    if not sub_tags:
        return [], sorted(canonicals), False

    ph_sub = ",".join("?" for _ in sorted(sub_tags))
    for r in conn.execute(
        f"""
        SELECT e.entity_id, e.canonical_name
        FROM tag_entity_map m
        JOIN entities e ON e.entity_id = m.entity_id
        WHERE m.tag IN ({ph_sub})
        """,
        sorted(sub_tags),
    ).fetchall():
        entity_ids.add(int(r["entity_id"]))
        canonicals.add(r["canonical_name"])

    all_cands = set(sub_tags)
    if entity_ids:
        ph_e = ",".join("?" for _ in sorted(entity_ids))
        for r in conn.execute(
            f"SELECT tag FROM tag_entity_map WHERE entity_id IN ({ph_e})",
            sorted(entity_ids),
        ).fetchall():
            all_cands.add(r["tag"])

    ph_all = ",".join("?" for _ in sorted(all_cands))
    present_fb = sorted(
        r["tag"]
        for r in conn.execute(
            f"SELECT DISTINCT tag FROM card_tags WHERE tag IN ({ph_all})",
            sorted(all_cands),
        ).fetchall()
    )
    return present_fb, sorted(canonicals), bool(present_fb)


def _tag_retriever(
    conn: sqlite3.Connection, view: View, query: str, opts: SearchOpts
) -> list[CardHit]:
    _, flat_tokens = _jieba_query_exprs(query)
    content_tokens = _filter_content_tokens(flat_tokens)
    terms = {t for t in content_tokens if len(t) >= 2}
    stripped_q = query.strip()
    if stripped_q and stripped_q.lower() not in _QUERY_STOPWORDS:
        terms.add(stripped_q)
    terms.discard("")
    if not terms:
        return []

    sorted_terms = sorted(terms)
    tag_like = " OR ".join("tag LIKE ?" for _ in sorted_terms)
    raw_tags = [
        r["tag"]
        for r in conn.execute(
            f"SELECT DISTINCT tag FROM card_tags WHERE {tag_like}",
            [f"%{t}%" for t in sorted_terms],
        ).fetchall()
    ]
    if not raw_tags:
        return []

    ph_raw = ",".join("?" for _ in raw_tags)
    sib_tags = {
        r["tag"]
        for r in conn.execute(
            f"""
            SELECT DISTINCT m2.tag AS tag
            FROM tag_entity_map m1
            JOIN tag_entity_map m2 ON m2.entity_id = m1.entity_id
            WHERE m1.tag IN ({ph_raw})
            """,
            raw_tags,
        ).fetchall()
    }
    expanded_tags = sorted(set(raw_tags) | sib_tags)
    ph_exp = ",".join("?" for _ in expanded_tags)

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(opts.rooms, "c")
    t_clauses, t_params = _time_filters(opts.since, opts.until, "c")
    clauses = [f"t.tag IN ({ph_exp})", vis_sql, rm_sql, *t_clauses]
    params = [*expanded_tags, *vis_params, *rm_params, *t_params, opts.limit * 2]
    rows = conn.execute(
        f"""
        SELECT c.card_id, c.timestamp, c.headline, c.room,
               group_concat(t.tag, '、') AS hit_tags
        FROM card_tags t
        JOIN cards c ON c.card_id = t.card_id
        WHERE {' AND '.join(clauses)}
        GROUP BY c.card_id
        ORDER BY COUNT(DISTINCT t.tag) DESC, c.timestamp DESC
        LIMIT ?
        """,
        params,
    ).fetchall()
    return [
        CardHit(
            card_id=r["card_id"],
            timestamp=r["timestamp"],
            headline=r["headline"],
            room=r["room"],
            why=f"tag: {r['hit_tags']}",
            score=10.0 - idx * 0.01,
            matched_via="tag",
        )
        for idx, r in enumerate(rows)
    ]


def _score_visible_vectors(
    conn: sqlite3.Connection,
    view: View,
    query: str,
    opts: SearchOpts,
    *,
    collect_vecs: bool = False,
) -> tuple[list[tuple[sqlite3.Row, float]], list[float] | None, dict[str, Any]]:
    """Score R1-visible cards against query embedding while honoring Field.FULL_VECTOR."""
    from embedding import (
        _cache_key,
        card_text,
        cosine,
        get_embedding,
        load_vector_index,
        share_text,
    )

    emb = config.load_settings().get("embedding", {})
    backend = emb.get("backend", "api")
    model = emb.get("model") or ("nomic-embed-text" if backend == "ollama" else "BAAI/bge-m3")

    vis_sql, vis_params = policy.where(view, Field.CARD_ROW, "c")
    rm_sql, rm_params = policy.room_filter_sql(opts.rooms, "c")
    t_clauses, t_params = _time_filters(opts.since, opts.until, "c")
    clauses = [vis_sql, rm_sql, *t_clauses]
    params = [*vis_params, *rm_params, *t_params]
    rows = conn.execute(
        f"""
        SELECT c.card_id, c.timestamp, c.headline, c.share, c.private, c.room
        FROM cards c
        WHERE {' AND '.join(clauses)}
        """,
        params,
    ).fetchall()
    if not rows:
        return [], None, {}

    vec_idx = load_vector_index(backend, model)
    full_hits: list[tuple[sqlite3.Row, int]] = []
    share_hits: list[tuple[sqlite3.Row, int]] = []
    json_fallbacks: list[tuple[sqlite3.Row, Path]] = []

    for c in rows:
        use_full = policy.allows(view, Field.FULL_VECTOR, c)
        cid = c["card_id"]
        if vec_idx is not None:
            idx_map = vec_idx["full_idx"] if use_full else vec_idx["share_idx"]
            pos = idx_map.get(cid)
            if pos is not None:
                (full_hits if use_full else share_hits).append((c, pos))
                continue
        text = card_text(c) if use_full else share_text(c)
        if not text:
            continue
        ck = _cache_key(backend, model, text)
        if ck.exists():
            json_fallbacks.append((c, ck))

    if not full_hits and not share_hits and not json_fallbacks:
        return [], None, {}

    qvec = get_embedding(query.strip(), backend=backend, model=model, timeout=8.0)
    scored_rows: list[tuple[sqlite3.Row, float]] = []
    card_vecs: dict[str, Any] = {}

    if (full_hits or share_hits) and vec_idx is not None:
        import numpy as np

        q_arr = np.asarray(qvec, dtype=np.float32)
        q_norm = float(np.linalg.norm(q_arr))
        if q_norm > 0.0:
            q_arr = q_arr / q_norm
        for hit_bucket, vec_key in (
            (full_hits, "full_vecs"),
            (share_hits, "share_vecs"),
        ):
            if not hit_bucket or not vec_idx[vec_key].size:
                continue
            idxs = [pos for _, pos in hit_bucket]
            vecs = vec_idx[vec_key][idxs]
            sims = vecs @ q_arr
            for i, ((c, _), sim) in enumerate(zip(hit_bucket, sims.tolist())):
                scored_rows.append((c, float(sim)))
                if collect_vecs:
                    card_vecs[c["card_id"]] = vecs[i]

    if json_fallbacks:
        np_mod = None
        if collect_vecs:
            try:
                import numpy as np_mod
            except ImportError:
                np_mod = None
        for c, ck in json_fallbacks:
            raw_v = json.loads(ck.read_text(encoding="utf-8"))
            sim = cosine(qvec, raw_v)
            scored_rows.append((c, float(sim)))
            if collect_vecs and np_mod is not None and card_vecs:
                v_arr = np_mod.asarray(raw_v, dtype=np_mod.float32)
                vn = float(np_mod.linalg.norm(v_arr))
                if vn > 0.0:
                    card_vecs[c["card_id"]] = v_arr / vn

    return scored_rows, qvec, card_vecs


def _semantic_retriever(
    conn: sqlite3.Connection, view: View, query: str, opts: SearchOpts
) -> list[CardHit]:
    scored_rows, _, _ = _score_visible_vectors(conn, view, query, opts, collect_vecs=False)
    scored_rows.sort(key=lambda item: -item[1])
    return [
        CardHit(
            card_id=c["card_id"],
            timestamp=c["timestamp"],
            headline=c["headline"],
            room=c["room"],
            why=f"语义相似 {sim:.2f}",
            score=float(sim),
            matched_via="semantic",
        )
        for c, sim in scored_rows[: opts.limit]
    ]


def _calibrate_card_zscores(
    scored_rows: list[tuple[sqlite3.Row, float]],
    limit: int,
) -> tuple[list[CardHit], dict[str, float], set[str], float]:
    """Convert raw cosine similarities into Z-calibrated semantic hits & evidence."""
    sem_hits: list[CardHit] = []
    sem_evidence: dict[str, float] = {}
    strong_sem_ids: set[str] = set()
    top_z = 0.0

    if len(scored_rows) >= 20:
        import numpy as np

        sim_arr = np.array([s for _, s in scored_rows], dtype=np.float32)
        mu = float(np.mean(sim_arr))
        sd = max(float(np.std(sim_arr)), 1e-6)
        z_arr = (sim_arr - mu) / sd
        top_z = float(np.max(z_arr))

        cand_indices = [int(i) for i in np.where(z_arr >= 3.2)[0]]
        cand_indices.sort(key=lambda i: -float(z_arr[i]))
        keep_n = max(limit, 60)
        for i in cand_indices[:keep_n]:
            c, sim = scored_rows[i]
            zv = float(z_arr[i])
            cid = c["card_id"]
            sem_evidence[cid] = min(4.0, zv - 3.2)
            if zv >= 4.2:
                strong_sem_ids.add(cid)
            sem_hits.append(
                CardHit(
                    card_id=cid,
                    timestamp=c["timestamp"],
                    headline=c["headline"],
                    room=c["room"],
                    why=f"语义相似 {sim:.2f}",
                    score=float(sim),
                    matched_via="semantic",
                )
            )
    else:
        ordered = sorted(scored_rows, key=lambda item: -item[1])
        for c, sim in ordered[:limit]:
            if sim < 0.45:
                continue
            cid = c["card_id"]
            sem_evidence[cid] = min(4.0, (float(sim) - 0.30) * 3.0)
            if sim >= 0.70:
                strong_sem_ids.add(cid)
            sem_hits.append(
                CardHit(
                    card_id=cid,
                    timestamp=c["timestamp"],
                    headline=c["headline"],
                    room=c["room"],
                    why=f"语义相似 {sim:.2f}",
                    score=float(sim),
                    matched_via="semantic",
                )
            )

    return sem_hits, sem_evidence, strong_sem_ids, top_z


def _compute_cluster_centroid_zscores(
    conn: sqlite3.Connection,
    qvec: list[float],
    card_vecs: dict[str, Any],
) -> dict[str, float]:
    """Compute cluster centroids strictly from view-allowed visible card vectors."""
    if not card_vecs:
        return {}
    import numpy as np

    cl_rows = conn.execute(
        "SELECT card_id, cluster_id FROM cluster_members WHERE role = 'primary'"
    ).fetchall()
    cl_members: dict[str, list[Any]] = {}
    for r in cl_rows:
        vec = card_vecs.get(r["card_id"])
        if vec is not None:
            cl_members.setdefault(r["cluster_id"], []).append(vec)
    cl_ids: list[str] = []
    centroids: list[Any] = []
    for cl, vecs in cl_members.items():
        cv = np.mean(np.stack(vecs, axis=0), axis=0)
        cn = float(np.linalg.norm(cv))
        if cn > 0.0:
            cl_ids.append(cl)
            centroids.append(cv / cn)
    if len(cl_ids) < 10:
        return {}

    q_arr = np.asarray(qvec, dtype=np.float32)
    qn = float(np.linalg.norm(q_arr))
    if qn > 0.0:
        q_arr = q_arr / qn
    c_mat = np.vstack(centroids)
    csims = c_mat @ q_arr
    cmu = float(np.mean(csims))
    csd = max(float(np.std(csims)), 1e-6)
    cz_arr = (csims - cmu) / csd
    return {cl: float(czv) for cl, czv in zip(cl_ids, cz_arr.tolist())}


def _semantic_corpus_scores(
    conn: sqlite3.Connection, view: View, query: str, opts: SearchOpts
) -> tuple[list[CardHit], dict[str, float], set[str], dict[str, float], float]:
    """Compute per-query Z-score semantic hits, card evidence, and cluster centroid Z-scores."""
    scored_rows, qvec, card_vecs = _score_visible_vectors(
        conn, view, query, opts, collect_vecs=True
    )
    if not scored_rows or qvec is None:
        return [], {}, set(), {}, 0.0
    sem_hits, sem_evidence, strong_sem_ids, top_z = _calibrate_card_zscores(
        scored_rows, opts.limit
    )
    cluster_cz = (
        _compute_cluster_centroid_zscores(conn, qvec, card_vecs)
        if len(scored_rows) >= 20
        else {}
    )
    return sem_hits, sem_evidence, strong_sem_ids, cluster_cz, top_z


RETRIEVERS: dict[str, Callable[[sqlite3.Connection, View, str, SearchOpts], list[CardHit]]] = {
    "fts": _fts_retriever,
    "tag": _tag_retriever,
    "semantic": _semantic_retriever,
}


def _merge_and_rank(
    batches: Sequence[list[CardHit]],
    limit: int,
    *,
    diagnostics: SearchDiagnostics | None = None,
) -> list[CardHit]:
    seen: set[str] = set()
    merged: list[CardHit] = []
    tag_added = 0
    for batch in batches:
        for hit in batch:
            if hit.card_id in seen:
                continue
            seen.add(hit.card_id)
            merged.append(hit)
            if hit.matched_via == "tag":
                tag_added += 1
            if len(merged) >= limit:
                break
        if len(merged) >= limit:
            break
    if diagnostics is not None:
        diagnostics.tag_fallback_count = tag_added
    return merged[:limit]


def _fuse_hybrid_evidence(
    fts_hits: list[CardHit],
    tag_hits: list[CardHit],
    sem_hits: list[CardHit],
    sem_evidence: dict[str, float],
    strong_sem_ids: set[str],
    limit: int,
    *,
    diagnostics: SearchDiagnostics | None = None,
) -> list[CardHit]:
    """Fuse lexical (AND / filtered OR), tag, and Z-calibrated semantic evidence."""
    exact_hits = [h for h in fts_hits if h.score >= 150.0]
    or_hits = [h for h in fts_hits if h.score < 150.0][:20]

    scores: dict[str, float] = {}
    best_hit: dict[str, CardHit] = {}
    best_pri: dict[str, int] = {}
    strong_ids: set[str] = set(strong_sem_ids)
    sem_hit_by_id = {h.card_id: h for h in sem_hits}

    routes: tuple[tuple[int, list[CardHit], Callable[[int], float], bool], ...] = (
        (4, exact_hits, lambda r: 3.0 / (1.0 + 0.05 * r), True),
        (3, tag_hits, lambda r: 1.4 / (1.0 + 0.05 * r), False),
        (1, or_hits, lambda r: 0.8 / (1.0 + 0.1 * r), False),
    )
    for pri, batch, scorer, mark_strong in routes:
        for rank, hit in enumerate(batch):
            cid = hit.card_id
            scores[cid] = scores.get(cid, 0.0) + scorer(rank)
            if mark_strong:
                strong_ids.add(cid)
            if cid not in best_hit or pri > best_pri[cid]:
                best_hit[cid] = hit
                best_pri[cid] = pri
            elif pri == best_pri[cid] and hit.why and not best_hit[cid].why:
                best_hit[cid] = hit

    for cid, sev in sem_evidence.items():
        scores[cid] = scores.get(cid, 0.0) + sev
        hit = sem_hit_by_id.get(cid)
        if hit is not None and (cid not in best_hit or 2 > best_pri[cid]):
            best_hit[cid] = hit
            best_pri[cid] = 2

    for cid, sc in scores.items():
        if sc >= 2.2:
            strong_ids.add(cid)

    ranked = sorted(
        scores,
        key=lambda cid: (-scores[cid], -best_pri[cid], best_hit[cid].timestamp or "", cid),
    )[:limit]

    out: list[CardHit] = []
    for cid in ranked:
        base = best_hit[cid]
        out.append(
            CardHit(
                card_id=base.card_id,
                timestamp=base.timestamp,
                headline=base.headline,
                room=base.room,
                why=base.why,
                score=round(scores[cid], 6),
                matched_via=base.matched_via,
            )
        )

    if diagnostics is not None:
        diagnostics.tag_fallback_count = sum(1 for h in out if h.matched_via == "tag")
        diagnostics.semantic_count = sum(1 for h in out if h.card_id in sem_evidence)
        diagnostics.strong_hit_ids.update(strong_ids)
    return out


def search(
    conn: sqlite3.Connection,
    view: View,
    query: str,
    *,
    mode: str = "keyword",
    limit: int = 15,
    since: str | None = None,
    until: str | None = None,
    rooms: Collection[str] | None = None,
    diagnostics: SearchDiagnostics | None = None,
) -> list[CardHit]:
    """Search visible cards across the unified canonical pool using ``mode``."""
    _require_view(view)
    if mode not in {"keyword", "semantic", "auto"}:
        raise ValueError(f"unknown search mode: {mode!r}")
    opts = SearchOpts(
        limit=limit,
        since=since,
        until=until,
        rooms=rooms,
        diagnostics=diagnostics,
    )
    if mode == "semantic":
        hits = RETRIEVERS["semantic"](conn, view, query, opts)
        if diagnostics is not None:
            diagnostics.semantic_count = len(hits)
            diagnostics.strong_hit_ids.update(h.card_id for h in hits[:3] if h.score >= 0.45)
        return hits

    if mode == "keyword":
        batches = [RETRIEVERS["fts"](conn, view, query, opts)]
        if len(batches[0]) < limit:
            batches.append(RETRIEVERS["tag"](conn, view, query, opts))
        merged = _merge_and_rank(batches, limit, diagnostics=diagnostics)
        if diagnostics is not None:
            diagnostics.strong_hit_ids.update(
                h.card_id for h in merged if h.score >= 150.0 or h.matched_via == "tag"
            )
        return merged

    # mode == "auto": unified lexical + tag + Z-calibrated semantic evidence.
    wide_opts = SearchOpts(
        limit=max(limit * 3, 30),
        since=since,
        until=until,
        rooms=rooms,
        diagnostics=diagnostics,
        or_threshold=10,
    )
    fts_hits = RETRIEVERS["fts"](conn, view, query, wide_opts)
    tag_opts = SearchOpts(
        limit=max(limit * 2, 20),
        since=since,
        until=until,
        rooms=rooms,
    )
    tag_hits = RETRIEVERS["tag"](conn, view, query, tag_opts)
    sem_hits: list[CardHit] = []
    sem_evidence: dict[str, float] = {}
    strong_sem_ids: set[str] = set()
    cluster_cz: dict[str, float] = {}
    top_z = 0.0
    try:
        sem_hits, sem_evidence, strong_sem_ids, cluster_cz, top_z = _semantic_corpus_scores(
            conn, view, query, wide_opts
        )
    except Exception:  # noqa: BLE001 -- auto mode degrades gracefully without embeddings
        pass
    if diagnostics is not None:
        diagnostics.cluster_cz = cluster_cz
        diagnostics.top_semantic_z = top_z
    return _fuse_hybrid_evidence(
        fts_hits,
        tag_hits,
        sem_hits,
        sem_evidence,
        strong_sem_ids,
        limit,
        diagnostics=diagnostics,
    )


def search_resilient(
    conn: sqlite3.Connection,
    view: View,
    query: str,
    *,
    mode: str = "auto",
    limit: int = 30,
    since: str | None = None,
    until: str | None = None,
    rooms: Collection[str] | None = None,
    diagnostics: SearchDiagnostics | None = None,
) -> tuple[list[CardHit], str, str | None]:
    """Run ``search`` with bounded per-term FTS fallback and return (hits, search_mode, warning)."""
    _require_view(view)
    diag = diagnostics if diagnostics is not None else SearchDiagnostics()
    pkg = sys.modules.get(__package__ or "retrieval")
    search_fn = getattr(pkg, "search", search)
    try:
        hits = search_fn(
            conn,
            view,
            query,
            mode=mode,
            limit=limit,
            since=since,
            until=until,
            rooms=rooms,
            diagnostics=diag,
        )
        or_count = diag.or_fallback_count
        tag_count = diag.tag_fallback_count
        sem_count = diag.semantic_count
        if mode == "semantic":
            search_mode = "semantic"
        elif mode == "auto" and sem_count > 0:
            search_mode = "hybrid_rrf"
        elif or_count and tag_count:
            search_mode = "or_and_tag_fallback"
        elif or_count:
            search_mode = "or_fallback"
        elif tag_count:
            search_mode = "tag_fallback"
        else:
            search_mode = "exact_and"
        warning = None
        if mode == "keyword" and (or_count or tag_count):
            warning = (
                f"Broader fallback added results (OR={or_count}, tags={tag_count}); "
                "fallback results may not satisfy every query term."
            )
        return hits, search_mode, warning
    except sqlite3.OperationalError as exc:
        _, flat_tokens = _jieba_query_exprs(query)
        terms = list(dict.fromkeys(token for token in flat_tokens if token.strip()))
        if not terms:
            raise
        merged: list[CardHit] = []
        seen: set[str] = set()
        for term in terms:
            try:
                term_hits = search_fn(
                    conn,
                    view,
                    term,
                    mode=mode,
                    limit=limit,
                    since=since,
                    until=until,
                    rooms=rooms,
                )
            except sqlite3.OperationalError:
                continue
            for hit in term_hits:
                if hit.card_id not in seen:
                    seen.add(hit.card_id)
                    merged.append(hit)
                    if len(merged) >= limit:
                        break
            if len(merged) >= limit:
                break
        diag.strong_hit_ids.update(h.card_id for h in merged)
        return (
            merged,
            "term_fallback",
            f"Card query degraded after {type(exc).__name__}: {exc}",
        )
