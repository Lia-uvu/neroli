"""Leiden index Stage 3: weighted card-similarity graph (design-leiden.html).

Nodes = event cards. Edge weight blends two signals, both living in the weight:

  - Embedding kNN cosine: mean-centered card-text cosine. Provides connectivity
    -- two semantically close cards link even with no shared entity. Backbone.
  - Entity co-occurrence: IDF-weighted sum over shared canonical entities
    (rare entity weighs more: 文竹 > 植物). Provides topic separation. Resolved
    through tag_entity_map so only df>=2 canonical entities count; very generic
    entities (df > GENERIC_FRAC*N, e.g. the user's name) are dropped like STOP words.

Output is generic -- (card_ids, edges) with edges as (i, j, weight) on node
indices -- so Stage 4 can build igraph/networkx without this module caring which.

CLI: python src/graph.py  -> builds and prints graph stats.
"""
from __future__ import annotations

import math
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

from embedding import card_text, center_embeddings, get_embedding
from config import load_settings, stop_tags
from db import connect


def _index_settings() -> dict:
    return load_settings().get("index", {})


def load_cards(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT card_id, headline, share, private FROM cards ORDER BY card_id"
    ).fetchall()


def load_card_entities(
    conn: sqlite3.Connection,
    n_cards: int,
    *,
    generic_frac: float | None = None,
) -> tuple[dict[str, set[str]], dict[str, float]]:
    """card_id -> set of canonical entities (via tag_entity_map), plus entity IDF.

    Drops STOP entities and over-generic ones (df > generic_frac * n_cards).
    """
    if generic_frac is None:
        generic_frac = float(_index_settings().get("generic_frac", 0.25))
    stop = stop_tags()
    rows = conn.execute(
        """
        SELECT ct.card_id AS card_id, e.canonical_name AS ent
        FROM card_tags ct
        JOIN tag_entity_map m ON m.tag = ct.tag
        JOIN entities e ON e.entity_id = m.entity_id
        """
    ).fetchall()
    card_ents: dict[str, set[str]] = defaultdict(set)
    df: dict[str, int] = defaultdict(int)
    seen: set[tuple[str, str]] = set()
    for r in rows:
        ent = r["ent"]
        if ent in stop:
            continue
        key = (r["card_id"], ent)
        if key in seen:
            continue
        seen.add(key)
        card_ents[r["card_id"]].add(ent)
        df[ent] += 1

    df_cap = generic_frac * n_cards
    generic = {e for e, d in df.items() if d > df_cap}
    if generic:
        for ents in card_ents.values():
            ents -= generic
    idf = {e: math.log(n_cards / d) for e, d in df.items() if e not in generic}
    return dict(card_ents), idf


def build_graph(
    conn: sqlite3.Connection,
    k: int | None = None,
    w_emb: float | None = None,
    w_cooc: float | None = None,
) -> tuple[list[str], list[tuple[int, int, float]]]:
    idx_cfg = _index_settings()
    if k is None:
        k = int(idx_cfg.get("knn_k", 12))
    if w_emb is None:
        w_emb = float(idx_cfg.get("w_emb", 1.0))
    if w_cooc is None:
        w_cooc = float(idx_cfg.get("w_cooc", 1.0))
    generic_frac = float(idx_cfg.get("generic_frac", 0.25))

    cards = load_cards(conn)
    ids = [c["card_id"] for c in cards]
    idx = {cid: i for i, cid in enumerate(ids)}
    n = len(ids)
    if n < 2:
        return ids, []
    k = min(k, n - 1)

    es = load_settings().get("embedding", {})
    backend, model = es.get("backend", "api"), es.get("model", "")
    raw = {c["card_id"]: get_embedding(card_text(c), backend, model) for c in cards}
    centered = center_embeddings(raw)

    mat = np.array([centered[cid] for cid in ids], dtype=np.float32)
    mat /= np.clip(np.linalg.norm(mat, axis=1, keepdims=True), 1e-12, None)
    cos = mat @ mat.T  # full mean-centered cosine matrix

    # --- embedding kNN candidate edges (union, undirected) ---
    cand: set[tuple[int, int]] = set()
    for i in range(n):
        row = cos[i].copy()
        row[i] = -np.inf
        nbrs = np.argpartition(row, -k)[-k:]
        for j in nbrs:
            cand.add((min(i, int(j)), max(i, int(j))))

    # --- entity co-occurrence candidate edges + weights ---
    card_ents, idf = load_card_entities(conn, n, generic_frac=generic_frac)
    ent_cards: dict[str, list[int]] = defaultdict(list)
    for cid, ents in card_ents.items():
        for e in ents:
            ent_cards[e].append(idx[cid])
    cooc: dict[tuple[int, int], float] = defaultdict(float)
    for e, members in ent_cards.items():
        w = idf.get(e, 0.0)
        if w <= 0:
            continue
        members = sorted(members)
        for a in range(len(members)):
            for b in range(a + 1, len(members)):
                cooc[(members[a], members[b])] += w
    cand |= set(cooc.keys())

    # --- blend signals into one weight per candidate edge ---
    emb_vals = {(i, j): float(cos[i, j]) for (i, j) in cand}
    e_lo, e_hi = min(emb_vals.values()), max(emb_vals.values())
    c_hi = max(cooc.values()) if cooc else 1.0

    def norm(v, lo, hi):
        return (v - lo) / (hi - lo) if hi > lo else 0.0

    edges: list[tuple[int, int, float]] = []
    for (i, j) in cand:
        e_n = norm(emb_vals[(i, j)], e_lo, e_hi)
        c_n = cooc.get((i, j), 0.0) / c_hi if c_hi else 0.0
        weight = w_emb * e_n + w_cooc * c_n
        if weight > 0:
            edges.append((i, j, weight))
    return ids, edges


def _stats(ids: list[str], edges: list[tuple[int, int, float]]) -> None:
    n = len(ids)
    deg = [0] * n
    for i, j, _ in edges:
        deg[i] += 1
        deg[j] += 1
    isolated = sum(1 for d in deg if d == 0)
    # connected components via union-find
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j, _ in edges:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj
    comps = len({find(i) for i in range(n)})
    ws = sorted(w for _, _, w in edges)
    print(f"nodes={n} edges={len(edges)}")
    print(f"avg degree={2*len(edges)/n:.1f}  isolated nodes={isolated}  components={comps}")
    if ws:
        print(f"weight min/median/max={ws[0]:.3f}/{ws[len(ws)//2]:.3f}/{ws[-1]:.3f}")
    print(f"degree min/median/max={min(deg)}/{sorted(deg)[n//2]}/{max(deg)}")


if __name__ == "__main__":
    conn = connect()
    k = int(sys.argv[1]) if len(sys.argv) > 1 else None
    ids, edges = build_graph(conn, k=k)
    _stats(ids, edges)
