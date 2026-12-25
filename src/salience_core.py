"""Pure salience scoring algorithms, prompt formatting, and cache helpers (PURE_CORE).

Zero database, network, subprocess, or filesystem I/O. Safe to rewrite and test
as a pure input/output black box.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Callable, Sequence
from typing import Any

ScorerFn = Callable[
    [str, Sequence[dict[str, Any]], list[int], list[int], int],
    dict[str, float],
]

NONE_CRITERION = (
    "没有明显的关键转折点/里程碑（剩余卡片多为常规过程、细节补充或日常重复）"
)
ROUND1_INSTRUCTION = (
    "在上面整条事件线中，选出最核心的一个关键转折点/里程碑；"
    "如果整条线偏日常重复、没有明显转折，请选 NONE："
)


def _log_odds(p_card: float, p_none: float) -> float:
    return math.log(max(p_card, 1e-6) / max(p_none, 1e-6))


def _logsumexp(vals: Sequence[float]) -> float:
    m = max(vals)
    return m + math.log(sum(math.exp(v - m) for v in vals))


def peel_cluster_salience(
    cluster_summary: str,
    cards: Sequence[dict[str, Any]],
    scorer: ScorerFn,
    *,
    max_rounds: int = 5,
) -> list[dict[str, Any]]:
    """Score one cluster chronologically via iterative NONE-sentinel competition.

    Each round puts all unpeeled cards and a ``NONE`` sentinel into one softmax
    choice competition. While a card beats ``NONE``, it is peeled as ``is_key=1``
    with continuous log-odds ``log(P(card) / P(NONE))``; once ``NONE`` wins (or
    ``max_rounds`` ends), remaining cards receive log-odds from the stopping round.
    """
    n = len(cards)
    if n == 0:
        return []

    picked: list[int] = []
    remaining = list(range(1, n + 1))
    records: dict[int, dict[str, Any]] = {}
    last_dist: dict[str, float] = {}

    rounds_cap = min(max_rounds, n)
    for round_no in range(1, rounds_cap + 1):
        if not remaining:
            break
        dist = scorer(cluster_summary, cards, picked, remaining, round_no)
        last_dist = dist
        p_none = float(dist.get("NONE", 0.0))
        ranked = sorted(
            ((idx, float(dist.get(f"c{idx}", 0.0))) for idx in remaining),
            key=lambda item: (-item[1], item[0]),
        )
        best_idx, best_p = ranked[0]
        if p_none >= best_p:
            break
        records[best_idx] = {
            "card_id": cards[best_idx - 1]["card_id"],
            "salience": _log_odds(best_p, p_none),
            "is_key": 1,
            "key_scope": "share",
            "pick_round": round_no,
            "cluster_size": n,
        }
        picked.append(best_idx)
        remaining.remove(best_idx)

    p_none_stop = float(last_dist.get("NONE", 1.0))
    for idx in remaining:
        p_card = float(last_dist.get(f"c{idx}", p_none_stop))
        records[idx] = {
            "card_id": cards[idx - 1]["card_id"],
            "salience": _log_odds(p_card, p_none_stop),
            "is_key": 0,
            "key_scope": "share",
            "pick_round": None,
            "cluster_size": n,
        }

    return [records[idx] for idx in range(1, n + 1)]


def resolve_backbone_and_head(
    model: Any,
) -> tuple[Any, Callable[[Any], Any]] | tuple[None, None]:
    """Return ``(backbone, head_fn)`` for single-token final logit projection, or ``(None, None)``."""
    lm = getattr(model, "language_model", model)
    backbone = getattr(lm, "model", None)
    if backbone is None or not callable(backbone):
        return None, None
    if getattr(lm, "sharding_group", None) is not None:
        return None, None

    args = getattr(lm, "args", None)
    tie_word_embeddings = bool(getattr(args, "tie_word_embeddings", False))
    embed_tokens = getattr(backbone, "embed_tokens", None)
    as_linear = getattr(embed_tokens, "as_linear", None)

    if tie_word_embeddings:
        if callable(as_linear):
            return backbone, as_linear
        return None, None

    lm_head = getattr(lm, "lm_head", None)
    if callable(lm_head):
        return backbone, lm_head
    if args is None and callable(as_linear):
        return backbone, as_linear
    return None, None


def snapshot_cache(cache: Sequence[Any]) -> list[tuple[Any, ...]]:
    """Capture a lightweight restore point for an MLX prompt cache."""
    snap: list[tuple[Any, ...]] = []
    for c in cache:
        cls_name = type(c).__name__
        if cls_name == "ArraysCache" or (
            hasattr(c, "cache") and isinstance(c.cache, list) and not hasattr(c, "keys")
        ):
            snap.append(
                (
                    "arrays",
                    list(c.cache),
                    getattr(c, "left_padding", None),
                    getattr(c, "lengths", None),
                )
            )
        elif cls_name in ("KVCache", "QuantizedKVCache") or (
            hasattr(c, "offset")
            and hasattr(c, "keys")
            and hasattr(c, "values")
            and cls_name != "RotatingKVCache"
        ):
            snap.append(("kv_refs", c.keys, c.values, int(c.offset)))
        else:
            snap.append(("deepcopy", copy.deepcopy(c)))
    return snap


def restore_cache(cache: list[Any], snap: Sequence[tuple[Any, ...]]) -> None:
    """Restore a prompt cache in-place from a ``snapshot_cache`` checkpoint."""
    for i, entry in enumerate(snap):
        kind = entry[0]
        if kind == "arrays":
            _, arrs, left_padding, lengths = entry
            cache[i].cache = list(arrs)
            if hasattr(cache[i], "left_padding"):
                cache[i].left_padding = left_padding
            if hasattr(cache[i], "lengths"):
                cache[i].lengths = lengths
        elif kind == "kv_refs":
            _, keys, values, offset = entry
            cache[i].keys = keys
            cache[i].values = values
            cache[i].offset = offset
        else:
            cache[i] = copy.deepcopy(entry[1])


def extract_chat_ending(
    proc: Any,
    labels: Sequence[str],
    *,
    render_fn: Callable[..., Any],
    answer_str: str,
) -> str | None:
    """Probe ``render_fn`` once to extract the constant chat-template suffix."""
    if len(labels) < 2:
        return None
    probe_q = {
        "q": {
            "type": "choice",
            "instructions": "Q",
            "criteria": {"__a__": "__A__", "__b__": "__B__"},
        }
    }
    prefix, prompts, _ = render_fn(proc, "__STATE__", probe_q, labels, "chat")
    full_text, _ = prompts["q"]
    if not full_text.startswith(prefix):
        return None
    tail = full_text[len(prefix) :]
    head = f"Question: Q\nOptions:\n{labels[0]}. __a__: __A__\n{labels[1]}. __b__: __B__"
    if not (tail.startswith(head) and tail.endswith(answer_str)):
        return None
    return tail[len(head) : -len(answer_str)]


def build_choice_suffix(
    instr: str,
    criteria: dict[str, str],
    labels: Sequence[str],
    ending: str,
    answer_str: str,
) -> tuple[str, list[str]]:
    """Format a choice question suffix byte-for-byte identically to ``llm2jev.prompt.render``."""
    keys = list(criteria.keys())
    lines = "".join(f"{labels[i]}. {k}: {criteria[k]}\n" for i, k in enumerate(keys))
    suffix = f"Question: {instr}\nOptions:\n{lines.rstrip()}{ending}{answer_str}"
    return suffix, keys


def _normalize_excerpt(text: str | None, limit: int) -> str:
    norm = " ".join((text or "").split())
    if len(norm) > limit:
        return norm[:limit] + "…"
    return norm


def format_cluster_state(cluster_summary: str, cards: Sequence[dict[str, Any]]) -> str:
    """Format a cluster's chronological card timeline with separated share and private excerpts."""
    lines = [
        f"下面是一条按时间正序排列的事件线（共 {len(cards)} 张记忆卡，主题词：{cluster_summary}），"
        "每张卡包含标题（headline），以及可能存在的公开层（share）和私密层（private）："
    ]
    for idx, c in enumerate(cards, 1):
        s = _normalize_excerpt(c.get("share"), 140)
        p = _normalize_excerpt(c.get("private"), 200)
        parts: list[str] = []
        if s:
            parts.append(f"share: {s}")
        if p:
            parts.append(f"private: {p}")
        ts = (c.get("timestamp") or "")[:10]
        header = f"[{idx}] {ts} ({c.get('room', '')}) {c.get('headline', '')}"
        lines.append(f"{header}｜{' ｜ '.join(parts)}" if parts else header)
    return "\n".join(lines)


def cluster_fingerprint(
    cards: Sequence[dict[str, Any]],
    *,
    model_name: str,
    key_threshold: float,
    max_keys: int | None = None,
) -> str:
    """Compute a stable SHA-1 fingerprint over cluster members and scoring parameters."""
    payload = {
        "scoring": "dual-axis-v2",
        "model": model_name,
        "key_threshold": round(float(key_threshold), 6),
        "max_keys": int(max_keys) if max_keys is not None else None,
        "cards": [
            [
                c.get("card_id", ""),
                c.get("headline", ""),
                " ".join((c.get("share") or "").split())[:140],
                " ".join((c.get("private") or "").split())[:200],
            ]
            for c in cards
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def extract_yes_no_log_odds(resp: dict[str, Any]) -> tuple[float, int, int]:
    """Extract continuous log(P(Yes)/P(No)) and token usage from chat completion logprobs."""
    choice = resp["choices"][0]
    lp_block = (choice.get("logprobs") or {}).get("content") or []
    if not lp_block:
        raise RuntimeError("salience API returned empty logprobs.content")
    top_lp = lp_block[0].get("top_logprobs") or []
    yes_lps = [
        float(t["logprob"])
        for t in top_lp
        if (t.get("token") or "").strip().lower() == "yes" and float(t["logprob"]) > -9000.0
    ]
    no_lps = [
        float(t["logprob"])
        for t in top_lp
        if (t.get("token") or "").strip().lower() == "no" and float(t["logprob"]) > -9000.0
    ]
    valid_lps = [float(t["logprob"]) for t in top_lp if float(t["logprob"]) > -9000.0]
    floor_lp = (min(valid_lps) - 1.0) if valid_lps else -20.0

    if yes_lps and no_lps:
        lo = _logsumexp(yes_lps) - _logsumexp(no_lps)
    elif yes_lps:
        lo = _logsumexp(yes_lps) - floor_lp
    elif no_lps:
        lo = floor_lp - _logsumexp(no_lps)
    else:
        lo = 0.0

    usage = resp.get("usage") or {}
    return (
        lo,
        int(usage.get("prompt_tokens") or 0),
        int(usage.get("prompt_cache_hit_tokens") or 0),
    )


def combine_dual_axis_scores(
    cards: Sequence[dict[str, Any]],
    scores_a: Sequence[float],
    scores_b: Sequence[float],
    *,
    key_threshold: float = 1.0,
    max_keys: int | None = None,
) -> list[dict[str, Any]]:
    """Merge Axis A (public milestones) and Axis B (pivots/crises) into salience records."""
    n = len(cards)
    if n == 0:
        return []
    combined_scores: list[float] = []
    scopes: list[str] = []
    key_flags: list[bool] = []
    for i in range(n):
        sal_a = float(scores_a[i])
        sal_b = float(scores_b[i])
        key_a = sal_a >= key_threshold
        key_b = sal_b >= key_threshold
        if key_a:
            combined_scores.append(max(sal_a, sal_b))
            scopes.append("share")
            key_flags.append(True)
        elif key_b:
            combined_scores.append(sal_b)
            scopes.append("private" if (cards[i].get("private") or "").strip() else "share")
            key_flags.append(True)
        else:
            combined_scores.append(sal_a)
            scopes.append("share")
            key_flags.append(False)

    key_candidates = sorted(
        (i for i, is_k in enumerate(key_flags) if is_k),
        key=lambda i: (-combined_scores[i], cards[i].get("timestamp") or "", cards[i]["card_id"]),
    )
    if max_keys is not None:
        key_candidates = key_candidates[: max(0, int(max_keys))]
    pick_rank = {idx: rank for rank, idx in enumerate(key_candidates, 1)}

    return [
        {
            "card_id": cards[i]["card_id"],
            "salience": float(combined_scores[i]),
            "is_key": 1 if i in pick_rank else 0,
            "key_scope": scopes[i],
            "pick_round": pick_rank.get(i),
            "cluster_size": n,
        }
        for i in range(n)
    ]
