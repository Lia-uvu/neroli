"""Offline Jev NONE-sentinel zero-sum peeling for per-card salience scoring."""
from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from config import MEMORY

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


def candidate_clusters(
    conn: sqlite3.Connection,
    *,
    min_size: int = 4,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Return primary leaf clusters needing salience scoring, newest activity first."""
    rows = conn.execute(
        f"""
        SELECT cl.cluster_id,
               cl.summary,
               COUNT(cm.card_id) AS size,
               MAX(c.timestamp) AS last_ts,
               SUM(CASE WHEN cs.card_id IS NULL THEN 1 ELSE 0 END) AS missing_count
        FROM clusters cl
        JOIN cluster_members cm ON cm.cluster_id = cl.cluster_id AND cm.role = 'primary'
        JOIN cards c ON c.card_id = cm.card_id
        LEFT JOIN card_salience cs ON cs.card_id = cm.card_id
        WHERE cl.cluster_id NOT IN (
            SELECT DISTINCT parent_cluster_id
            FROM clusters
            WHERE parent_cluster_id IS NOT NULL
        )
        GROUP BY cl.cluster_id
        HAVING COUNT(cm.card_id) >= ?
        {"" if force else "AND SUM(CASE WHEN cs.card_id IS NULL THEN 1 ELSE 0 END) > 0"}
        ORDER BY MAX(c.timestamp) DESC, cl.cluster_id ASC
        """,
        (min_size,),
    ).fetchall()
    return [
        {
            "cluster_id": r["cluster_id"],
            "summary": r["summary"] or "",
            "size": int(r["size"]),
            "last_ts": r["last_ts"] or "",
            "missing_count": int(r["missing_count"]),
        }
        for r in rows
    ]


def load_cluster_cards(conn: sqlite3.Connection, cluster_id: str) -> list[dict[str, Any]]:
    """Load primary member cards of one leaf cluster in chronological order."""
    rows = conn.execute(
        """
        SELECT c.card_id, c.timestamp, c.room, c.headline, c.share, c.private
        FROM cluster_members cm
        JOIN cards c ON c.card_id = cm.card_id
        WHERE cm.cluster_id = ? AND cm.role = 'primary'
        ORDER BY c.timestamp ASC, c.card_id ASC
        """,
        (cluster_id,),
    ).fetchall()
    return [
        {
            "card_id": r["card_id"],
            "timestamp": r["timestamp"] or "",
            "room": r["room"] or "",
            "headline": r["headline"] or "",
            "share": r["share"] or "",
            "private": r["private"] or "",
        }
        for r in rows
    ]


def _log_odds(p_card: float, p_none: float) -> float:
    return math.log(max(p_card, 1e-6) / max(p_none, 1e-6))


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


def upsert_salience(
    conn: sqlite3.Connection,
    records: Sequence[dict[str, Any]],
    *,
    model_name: str,
) -> int:
    if not records:
        return 0
    conn.executemany(
        """
        INSERT INTO card_salience
          (card_id, salience, is_key, key_scope, pick_round, cluster_size, model, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(card_id) DO UPDATE SET
          salience = excluded.salience,
          is_key = excluded.is_key,
          key_scope = excluded.key_scope,
          pick_round = excluded.pick_round,
          cluster_size = excluded.cluster_size,
          model = excluded.model,
          updated_at = CURRENT_TIMESTAMP
        """,
        [
            (
                r["card_id"],
                float(r["salience"]),
                int(r["is_key"]),
                r.get("key_scope") or "share",
                r["pick_round"],
                int(r["cluster_size"]),
                model_name,
            )
            for r in records
        ],
    )
    conn.commit()
    return len(records)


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
    render_fn: Callable[..., Any] | None = None,
    answer_str: str | None = None,
) -> str | None:
    """Probe ``llm2jev.prompt.render`` once to extract the constant chat-template suffix."""
    if len(labels) < 2:
        return None
    if render_fn is None or answer_str is None:
        from llm2jev.prompt import ANSWER, render

        render_fn = render_fn or render
        answer_str = ANSWER if answer_str is None else answer_str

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
    """Format a cluster's chronological card timeline (headline + truncated share, never private)."""
    lines = [
        f"下面是一条按时间正序排列的事件线（共 {len(cards)} 张记忆卡，主题词：{cluster_summary}）："
    ]
    for idx, c in enumerate(cards, 1):
        s = _normalize_excerpt(c.get("share"), 140)
        ts = (c.get("timestamp") or "")[:10]
        header = f"[{idx}] {ts} ({c.get('room', '')}) {c.get('headline', '')}"
        lines.append(f"{header}｜{s}" if s else header)
    return "\n".join(lines)


def format_cluster_state_private(cluster_summary: str, cards: Sequence[dict[str, Any]]) -> str:
    """Format a cluster's chronological timeline with headline + private excerpts for Axis B."""
    lines = [
        f"下面是一条按时间正序排列的事件线（共 {len(cards)} 张记忆卡，主题词：{cluster_summary}）："
    ]
    for idx, c in enumerate(cards, 1):
        p = _normalize_excerpt(c.get("private"), 200)
        ts = (c.get("timestamp") or "")[:10]
        header = f"[{idx}] {ts} ({c.get('room', '')}) {c.get('headline', '')}"
        lines.append(f"{header}｜private: {p}" if p else header)
    return "\n".join(lines)


def _load_dotenv() -> None:
    env_file = MEMORY / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _logsumexp(vals: Sequence[float]) -> float:
    m = max(vals)
    return m + math.log(sum(math.exp(v - m) for v in vals))


def cluster_fingerprint(
    cards: Sequence[dict[str, Any]],
    *,
    model_name: str,
    key_threshold: float,
    max_keys: int | None = None,
) -> str:
    """Compute a stable SHA-1 fingerprint over cluster members and scoring parameters."""
    payload = {
        "scoring": "dual-axis-v1",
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


class ApiNoulScorer:
    """API-backed dual-axis (Axis A public milestone + Axis B private crisis) Yes/No log-odds scorer."""

    _RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504, 522, 524})

    _SYSTEM_HEADER_A = (
        "你是一个严格、克制的记忆时间线分析器。你需要判断某张记忆卡是否属于整条事件线中的"
        "核心决定、方向/架构拐点、明确约定、首次跑通或重要收尾，而不是常规过程、日常重复或细枝末节。"
        "如果整条线偏日常流水账、没有这类里程碑，请全部判断为 No。请只输出 Yes 或 No，不要输出其他任何内容。\n\n"
    )

    _SYSTEM_HEADER_B = (
        "你是一个严格、克制的记忆时间线分析器。你需要判断某张记忆卡的 private 内容是否包含"
        "严重情绪危机、自伤/轻生信号、或重大安全/现实冲击。"
        "注意：同类严重危机多次出现仍算 Yes，不按日常重复压低；"
        "但普通情绪低落、日常吐槽、亲密互动、消费纠结、轻微烦躁一律判断为 No。"
        "如果整条线都没有这类严重危机或重大冲击，请全部判断为 No。请只输出 Yes 或 No，不要输出其他任何内容。\n\n"
    )

    def __init__(
        self,
        model: str = "deepseek-flash",
        *,
        base_url: str = "https://api.deepseek.com/v1",
        api_key_env: str = "DEEPSEEK_API_KEY",
        api_key: str | None = None,
        temperature: float = 1.0,
        top_logprobs: int = 20,
        thinking_disabled: bool = True,
        timeout: float = 30.0,
        max_workers: int = 4,
        max_retries: int = 2,
        backoff_base: float = 1.0,
    ) -> None:
        _load_dotenv()
        resolved_key = api_key if api_key is not None else os.environ.get(api_key_env, "")
        if not resolved_key:
            raise RuntimeError(f"missing API key env var {api_key_env!r} for salience scoring")
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = resolved_key
        self.temperature = float(temperature)
        self.top_logprobs = int(top_logprobs)
        self.thinking_disabled = bool(thinking_disabled)
        self.timeout = float(timeout)
        self.max_workers = max(1, int(max_workers))
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = float(backoff_base)
        self._lock = threading.Lock()
        self.calls = 0
        self.prompt_tokens = 0
        self.cache_hit_tokens = 0

    def __enter__(self) -> ApiNoulScorer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        return None

    @classmethod
    def _system_prompt_a(cls, cluster_summary: str, cards: Sequence[dict[str, Any]]) -> str:
        return cls._SYSTEM_HEADER_A + format_cluster_state(cluster_summary, cards)

    @classmethod
    def _system_prompt_b(cls, cluster_summary: str, cards: Sequence[dict[str, Any]]) -> str:
        return cls._SYSTEM_HEADER_B + format_cluster_state_private(cluster_summary, cards)

    @staticmethod
    def _user_prompt_a(idx: int, card: dict[str, Any]) -> str:
        ts = (card.get("timestamp") or "")[:10]
        hl = card.get("headline") or ""
        return (
            f"请判断卡片 [{idx}]（{ts}：{hl}）是否属于整条事件线中的核心决定、方向拐点、明确约定或重要收尾？"
            "只回答 Yes 或 No。"
        )

    @staticmethod
    def _user_prompt_b(idx: int, card: dict[str, Any]) -> str:
        ts = (card.get("timestamp") or "")[:10]
        hl = card.get("headline") or ""
        return (
            f"请判断卡片 [{idx}]（{ts}：{hl}）的 private 内容是否包含严重情绪危机、自伤/轻生信号或重大安全/现实冲击？"
            "只回答 Yes 或 No。"
        )

    def _post_json(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(
                f"{self.base_url}/chat/completions", data=body, headers=headers
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace").strip()[:400]
                except Exception:
                    pass
                if exc.code in self._RETRYABLE_STATUS and attempt < self.max_retries:
                    time.sleep(self.backoff_base * (2**attempt))
                    continue
                raise RuntimeError(
                    f"salience API failed with HTTP {exc.code} (model={self.model}): {detail or exc.reason}"
                ) from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if attempt < self.max_retries:
                    time.sleep(self.backoff_base * (2**attempt))
                    continue
                raise RuntimeError(
                    f"salience API request failed (model={self.model}): {exc}"
                ) from exc
        raise AssertionError("unreachable")

    @staticmethod
    def extract_log_odds(resp: dict[str, Any]) -> tuple[float, int, int]:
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

    def _score_one_card(
        self,
        sys_prompt: str,
        user_prompt: str,
    ) -> float:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": 1,
            "temperature": self.temperature,
            "logprobs": True,
            "top_logprobs": self.top_logprobs,
        }
        if self.thinking_disabled:
            payload["thinking"] = {"type": "disabled"}
        resp = self._post_json(payload)
        lo, p_toks, h_toks = self.extract_log_odds(resp)
        with self._lock:
            self.calls += 1
            self.prompt_tokens += p_toks
            self.cache_hit_tokens += h_toks
        return lo

    def _score_axis(
        self,
        sys_prompt: str,
        indices: Sequence[int],
        cards: Sequence[dict[str, Any]],
        prompt_fn: Callable[[int, dict[str, Any]], str],
    ) -> dict[int, float]:
        if not indices:
            return {}
        out: dict[int, float] = {}
        first = indices[0]
        # Warm up prefix cache on the first card before fanning out remaining cards.
        out[first] = self._score_one_card(sys_prompt, prompt_fn(first + 1, cards[first]))
        rest = indices[1:]
        if rest:
            if self.max_workers == 1:
                for idx in rest:
                    out[idx] = self._score_one_card(sys_prompt, prompt_fn(idx + 1, cards[idx]))
            else:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(self.max_workers, len(rest))
                ) as pool:
                    futs = {
                        pool.submit(
                            self._score_one_card,
                            sys_prompt,
                            prompt_fn(idx + 1, cards[idx]),
                        ): idx
                        for idx in rest
                    }
                    for fut in concurrent.futures.as_completed(futs):
                        out[futs[fut]] = fut.result()
        return out

    def score_cluster(
        self,
        cluster_summary: str,
        cards: Sequence[dict[str, Any]],
        *,
        key_threshold: float = 1.0,
        max_keys: int | None = None,
    ) -> list[dict[str, Any]]:
        """Score one cluster on Axis A (public milestones) and Axis B (private crises)."""
        n = len(cards)
        if n == 0:
            return []
        sys_a = self._system_prompt_a(cluster_summary, cards)
        scores_a = self._score_axis(sys_a, list(range(n)), cards, self._user_prompt_a)

        priv_indices = [i for i, c in enumerate(cards) if (c.get("private") or "").strip()]
        scores_b: dict[int, float] = {}
        if priv_indices:
            sys_b = self._system_prompt_b(cluster_summary, cards)
            scores_b = self._score_axis(sys_b, priv_indices, cards, self._user_prompt_b)

        combined_scores: list[float] = []
        scopes: list[str] = []
        key_flags: list[bool] = []
        for i in range(n):
            sal_a = scores_a[i]
            sal_b = scores_b.get(i)
            key_a = sal_a >= key_threshold
            key_b = sal_b is not None and sal_b >= key_threshold
            if key_a:
                combined_scores.append(max(sal_a, sal_b) if sal_b is not None else sal_a)
                scopes.append("share")
                key_flags.append(True)
            elif key_b:
                assert sal_b is not None
                combined_scores.append(sal_b)
                scopes.append("private")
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


class MlxSentinelScorer:
    """In-process MLX Jev scorer with bounded cache, backbone-only prefill, and zero-copy rollback."""

    def __init__(
        self,
        model_path: str,
        *,
        temperature: float = 1.0,
        cache_limit_mb: int = 64,
        prefill_step_size: int | None = 3072,
    ) -> None:
        import mlx.core as mx
        from mlx_lm import load
        from mlx_lm.models.cache import make_prompt_cache
        from llm2jev.prompt import ANSWER, find_labels, render
        from llm2jev.scoring import softmax

        self.model_path = model_path
        self.temperature = temperature
        self.cache_limit_mb = cache_limit_mb
        self.prefill_step_size = prefill_step_size

        self._mx = mx
        self._make_prompt_cache = make_prompt_cache
        self._render = render
        self._answer = ANSWER
        self._softmax = softmax

        self._prev_cache_limit: int | None = None
        if cache_limit_mb is not None and cache_limit_mb > 0 and hasattr(mx, "set_cache_limit"):
            self._prev_cache_limit = mx.set_cache_limit(int(cache_limit_mb) * 1024 * 1024)

        self.model, tok_wrap = load(model_path)
        inner_tok = getattr(tok_wrap, "_tokenizer", tok_wrap)
        if hasattr(inner_tok, "apply_chat_template"):
            self.proc = inner_tok
        else:
            from transformers import AutoTokenizer

            self.proc = AutoTokenizer.from_pretrained(model_path)

        _, probe, _ = render(self.proc, "x", {"q": {"type": "noul"}}, ["A", "B"], "chat")
        self.labels, self.label_ids = find_labels(self.proc, probe["q"][0])
        self._label_ids_mx = mx.array(self.label_ids)
        self._backbone, self._head_fn = resolve_backbone_and_head(self.model)
        self._ending = extract_chat_ending(
            self.proc, self.labels, render_fn=render, answer_str=ANSWER
        )

        self._cached_key: Any = None
        self._cached_state: str = ""
        self._cached_prefix: str = ""
        self._base_cache: list[Any] | None = None
        self._base_snapshot: list[tuple[Any, ...]] | None = None

    def __enter__(self) -> MlxSentinelScorer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @staticmethod
    def _format_state(cluster_summary: str, cards: Sequence[dict[str, Any]]) -> str:
        return format_cluster_state(cluster_summary, cards)

    @staticmethod
    def _cluster_key(cluster_summary: str, cards: Sequence[dict[str, Any]]) -> tuple[Any, ...]:
        return (
            cluster_summary,
            tuple(
                (
                    c.get("card_id", ""),
                    c.get("timestamp", ""),
                    c.get("room", ""),
                    c.get("headline", ""),
                    c.get("share", ""),
                    c.get("private", ""),
                )
                for c in cards
            ),
        )

    def _forward_tokens(
        self,
        toks: list[int],
        cache: list[Any],
        *,
        need_last: bool,
    ) -> Any:
        mx = self._mx
        runner = self._backbone if self._backbone is not None else self.model
        step = self.prefill_step_size
        n = len(toks)

        if step is None or step <= 0 or n <= step:
            out = runner(mx.array([toks]), cache=cache)
            if need_last:
                return out[:, -1:, :]
            mx.eval([c.state for c in cache])
            return None

        last_out = None
        for i in range(0, n, step):
            chunk = mx.array([toks[i : i + step]])
            out = runner(chunk, cache=cache)
            if i + step >= n:
                if need_last:
                    last_out = out[:, -1:, :]
                else:
                    mx.eval([c.state for c in cache])
            else:
                mx.eval([c.state for c in cache])
        return last_out

    def _ensure_prefix_cache(
        self,
        cluster_summary: str,
        cards: Sequence[dict[str, Any]],
    ) -> None:
        key = self._cluster_key(cluster_summary, cards)
        if (
            self._cached_key == key
            and self._base_cache is not None
            and self._base_snapshot is not None
        ):
            return

        # Release previous cluster arrays before allocating the next cache.
        self._base_cache = None
        self._base_snapshot = None
        self._cached_key = None

        state = self._format_state(cluster_summary, cards)
        prefix, _, _ = self._render(
            self.proc, state, {"q": {"type": "noul"}}, self.labels, "chat"
        )
        p_toks = self.proc.encode(prefix, add_special_tokens=False)
        cache = self._make_prompt_cache(self.model)
        self._forward_tokens(p_toks, cache, need_last=False)

        self._cached_key = key
        self._cached_state = state
        self._cached_prefix = prefix
        self._base_cache = cache
        self._base_snapshot = snapshot_cache(cache)

    def release_cache(self) -> None:
        """Drop per-cluster cached tensors and clear MLX free-buffer cache."""
        self._cached_key = None
        self._cached_state = ""
        self._cached_prefix = ""
        self._base_cache = None
        self._base_snapshot = None
        if hasattr(self._mx, "clear_cache"):
            self._mx.clear_cache()

    def close(self) -> None:
        """Release cached arrays and restore previous MLX cache limit if available."""
        self.release_cache()
        if self._prev_cache_limit is not None and hasattr(self._mx, "set_cache_limit"):
            self._mx.set_cache_limit(self._prev_cache_limit)
            self._prev_cache_limit = None

    def __call__(
        self,
        cluster_summary: str,
        cards: Sequence[dict[str, Any]],
        picked: list[int],
        remaining: list[int],
        round_no: int,
    ) -> dict[str, float]:
        mx = self._mx
        self._ensure_prefix_cache(cluster_summary, cards)
        assert self._base_cache is not None and self._base_snapshot is not None

        restore_cache(self._base_cache, self._base_snapshot)

        crit: dict[str, str] = {"NONE": NONE_CRITERION}
        budget = len(self.labels) - 1
        for idx in remaining[:budget]:
            c = cards[idx - 1]
            crit[f"c{idx}"] = (
                f"卡片 [{idx}]（{(c.get('timestamp') or '')[:10]}）：{(c.get('headline') or '')[:45]}"
            )

        if round_no == 1:
            instr = ROUND1_INSTRUCTION
        else:
            picked_str = "、".join(f"[{p}]" for p in picked)
            instr = (
                f"已选出的关键转折点：{picked_str}。在其余未选卡片中，是否还有另一个同样关键、"
                "不可替代的转折点/里程碑？如果剩下的只是常规推进或日常重复，请选 NONE："
            )

        if self._ending is not None:
            suffix_text, keys = build_choice_suffix(
                instr, crit, self.labels, self._ending, self._answer
            )
        else:
            q = {"pick": {"type": "choice", "instructions": instr, "criteria": crit}}
            _, prompts, _ = self._render(
                self.proc, self._cached_state, q, self.labels, "chat"
            )
            full_text, keys = prompts["pick"]
            suffix_text = full_text[len(self._cached_prefix) :]

        s_toks = self.proc.encode(suffix_text, add_special_tokens=False)
        try:
            last_out = self._forward_tokens(s_toks, self._base_cache, need_last=True)

            if self._backbone is not None and self._head_fn is not None:
                raw_logits = self._head_fn(last_out)
            else:
                raw_logits = last_out

            label_logits = raw_logits[0, 0].astype(mx.float32)[
                self._label_ids_mx[: len(keys)]
            ]
            mx.eval(label_logits)
            probs = self._softmax(label_logits.tolist(), self.temperature)
            return dict(zip(keys, probs))
        finally:
            # Drop lazy suffix computation graphs immediately after evaluating logits.
            restore_cache(self._base_cache, self._base_snapshot)


def prune_stale_salience(conn: sqlite3.Connection, keep_card_ids: Sequence[str]) -> int:
    """Remove card_salience rows for cards no longer in any scored leaf cluster."""
    unique_ids = sorted(set(keep_card_ids))
    if not unique_ids:
        cur = conn.execute("DELETE FROM card_salience")
        conn.commit()
        return int(cur.rowcount)
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _salience_keep (card_id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _salience_keep")
    conn.executemany(
        "INSERT OR IGNORE INTO _salience_keep (card_id) VALUES (?)",
        [(cid,) for cid in unique_ids],
    )
    cur = conn.execute(
        "DELETE FROM card_salience WHERE card_id NOT IN (SELECT card_id FROM _salience_keep)"
    )
    conn.execute("DROP TABLE _salience_keep")
    conn.commit()
    return int(cur.rowcount)


def _load_fingerprints(path: Path | None) -> dict[str, str]:
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_fingerprints(path: Path | None, fps: dict[str, str]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(fps, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _scored_card_models(conn: sqlite3.Connection, card_ids: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    unique = list(dict.fromkeys(card_ids))
    for i in range(0, len(unique), 900):
        chunk = unique[i : i + 900]
        ph = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"SELECT card_id, model FROM card_salience WHERE card_id IN ({ph})", chunk
        ).fetchall():
            out[r["card_id"]] = r["model"] or ""
    return out


def score_clusters(
    conn: sqlite3.Connection,
    scorer: Any,
    *,
    min_size: int = 4,
    max_rounds: int = 5,
    limit: int | None = None,
    force: bool = False,
    model_name: str = "",
    key_threshold: float = 1.0,
    changed_only: bool = False,
    fingerprint_path: Path | None = None,
    cluster_workers: int = 1,
) -> dict[str, int]:
    """Score leaf clusters and persist to card_salience.

    Supports both per-card ``score_cluster`` scorers (e.g. ``ApiNoulScorer``)
    and legacy ``peel_cluster_salience`` callables (e.g. ``MlxSentinelScorer``).
    In ``changed_only`` mode (or unbounded ``force=True``), stale rows whose
    cards moved out of valid leaves are pruned once all clusters complete.
    """
    effective_limit = limit if (limit is not None and limit > 0) else None
    targets = candidate_clusters(conn, min_size=min_size, force=(force or changed_only))

    all_plans = [
        (target["cluster_id"], target["summary"], load_cluster_cards(conn, target["cluster_id"]))
        for target in targets
    ]
    valid_plans = [
        (cid, summary, cards) for cid, summary, cards in all_plans if len(cards) >= min_size
    ]
    all_valid_card_ids = [c["card_id"] for _cid, _s, cards in valid_plans for c in cards]

    use_cluster_api = hasattr(scorer, "score_cluster")
    fp_max_keys = None if use_cluster_api else max_rounds

    saved_fps = _load_fingerprints(fingerprint_path) if fingerprint_path is not None else {}
    existing_models = _scored_card_models(conn, all_valid_card_ids) if changed_only else {}

    clusters_skipped = 0
    work_items: list[tuple[str, str, list[dict[str, Any]], str]] = []
    current_fps: dict[str, str] = {}
    for cid, summary, cards in valid_plans:
        fp = cluster_fingerprint(
            cards, model_name=model_name, key_threshold=key_threshold, max_keys=fp_max_keys
        )
        current_fps[fp] = cid
        if changed_only and not force:
            all_current = all(existing_models.get(c["card_id"]) == model_name for c in cards)
            if all_current and fp in saved_fps:
                clusters_skipped += 1
                continue
        work_items.append((cid, summary, cards, fp))

    if effective_limit is not None:
        work_items = work_items[:effective_limit]

    def _run_one(item: tuple[str, str, list[dict[str, Any]], str]) -> tuple[str, str, list[dict[str, Any]]]:
        cid, summary, cards, fp = item
        if use_cluster_api:
            recs = scorer.score_cluster(
                summary, cards, key_threshold=key_threshold
            )
        else:
            recs = peel_cluster_salience(summary, cards, scorer, max_rounds=max_rounds)
        return cid, fp, recs

    clusters_done = 0
    cards_scored = 0
    key_cards = 0
    scored_fps: dict[str, str] = {}
    completed_all = False

    try:
        workers = max(1, int(cluster_workers)) if use_cluster_api else 1
        if workers == 1 or len(work_items) <= 1:
            for item in work_items:
                cid, fp, recs = _run_one(item)
                upsert_salience(conn, recs, model_name=model_name)
                clusters_done += 1
                cards_scored += len(recs)
                key_cards += sum(1 for r in recs if r["is_key"])
                scored_fps[fp] = cid
        else:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(workers, len(work_items))
            ) as pool:
                futs = [pool.submit(_run_one, item) for item in work_items]
                for fut in concurrent.futures.as_completed(futs):
                    cid, fp, recs = fut.result()
                    upsert_salience(conn, recs, model_name=model_name)
                    clusters_done += 1
                    cards_scored += len(recs)
                    key_cards += sum(1 for r in recs if r["is_key"])
                    scored_fps[fp] = cid
        completed_all = True
    finally:
        if hasattr(scorer, "release_cache"):
            scorer.release_cache()
        if fingerprint_path is not None and (changed_only or force) and (scored_fps or completed_all):
            base_fps = (
                {fp: cid for fp, cid in saved_fps.items() if fp in current_fps}
                if (completed_all and effective_limit is None)
                else dict(saved_fps)
            )
            base_fps.update(scored_fps)
            _save_fingerprints(fingerprint_path, base_fps)

    pruned_stale = 0
    if (force or changed_only) and effective_limit is None:
        pruned_stale = prune_stale_salience(conn, all_valid_card_ids)

    out = {
        "clusters_scored": clusters_done,
        "cards_scored": cards_scored,
        "key_cards": key_cards,
        "pruned_stale": pruned_stale,
    }
    if changed_only:
        out["clusters_skipped"] = clusters_skipped
    return out
