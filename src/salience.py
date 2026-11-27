"""Offline Jev NONE-sentinel zero-sum peeling for per-card salience scoring."""
from __future__ import annotations

import copy
import math
import sqlite3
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
        SELECT c.card_id, c.timestamp, c.room, c.headline, c.share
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
          (card_id, salience, is_key, pick_round, cluster_size, model, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(card_id) DO UPDATE SET
          salience = excluded.salience,
          is_key = excluded.is_key,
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
        lines = [
            f"下面是一条按时间正序排列的事件线（共 {len(cards)} 张记忆卡，主题词：{cluster_summary}）："
        ]
        for idx, c in enumerate(cards, 1):
            s = " ".join((c.get("share") or "").split())
            if len(s) > 140:
                s = s[:140] + "…"
            ts = (c.get("timestamp") or "")[:10]
            lines.append(f"[{idx}] {ts} ({c.get('room', '')}) {c.get('headline', '')}｜{s}")
        return "\n".join(lines)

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


def score_clusters(
    conn: sqlite3.Connection,
    scorer: ScorerFn,
    *,
    min_size: int = 4,
    max_rounds: int = 5,
    limit: int | None = None,
    force: bool = False,
    model_name: str = "",
) -> dict[str, int]:
    """Score leaf clusters via NONE-sentinel peeling and persist to card_salience.

    Snapshots target leaf clusters and their card payloads up front before scoring
    so a concurrent index rebuild during long MLX inference cannot corrupt the run.
    Full unbounded passes (``force=True`` with no limit) also prune stale rows
    whose cards moved out of valid leaves once all clusters complete.
    """
    effective_limit = limit if (limit is not None and limit > 0) else None
    targets = candidate_clusters(conn, min_size=min_size, force=force)
    if effective_limit is not None:
        targets = targets[:effective_limit]

    plans = [
        (target["summary"], load_cluster_cards(conn, target["cluster_id"]))
        for target in targets
    ]

    clusters_done = 0
    cards_scored = 0
    key_cards = 0
    scored_card_ids: list[str] = []
    try:
        for summary, cards in plans:
            if len(cards) < min_size:
                continue
            recs = peel_cluster_salience(
                summary, cards, scorer, max_rounds=max_rounds
            )
            upsert_salience(conn, recs, model_name=model_name)
            clusters_done += 1
            cards_scored += len(recs)
            key_cards += sum(1 for r in recs if r["is_key"])
            scored_card_ids.extend(r["card_id"] for r in recs)
    finally:
        if hasattr(scorer, "release_cache"):
            scorer.release_cache()

    pruned_stale = 0
    if force and effective_limit is None:
        pruned_stale = prune_stale_salience(conn, scored_card_ids)

    return {
        "clusters_scored": clusters_done,
        "cards_scored": cards_scored,
        "key_cards": key_cards,
        "pruned_stale": pruned_stale,
    }
