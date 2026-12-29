"""Pure, side-effect-free core logic for Neroli runtime pointer injection.

Handles prompt noise filtering, recency exclusion, change-based debounce,
turn-cooldown ledger transitions, DeepSeek gate prompt/parser, and ultra-light
pointer formatting. Contains zero disk, SQLite, or network I/O.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import re
from typing import Any

_FILLER_REPLIES: frozenset[str] = frozenset({
    "ok", "okay", "yes", "no", "hi", "hey", "bye", "thx", "thanks",
    "好的", "好", "嗯", "嗯嗯", "哈哈", "哈哈哈", "哈哈哈哈", "收到",
    "谢谢", "晚安", "早安", "哦", "噢", "好吧", "可以", "行", "懂了",
    "知道了", "没事", "不用", "继续", "来吧", "走吧", "拜拜",
})

_NON_CONTENT_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_ADDITIONAL_METADATA_RE = re.compile(
    r"\s*<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>\s*$",
    re.DOTALL,
)
_WHITESPACE_RE = re.compile(r"\s+")

GATE_SYSTEM_PROMPT = (
    "You are a strict relevance gate for implicit historical memory recall "
    "(unknown unknowns). The preceding chat turns provide the recent ongoing "
    "conversation context (both user and assistant messages). The final user "
    "turn appends a list of candidate historical memory cards (with card_id, "
    "date, room, cluster, headline, optional tags, and visible body). Pick "
    "ONLY cards containing a concrete forgotten precedent, prior decision, or "
    "non-obvious blind spot directly relevant to the ongoing conversation as "
    "a whole—not just an isolated keyword.\n"
    "Rules:\n"
    "- Return ONLY a valid JSON object: {\"ids\": [\"...\"]}.\n"
    "- Select 0 to max_inject card_ids, strictly from the provided candidates.\n"
    "- Judge relevance against the full recent conversation context, resolving "
    "pronouns, follow-ups, and ellipses from earlier turns.\n"
    "- Do NOT select coding, debugging, refactoring, commit, CLI, test, or "
    "software-engineering implementation log cards (e.g., bug fixes, code edits, "
    "repo maintenance, pipeline/script tweaks). The user invokes explicit recall "
    "when coding; implicit runtime hints are strictly for non-coding context "
    "(personal life, feelings, relationships, preferences, ideas, and open "
    "discussions).\n"
    "- Do NOT select loosely related cards just because a generic term or noun "
    "was mentioned in passing.\n"
    "- Prefer {\"ids\": []} over weak, tangential, or generic keyword matches.\n"
    "- Never invent IDs and never output prose or explanations."
)

JEV_SYSTEM_PROMPT = (
    "You are a strict relevance gate for implicit historical memory recall "
    "(unknown unknowns). The preceding chat turns provide the recent ongoing "
    "conversation context (both user and assistant messages). The final user "
    "turn appends ONE candidate historical memory card.\n"
    "Judge whether this card contains a concrete forgotten precedent, prior "
    "decision, or non-obvious blind spot directly relevant to the ongoing "
    "conversation as a whole (not just a passing keyword match).\n"
    "Reply with ONLY Yes or No."
)


@dataclass(frozen=True)
class ContextMessage:
    role: str
    text: str
    step_index: int = -1


@dataclass(frozen=True)
class RuntimeCandidate:
    card_id: str
    timestamp: str
    headline: str
    room: str
    cluster_id: str = ""
    score: float = 0.0
    body: str = ""
    tags: str = ""


@dataclass(frozen=True)
class RuntimeConfig:
    enabled: bool = True
    model_profile: str = "deepseek-flash-api"
    timeout_seconds: float = 2.5
    max_tokens: int = 80
    max_inject: int = 2
    candidate_limit: int = 6
    debounce_top_k: int = 5
    debounce_top_slots: int = 2
    cooldown_turns: int = 0
    rejected_cooldown_turns: int = 4
    same_cluster_breakthrough_rank: int = 2
    exclude_recent_hours: float = 24.0
    min_query_chars: int = 4
    window_turns: int = 4
    cache_max_turns: int = 8
    turn_decay: float = 0.65
    assistant_weight: float = 0.7
    msg_max_chars: int = 600
    recent_context_hours: float = 24.0
    recent_context_max_cards: int = 40
    gate_mode: str = "jev"
    jev_threshold: float = 1.0
    jev_top_logprobs: int = 20
    jev_temperature: float = 1.0
    jev_tail_grace_seconds: float = 0.35
    jev_min_done_for_grace: int = 4
    cluster_mute_ratio: float = 0.5
    sibling_expand_top_k: int = 3
    sibling_weight_decay: float = 0.7
    momentum_turns: int = 3
    momentum_decay: float = 0.65
    momentum_base_score: float = 0.65
    momentum_cluster_anchors: int = 2
    cooc_expand_top_k: int = 3
    cooc_min_count: int = 2
    cooc_generic_frac: float = 0.15
    cooc_weight_decay: float = 0.45
    muted_cards_file: str = ""
    structure_file: str = ""


@dataclass(frozen=True)
class CooccurrenceIndex:
    alias_to_canonical: Mapping[str, str]
    neighbors: Mapping[str, tuple[tuple[str, float], ...]]


@dataclass
class ConversationLedger:
    turn: int = 0
    last_step_count: int = 0
    context_anchor_step: int = -1
    last_top_ids: list[str] = field(default_factory=list)
    last_top_clusters: list[str] = field(default_factory=list)
    recent_context_snapshot: str = ""
    cooldown: dict[str, int] = field(default_factory=dict)
    rejected_cooldown: dict[str, int] = field(default_factory=dict)
    pruned_momentum: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn": self.turn,
            "last_step_count": self.last_step_count,
            "context_anchor_step": self.context_anchor_step,
            "last_top_ids": list(self.last_top_ids),
            "last_top_clusters": list(self.last_top_clusters),
            "recent_context_snapshot": self.recent_context_snapshot,
            "cooldown": dict(self.cooldown),
            "rejected_cooldown": dict(self.rejected_cooldown),
            "pruned_momentum": list(self.pruned_momentum),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ConversationLedger:
        if not isinstance(raw, dict):
            return cls()
        turn = raw.get("turn", 0)
        last_step_count = raw.get("last_step_count", 0)
        context_anchor_step = raw.get("context_anchor_step", -1)
        last_top_ids = raw.get("last_top_ids", [])
        last_top_clusters = raw.get("last_top_clusters", [])
        recent_snapshot_raw = raw.get("recent_context_snapshot", "")
        recent_context_snapshot = recent_snapshot_raw if isinstance(recent_snapshot_raw, str) else ""
        cooldown_raw = raw.get("cooldown", {})
        cooldown: dict[str, int] = {}
        if isinstance(cooldown_raw, dict):
            for k, v in cooldown_raw.items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
                    cooldown[k] = v
        rejected_raw = raw.get("rejected_cooldown", {})
        rejected_cooldown: dict[str, int] = {}
        if isinstance(rejected_raw, dict):
            for k, v in rejected_raw.items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
                    rejected_cooldown[k] = v
        pruned_raw = raw.get("pruned_momentum", [])
        pruned_momentum = (
            [str(x) for x in pruned_raw if isinstance(x, str) and x]
            if isinstance(pruned_raw, list)
            else []
        )
        return cls(
            turn=turn if isinstance(turn, int) and not isinstance(turn, bool) and turn >= 0 else 0,
            last_step_count=(
                last_step_count
                if isinstance(last_step_count, int) and not isinstance(last_step_count, bool) and last_step_count >= 0
                else 0
            ),
            context_anchor_step=(
                context_anchor_step
                if isinstance(context_anchor_step, int)
                and not isinstance(context_anchor_step, bool)
                and context_anchor_step >= -1
                else -1
            ),
            last_top_ids=[str(x) for x in last_top_ids if isinstance(x, str)] if isinstance(last_top_ids, list) else [],
            last_top_clusters=(
                [str(x) for x in last_top_clusters if isinstance(x, str)]
                if isinstance(last_top_clusters, list)
                else []
            ),
            recent_context_snapshot=recent_context_snapshot,
            cooldown=cooldown,
            rejected_cooldown=rejected_cooldown,
            pruned_momentum=pruned_momentum,
        )


def parse_runtime_config(settings: dict[str, Any]) -> RuntimeConfig:
    sec = settings.get("runtime_inject") if isinstance(settings, dict) else None
    if not isinstance(sec, dict):
        return RuntimeConfig()
    defaults = RuntimeConfig()

    def _bool(key: str, default: bool) -> bool:
        val = sec.get(key, default)
        return val if isinstance(val, bool) else default

    def _int(key: str, default: int, *, minimum: int = 0) -> int:
        val = sec.get(key, default)
        if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
            return val
        return default

    def _float(
        key: str,
        default: float,
        *,
        minimum: float | None = 0.0,
        maximum: float | None = None,
        exclusive_min: bool = False,
    ) -> float:
        val = sec.get(key, default)
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            return default
        fval = float(val)
        if not math.isfinite(fval):
            return default
        if minimum is not None:
            if exclusive_min:
                if fval <= minimum:
                    return default
            elif fval < minimum:
                return default
        if maximum is not None and fval > maximum:
            return default
        return fval

    raw_profile = sec.get("model_profile")
    profile = raw_profile.strip() if isinstance(raw_profile, str) and raw_profile.strip() else defaults.model_profile

    raw_mode = sec.get("gate_mode")
    gate_mode = (
        raw_mode.strip().lower()
        if isinstance(raw_mode, str) and raw_mode.strip().lower() in {"jev", "json"}
        else defaults.gate_mode
    )

    raw_muted_file = sec.get("muted_cards_file")
    muted_cards_file = raw_muted_file.strip() if isinstance(raw_muted_file, str) else defaults.muted_cards_file

    if "structure_file" in sec:
        raw_structure_file = sec.get("structure_file")
        structure_file = raw_structure_file.strip() if isinstance(raw_structure_file, str) else ""
    else:
        last24_sec = settings.get("last24_summary") if isinstance(settings, dict) else None
        raw_fallback = last24_sec.get("structure_file") if isinstance(last24_sec, dict) else None
        structure_file = raw_fallback.strip() if isinstance(raw_fallback, str) else ""

    return RuntimeConfig(
        enabled=_bool("enabled", defaults.enabled),
        model_profile=profile,
        timeout_seconds=_float("timeout_seconds", defaults.timeout_seconds, minimum=0.1),
        max_tokens=_int("max_tokens", defaults.max_tokens, minimum=16),
        max_inject=_int("max_inject", defaults.max_inject, minimum=1),
        candidate_limit=_int("candidate_limit", defaults.candidate_limit, minimum=1),
        debounce_top_k=_int("debounce_top_k", defaults.debounce_top_k, minimum=1),
        debounce_top_slots=_int("debounce_top_slots", defaults.debounce_top_slots, minimum=1),
        cooldown_turns=_int("cooldown_turns", defaults.cooldown_turns, minimum=0),
        rejected_cooldown_turns=_int(
            "rejected_cooldown_turns", defaults.rejected_cooldown_turns, minimum=0
        ),
        same_cluster_breakthrough_rank=_int(
            "same_cluster_breakthrough_rank",
            defaults.same_cluster_breakthrough_rank,
            minimum=0,
        ),
        exclude_recent_hours=_float("exclude_recent_hours", defaults.exclude_recent_hours, minimum=0.0),
        min_query_chars=_int("min_query_chars", defaults.min_query_chars, minimum=1),
        window_turns=_int("window_turns", defaults.window_turns, minimum=1),
        cache_max_turns=_int("cache_max_turns", defaults.cache_max_turns, minimum=1),
        turn_decay=_float(
            "turn_decay",
            defaults.turn_decay,
            minimum=0.0,
            maximum=1.0,
            exclusive_min=True,
        ),
        assistant_weight=_float(
            "assistant_weight",
            defaults.assistant_weight,
            minimum=0.0,
            maximum=1.0,
        ),
        msg_max_chars=_int("msg_max_chars", defaults.msg_max_chars, minimum=64),
        recent_context_hours=_float(
            "recent_context_hours", defaults.recent_context_hours, minimum=0.0
        ),
        recent_context_max_cards=_int(
            "recent_context_max_cards", defaults.recent_context_max_cards, minimum=0
        ),
        gate_mode=gate_mode,
        jev_threshold=_float("jev_threshold", defaults.jev_threshold, minimum=None),
        jev_top_logprobs=_int("jev_top_logprobs", defaults.jev_top_logprobs, minimum=1),
        jev_temperature=_float(
            "jev_temperature",
            defaults.jev_temperature,
            minimum=0.0,
            maximum=2.0,
            exclusive_min=True,
        ),
        jev_tail_grace_seconds=_float(
            "jev_tail_grace_seconds", defaults.jev_tail_grace_seconds, minimum=0.0
        ),
        jev_min_done_for_grace=_int(
            "jev_min_done_for_grace", defaults.jev_min_done_for_grace, minimum=1
        ),
        cluster_mute_ratio=_float(
            "cluster_mute_ratio",
            defaults.cluster_mute_ratio,
            minimum=0.0,
            maximum=1.0,
            exclusive_min=True,
        ),
        sibling_expand_top_k=_int(
            "sibling_expand_top_k", defaults.sibling_expand_top_k, minimum=0
        ),
        sibling_weight_decay=_float(
            "sibling_weight_decay",
            defaults.sibling_weight_decay,
            minimum=0.0,
            maximum=1.0,
        ),
        momentum_turns=_int("momentum_turns", defaults.momentum_turns, minimum=0),
        momentum_decay=_float(
            "momentum_decay",
            defaults.momentum_decay,
            minimum=0.0,
            maximum=1.0,
            exclusive_min=True,
        ),
        momentum_base_score=_float(
            "momentum_base_score", defaults.momentum_base_score, minimum=0.0
        ),
        momentum_cluster_anchors=_int(
            "momentum_cluster_anchors", defaults.momentum_cluster_anchors, minimum=0
        ),
        cooc_expand_top_k=_int(
            "cooc_expand_top_k", defaults.cooc_expand_top_k, minimum=0
        ),
        cooc_min_count=_int(
            "cooc_min_count", defaults.cooc_min_count, minimum=1
        ),
        cooc_generic_frac=_float(
            "cooc_generic_frac",
            defaults.cooc_generic_frac,
            minimum=0.0,
            maximum=1.0,
            exclusive_min=True,
        ),
        cooc_weight_decay=_float(
            "cooc_weight_decay",
            defaults.cooc_weight_decay,
            minimum=0.0,
            maximum=1.0,
        ),
        muted_cards_file=muted_cards_file,
        structure_file=structure_file,
    )


def build_cooccurrence_index(
    card_term_rows: Sequence[tuple[str, str]],
    alias_rows: Sequence[tuple[str, str]] = (),
    *,
    n_cards: int,
    stop_terms: Collection[str] = (),
    min_count: int = 2,
    generic_frac: float = 0.15,
    max_neighbors_per_term: int = 8,
) -> CooccurrenceIndex:
    """Build a normalized tag/entity co-occurrence adjacency index from rows."""
    stop_norm = {
        t.strip().lower() for t in stop_terms if isinstance(t, str) and t.strip()
    }
    alias_map: dict[str, str] = {}
    for raw_alias, raw_canon in alias_rows:
        alias = (raw_alias or "").strip().lower()
        canon = (raw_canon or "").strip().lower()
        if not alias or not canon or alias in stop_norm or canon in stop_norm:
            continue
        alias_map[alias] = canon
        alias_map[canon] = canon

    by_card: dict[str, set[str]] = defaultdict(set)
    for raw_cid, raw_term in card_term_rows:
        cid = (raw_cid or "").strip()
        term = (raw_term or "").strip().lower()
        if not cid or not term or term in stop_norm:
            continue
        term = alias_map.get(term, term)
        if term in stop_norm:
            continue
        by_card[cid].add(term)

    df: dict[str, int] = defaultdict(int)
    for terms in by_card.values():
        for term in terms:
            df[term] += 1

    df_cap = max(20, int(generic_frac * n_cards)) if n_cards > 0 else 0
    cooc: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for terms in by_card.values():
        valid = [t for t in terms if df_cap <= 0 or df[t] <= df_cap]
        if len(valid) < 2:
            continue
        for i in range(len(valid)):
            a = valid[i]
            row_a = cooc[a]
            for j in range(i + 1, len(valid)):
                b = valid[j]
                row_a[b] += 1
                cooc[b][a] += 1

    min_c = max(1, min_count)
    neighbors: dict[str, tuple[tuple[str, float], ...]] = {}
    for term, nbr_counts in cooc.items():
        df_a = df[term]
        if df_a <= 0:
            continue
        scored: list[tuple[float, int, str]] = []
        for nb, cnt in nbr_counts.items():
            if cnt < min_c:
                continue
            df_b = df[nb]
            if df_b <= 0 or (df_cap > 0 and df_b > df_cap):
                continue
            score = (cnt / math.sqrt(df_a * df_b)) * math.log1p(cnt)
            scored.append((score, cnt, nb))
        if not scored:
            continue
        scored.sort(key=lambda item: (-round(item[0], 9), -item[1], item[2]))
        neighbors[term] = tuple(
            (nb, round(score, 6)) for score, _, nb in scored[:max_neighbors_per_term]
        )

    return CooccurrenceIndex(alias_to_canonical=alias_map, neighbors=neighbors)


def expand_cooccurrence_terms(
    index: CooccurrenceIndex,
    tokens: Sequence[str],
    *,
    raw_text: str = "",
    max_terms: int = 3,
) -> list[tuple[str, float]]:
    """Expand shallow tokens into top co-occurring terms using alias + neighbor graph."""
    if max_terms <= 0 or (not index.neighbors and not index.alias_to_canonical):
        return []

    lowered_raw = (raw_text or "").strip().lower()
    norm_tokens = [t.strip().lower() for t in tokens if isinstance(t, str) and t.strip()]

    lookup_keys: list[str] = []
    seen_keys: set[str] = set()
    for t in norm_tokens:
        if len(t) >= 2 and t not in seen_keys:
            lookup_keys.append(t)
            seen_keys.add(t)
    for i in range(len(norm_tokens) - 1):
        bigram = norm_tokens[i] + norm_tokens[i + 1]
        if len(bigram) >= 2 and bigram not in seen_keys:
            lookup_keys.append(bigram)
            seen_keys.add(bigram)

    seeds: list[str] = []
    seed_set: set[str] = set()
    alias_bonus: set[str] = set()
    for key in lookup_keys:
        in_alias = key in index.alias_to_canonical
        canonical = index.alias_to_canonical.get(key, key)
        if canonical in index.neighbors or in_alias:
            if canonical not in seed_set:
                seeds.append(canonical)
                seed_set.add(canonical)
            if in_alias and canonical != key and canonical not in lowered_raw:
                alias_bonus.add(canonical)

    if not seeds:
        return []

    scores: dict[str, float] = {}
    for seed in seeds:
        for nb, weight in index.neighbors.get(seed, ()):
            if nb in seed_set or (lowered_raw and nb in lowered_raw):
                continue
            scores[nb] = scores.get(nb, 0.0) + weight

    if alias_bonus:
        bonus_score = max(scores.values(), default=1.0) + 1.0
        for term in alias_bonus:
            scores[term] = max(scores.get(term, 0.0), bonus_score)

    if not scores:
        return []

    ranked = sorted(scores.items(), key=lambda item: (-round(item[1], 9), item[0]))
    return [(term, round(score, 6)) for term, score in ranked[:max_terms]]


def extract_user_request_text(raw: str) -> str:
    """Extract clean user prompt text from AGY USER_INPUT envelopes."""
    text = raw or ""
    match = _USER_REQUEST_RE.search(text)
    if match:
        return match.group(1).strip()
    return _ADDITIONAL_METADATA_RE.sub("", text).strip()


def merge_current_user_message(
    history: Sequence[ContextMessage],
    current_query: str,
) -> list[ContextMessage]:
    """Append ``current_query`` unless the tail history entry already matches it."""
    cleaned = [
        ContextMessage(role=m.role, text=m.text.strip(), step_index=m.step_index)
        for m in history
        if m.role in ("user", "assistant") and (m.text or "").strip()
    ]
    q_text = (current_query or "").strip()
    if not q_text:
        return cleaned
    q_norm = _WHITESPACE_RE.sub(" ", q_text)
    if cleaned and cleaned[-1].role == "user":
        last_norm = _WHITESPACE_RE.sub(" ", cleaned[-1].text)
        if last_norm == q_norm:
            return cleaned
    next_step = (cleaned[-1].step_index + 1) if (cleaned and cleaned[-1].step_index >= 0) else 0
    cleaned.append(ContextMessage(role="user", text=q_text, step_index=next_step))
    return cleaned


def slice_recent_turns(
    messages: Sequence[ContextMessage],
    max_turns: int,
) -> list[ContextMessage]:
    """Keep from the ``max_turns``-th most recent user message through the end."""
    if not messages or max_turns <= 0:
        return []
    user_indices = [i for i, m in enumerate(messages) if m.role == "user"]
    if not user_indices:
        return list(messages)
    start_idx = user_indices[-max_turns] if len(user_indices) >= max_turns else user_indices[0]
    return list(messages[start_idx:])


def select_cache_window(
    messages: Sequence[ContextMessage],
    anchor_step: int,
    window_turns: int,
    cache_max_turns: int,
) -> tuple[list[ContextMessage], int]:
    """Keep an anchored prefix stable up to ``cache_max_turns`` for prefix caching."""
    if not messages:
        return [], -1
    max_cap = max(window_turns, cache_max_turns)
    if anchor_step >= 0:
        anchored = [m for m in messages if m.step_index >= anchor_step]
        if anchored:
            user_count = sum(1 for m in anchored if m.role == "user")
            if user_count <= max_cap:
                return anchored, anchor_step
    sliced = slice_recent_turns(messages, window_turns)
    new_anchor = sliced[0].step_index if (sliced and sliced[0].step_index >= 0) else -1
    return sliced, new_anchor


def compute_window_weights(
    window_messages: Sequence[ContextMessage],
    *,
    turn_decay: float = 0.65,
    assistant_weight: float = 0.7,
) -> list[tuple[ContextMessage, float]]:
    """Assign exponential turn-recency and role weights to messages in a window."""
    if not window_messages:
        return []
    distances = [0] * len(window_messages)
    turn_dist = 0
    for idx in range(len(window_messages) - 1, -1, -1):
        distances[idx] = turn_dist
        if window_messages[idx].role == "user":
            turn_dist += 1
    out: list[tuple[ContextMessage, float]] = []
    for msg, dist in zip(window_messages, distances):
        role_w = assistant_weight if msg.role == "assistant" else 1.0
        out.append((msg, (turn_decay ** dist) * role_w))
    return out


def fuse_window_candidates(
    per_message_hits: Sequence[tuple[float, Sequence[RuntimeCandidate]]],
    *,
    limit: int,
) -> list[RuntimeCandidate]:
    """Fuse weighted per-message keyword hits into a single ranked candidate list."""
    if limit <= 0:
        return []
    scores: dict[str, float] = {}
    best_meta: dict[str, RuntimeCandidate] = {}
    best_contrib: dict[str, float] = {}

    for msg_weight, hits in per_message_hits:
        if msg_weight <= 0:
            continue
        for rank, hit in enumerate(hits):
            base = 1.5 if hit.score >= 150.0 else 1.0
            contrib = msg_weight * (base / (1.0 + 0.15 * rank))
            cid = hit.card_id
            scores[cid] = scores.get(cid, 0.0) + contrib
            if cid not in best_contrib or contrib > best_contrib[cid]:
                best_contrib[cid] = contrib
                best_meta[cid] = hit

    ranked = sorted(scores, key=lambda cid: (-round(scores[cid], 9), cid))[:limit]
    return [
        RuntimeCandidate(
            card_id=best_meta[cid].card_id,
            timestamp=best_meta[cid].timestamp,
            headline=best_meta[cid].headline,
            room=best_meta[cid].room,
            cluster_id=best_meta[cid].cluster_id,
            score=round(scores[cid], 6),
            body=best_meta[cid].body,
            tags=best_meta[cid].tags,
        )
        for cid in ranked
    ]


def active_momentum_seeds(
    ledger: ConversationLedger,
    cfg: RuntimeConfig,
    *,
    step_count: int | None = None,
) -> list[tuple[str, float]]:
    """Return recently injected card IDs with exponentially decayed momentum weights."""
    compacted = (
        step_count is not None
        and ledger.last_step_count > 0
        and step_count < ledger.last_step_count
    )
    if compacted or cfg.momentum_turns <= 0 or cfg.momentum_base_score <= 0:
        return []
    next_turn = ledger.turn + 1
    pruned_set = set(ledger.pruned_momentum)
    out: list[tuple[str, float]] = []
    for cid, inj_turn in ledger.cooldown.items():
        if not cid or cid in pruned_set:
            continue
        age = next_turn - inj_turn
        if 1 <= age <= cfg.momentum_turns:
            weight = round(cfg.momentum_base_score * (cfg.momentum_decay ** (age - 1)), 6)
            if weight > 0:
                out.append((cid, weight))
    out.sort(key=lambda item: (-item[1], item[0]))
    return out


def prune_momentum_seeds(
    ledger: ConversationLedger,
    seed_to_evaluated_neighbors: Mapping[str, Collection[str]],
    selected_ids: Collection[str],
) -> ConversationLedger:
    """Prune momentum seeds whose evaluated neighbors were all rejected by the gate."""
    selected_set = set(selected_ids)
    pruned = list(ledger.pruned_momentum)
    pruned_set = set(pruned)
    for seed_id, eval_neighbors in seed_to_evaluated_neighbors.items():
        if not seed_id or seed_id in pruned_set or not eval_neighbors:
            continue
        if not any(nid in selected_set for nid in eval_neighbors):
            pruned.append(seed_id)
            pruned_set.add(seed_id)
    if len(pruned) == len(ledger.pruned_momentum):
        return ledger
    return ConversationLedger(
        turn=ledger.turn,
        last_step_count=ledger.last_step_count,
        context_anchor_step=ledger.context_anchor_step,
        last_top_ids=list(ledger.last_top_ids),
        last_top_clusters=list(ledger.last_top_clusters),
        recent_context_snapshot=ledger.recent_context_snapshot,
        cooldown=dict(ledger.cooldown),
        rejected_cooldown=dict(ledger.rejected_cooldown),
        pruned_momentum=pruned,
    )


def merge_activated_candidates(
    base_candidates: Sequence[RuntimeCandidate],
    extra_candidates: Sequence[RuntimeCandidate],
    *,
    limit: int,
) -> list[RuntimeCandidate]:
    """Merge spreading-activation candidates into base candidates keeping max score."""
    if limit <= 0:
        return []
    by_id: dict[str, RuntimeCandidate] = {}
    for cand in base_candidates:
        if cand.card_id not in by_id or cand.score > by_id[cand.card_id].score:
            by_id[cand.card_id] = cand
    for cand in extra_candidates:
        if cand.score <= 0:
            continue
        existing = by_id.get(cand.card_id)
        if existing is None:
            by_id[cand.card_id] = cand
            continue
        best_score = max(existing.score, cand.score)
        merged_cluster = existing.cluster_id or cand.cluster_id
        merged_body = existing.body or cand.body
        merged_tags = existing.tags or cand.tags
        if (
            best_score != existing.score
            or merged_cluster != existing.cluster_id
            or merged_body != existing.body
            or merged_tags != existing.tags
        ):
            by_id[cand.card_id] = RuntimeCandidate(
                card_id=existing.card_id,
                timestamp=existing.timestamp or cand.timestamp,
                headline=existing.headline or cand.headline,
                room=existing.room or cand.room,
                cluster_id=merged_cluster,
                score=best_score,
                body=merged_body,
                tags=merged_tags,
            )
    ranked = sorted(by_id.values(), key=lambda c: (-round(c.score, 9), c.card_id))
    return ranked[:limit]


def should_skip_prompt(text: str, min_chars: int = 4) -> bool:
    """Return True for empty, slash-command, filler, or too-short user inputs."""
    stripped = (text or "").strip()
    if not stripped or stripped.startswith("/"):
        return True
    cleaned = _NON_CONTENT_RE.sub("", stripped)
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if lowered in _FILLER_REPLIES:
        return True
    return len(cleaned) < min_chars


def _parse_iso_ts(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def filter_muted_candidates(
    candidates: Sequence[RuntimeCandidate],
    muted_card_ids: Collection[str],
    cluster_member_ids: Mapping[str, Sequence[str]],
    *,
    cluster_mute_ratio: float = 0.5,
) -> list[RuntimeCandidate]:
    """Drop muted cards and any candidate whose leaf cluster meets ``cluster_mute_ratio``."""
    if not muted_card_ids:
        return list(candidates)
    muted_set = set(muted_card_ids)
    muted_clusters: set[str] = set()
    for cid, members in cluster_member_ids.items():
        if not members:
            continue
        muted_count = sum(1 for m in members if m in muted_set)
        if (muted_count / len(members)) >= cluster_mute_ratio:
            muted_clusters.add(cid)
    return [
        c
        for c in candidates
        if c.card_id not in muted_set
        and (not c.cluster_id or c.cluster_id not in muted_clusters)
    ]


def filter_recent_candidates(
    candidates: list[RuntimeCandidate],
    now_ts: datetime | str,
    exclude_recent_hours: float = 24.0,
) -> list[RuntimeCandidate]:
    """Drop cards newer than ``exclude_recent_hours`` (already covered by last-24 context)."""
    if exclude_recent_hours <= 0:
        return list(candidates)
    now_dt = _parse_iso_ts(now_ts) if isinstance(now_ts, str) else now_ts
    if now_dt is None:
        return list(candidates)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    cutoff_seconds = exclude_recent_hours * 3600.0
    out: list[RuntimeCandidate] = []
    for cand in candidates:
        dt = _parse_iso_ts(cand.timestamp)
        if dt is None:
            out.append(cand)
            continue
        age_seconds = (now_dt - dt).total_seconds()
        if age_seconds < cutoff_seconds:
            continue
        out.append(cand)
    return out


def evaluate_candidates(
    candidates: list[RuntimeCandidate],
    ledger: ConversationLedger,
    cfg: RuntimeConfig,
    *,
    step_count: int | None = None,
) -> tuple[list[RuntimeCandidate], ConversationLedger, str]:
    """Apply compaction reset, injected/rejected cooldown, and slot + breakthrough debounce."""
    compacted = (
        step_count is not None
        and ledger.last_step_count > 0
        and step_count < ledger.last_step_count
    )
    next_turn = ledger.turn + 1
    if compacted:
        active_cooldown: dict[str, int] = {}
        active_rejected: dict[str, int] = {}
        prev_top_clusters: set[str] = set()
    else:
        if cfg.cooldown_turns <= 0:
            active_cooldown = dict(ledger.cooldown)
        else:
            active_cooldown = {
                cid: injected_turn
                for cid, injected_turn in ledger.cooldown.items()
                if (next_turn - injected_turn) < cfg.cooldown_turns
            }
        if cfg.rejected_cooldown_turns > 0:
            active_rejected = {
                cid: eval_turn
                for cid, eval_turn in ledger.rejected_cooldown.items()
                if (next_turn - eval_turn) < cfg.rejected_cooldown_turns
            }
        else:
            active_rejected = {}
        prev_top_clusters = set(ledger.last_top_clusters)

    next_step = step_count if step_count is not None else ledger.last_step_count
    next_anchor = -1 if compacted else ledger.context_anchor_step
    next_recent_snapshot = "" if compacted else ledger.recent_context_snapshot
    next_pruned_momentum = [] if compacted else list(ledger.pruned_momentum)
    eligible = [c for c in candidates if c.card_id not in active_cooldown]

    if not eligible:
        updated = ConversationLedger(
            turn=next_turn,
            last_step_count=next_step,
            context_anchor_step=next_anchor,
            last_top_ids=[] if compacted else list(ledger.last_top_ids),
            last_top_clusters=[] if compacted else list(ledger.last_top_clusters),
            recent_context_snapshot=next_recent_snapshot,
            cooldown=active_cooldown,
            rejected_cooldown=active_rejected,
            pruned_momentum=next_pruned_momentum,
        )
        return [], updated, "empty_after_cooldown"

    cur_top = eligible[: cfg.debounce_top_k]
    cur_top_ids = [c.card_id for c in cur_top]

    # Aggregate eligible candidate scores by topic slot (cluster peak) so
    # card-level jitter inside the same cluster does not re-trigger the gate.
    slot_scores: dict[str, float] = {}
    for c in eligible:
        slot = c.cluster_id if c.cluster_id else f"card:{c.card_id}"
        slot_scores[slot] = slot_scores.get(slot, 0.0) + float(c.score)
    ranked_slots = sorted(slot_scores, key=lambda s: (-slot_scores[s], s))
    cur_top_slots = ranked_slots[: cfg.debounce_top_slots]

    has_new_slot = any(slot not in prev_top_clusters for slot in cur_top_slots)
    fresh_peak = (
        [c for c in eligible[: cfg.same_cluster_breakthrough_rank] if c.card_id not in active_rejected]
        if cfg.same_cluster_breakthrough_rank > 0
        else []
    )

    if has_new_slot:
        to_eval = [c for c in eligible if c.card_id not in active_rejected][: cfg.candidate_limit]
        if not to_eval:
            updated = ConversationLedger(
                turn=next_turn,
                last_step_count=next_step,
                context_anchor_step=next_anchor,
                last_top_ids=list(ledger.last_top_ids),
                last_top_clusters=list(ledger.last_top_clusters),
                recent_context_snapshot=next_recent_snapshot,
                cooldown=active_cooldown,
                rejected_cooldown=active_rejected,
                pruned_momentum=next_pruned_momentum,
            )
            return [], updated, "debounced"
        updated = ConversationLedger(
            turn=next_turn,
            last_step_count=next_step,
            context_anchor_step=next_anchor,
            last_top_ids=cur_top_ids,
            last_top_clusters=cur_top_slots,
            recent_context_snapshot=next_recent_snapshot,
            cooldown=active_cooldown,
            rejected_cooldown=active_rejected,
            pruned_momentum=next_pruned_momentum,
        )
        return to_eval, updated, "trigger"

    if fresh_peak:
        updated = ConversationLedger(
            turn=next_turn,
            last_step_count=next_step,
            context_anchor_step=next_anchor,
            last_top_ids=cur_top_ids,
            last_top_clusters=cur_top_slots,
            recent_context_snapshot=next_recent_snapshot,
            cooldown=active_cooldown,
            rejected_cooldown=active_rejected,
            pruned_momentum=next_pruned_momentum,
        )
        return fresh_peak[: cfg.candidate_limit], updated, "trigger"

    updated = ConversationLedger(
        turn=next_turn,
        last_step_count=next_step,
        context_anchor_step=next_anchor,
        last_top_ids=list(ledger.last_top_ids),
        last_top_clusters=list(ledger.last_top_clusters),
        recent_context_snapshot=next_recent_snapshot,
        cooldown=active_cooldown,
        rejected_cooldown=active_rejected,
        pruned_momentum=next_pruned_momentum,
    )
    return [], updated, "debounced"


def record_injected(ledger: ConversationLedger, card_ids: list[str]) -> ConversationLedger:
    """Return a copy of ``ledger`` marking ``card_ids`` injected at ``ledger.turn``."""
    if not card_ids:
        return ledger
    updated_cooldown = dict(ledger.cooldown)
    updated_rejected = dict(ledger.rejected_cooldown)
    injected_set = {cid for cid in card_ids if cid}
    for cid in injected_set:
        updated_cooldown[cid] = ledger.turn
        updated_rejected.pop(cid, None)
    updated_pruned = [cid for cid in ledger.pruned_momentum if cid not in injected_set]
    return ConversationLedger(
        turn=ledger.turn,
        last_step_count=ledger.last_step_count,
        context_anchor_step=ledger.context_anchor_step,
        last_top_ids=list(ledger.last_top_ids),
        last_top_clusters=list(ledger.last_top_clusters),
        recent_context_snapshot=ledger.recent_context_snapshot,
        cooldown=updated_cooldown,
        rejected_cooldown=updated_rejected,
        pruned_momentum=updated_pruned,
    )


def record_rejected(ledger: ConversationLedger, card_ids: Collection[str]) -> ConversationLedger:
    """Return a copy of ``ledger`` marking non-selected evaluated cards on short cooldown."""
    if not card_ids:
        return ledger
    updated_rejected = dict(ledger.rejected_cooldown)
    changed = False
    for cid in card_ids:
        if cid and cid not in ledger.cooldown:
            updated_rejected[cid] = ledger.turn
            changed = True
    if not changed:
        return ledger
    return ConversationLedger(
        turn=ledger.turn,
        last_step_count=ledger.last_step_count,
        context_anchor_step=ledger.context_anchor_step,
        last_top_ids=list(ledger.last_top_ids),
        last_top_clusters=list(ledger.last_top_clusters),
        recent_context_snapshot=ledger.recent_context_snapshot,
        cooldown=dict(ledger.cooldown),
        rejected_cooldown=updated_rejected,
        pruned_momentum=list(ledger.pruned_momentum),
    )


def _date_prefix(timestamp: str) -> str:
    text = (timestamp or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    dt = _parse_iso_ts(text)
    return dt.strftime("%Y-%m-%d") if dt is not None else (text[:10] or "unknown")


def _format_recent_ts(timestamp: str) -> str:
    dt = _parse_iso_ts(timestamp)
    if dt is not None:
        return dt.astimezone().strftime("%m-%d %H:%M")
    return _date_prefix(timestamp)


def format_recent_context_block(
    cards: Sequence[RuntimeCandidate],
    *,
    hours: float = 24.0,
    headline_max_chars: int = 160,
) -> str:
    """Format recent cards without card_id as non-candidate disambiguation context."""
    if not cards:
        return ""
    hours_label = str(int(hours)) if float(hours).is_integer() else f"{hours:g}"
    lines = [
        f"Recent background events from the last {hours_label}h (already in the main "
        "assistant's active context; for pronoun/topic disambiguation ONLY — NOT "
        "candidate cards to select):"
    ]
    for c in cards:
        headline = _WHITESPACE_RE.sub(" ", c.headline).strip()[:headline_max_chars]
        if not headline:
            continue
        lines.append(f"- {_format_recent_ts(c.timestamp)} [{c.room}] {headline}")
    if len(lines) == 1:
        return ""
    return "\n".join(lines)


def format_room_context_block(
    viewer: str = "",
    structure_text: str = "",
) -> str:
    """Format static current-room and optional topology background for the gate."""
    v = (viewer or "").strip()
    s = (structure_text or "").strip()
    parts: list[str] = []
    if v:
        parts.append(
            f'Current conversation room (viewer): {v}. First-person "I/me" in candidate '
            "cards from OTHER rooms belongs to that room's assistant, NOT the current "
            "room's assistant."
        )
    if s:
        parts.append(f"Space / room topology:\n{s}")
    return "\n\n".join(parts)


def _format_candidate_card(c: RuntimeCandidate) -> str:
    headline = c.headline.replace("\n", " ").strip()
    parts = [
        f"- {c.card_id} | {_date_prefix(c.timestamp)} | {c.room} | "
        f"{c.cluster_id or '-'} | {headline}"
    ]
    if c.tags.strip():
        parts.append(f"  tags: {c.tags.strip()}")
    if c.body.strip():
        parts.append(f"  body: {c.body.strip()}")
    return "\n".join(parts)


def _normalize_chat_turns(
    context_messages: Sequence[ContextMessage] | str,
    msg_max_chars: int,
) -> list[dict[str, str]]:
    if isinstance(context_messages, str):
        raw_msgs = [ContextMessage(role="user", text=context_messages)]
    else:
        raw_msgs = list(context_messages)

    chat_turns: list[dict[str, str]] = []
    for msg in raw_msgs:
        if msg.role not in ("user", "assistant"):
            continue
        text = (msg.text or "").strip()[:msg_max_chars]
        if not text:
            continue
        if not chat_turns and msg.role == "assistant":
            continue
        if chat_turns and chat_turns[-1]["role"] == msg.role:
            chat_turns[-1]["content"] = f"{chat_turns[-1]['content']}\n\n{text}"
        else:
            chat_turns.append({"role": msg.role, "content": text})
    return chat_turns


def _append_to_last_user_turn(
    chat_turns: list[dict[str, str]],
    suffix: str,
) -> list[dict[str, str]]:
    turns = [dict(t) for t in chat_turns]
    if turns and turns[-1]["role"] == "user":
        turns[-1]["content"] = f"{turns[-1]['content']}\n\n{suffix}"
    else:
        turns.append({"role": "user", "content": suffix})
    return turns


def _build_system_content(
    base_prompt: str,
    room_context: str = "",
    recent_context: str = "",
) -> str:
    parts = [base_prompt]
    room = (room_context or "").strip()
    if room:
        parts.append(room)
    recent = (recent_context or "").strip()
    if recent:
        parts.append(recent)
    return "\n\n".join(parts)


def build_gate_messages(
    context_messages: Sequence[ContextMessage] | str,
    candidates: Sequence[RuntimeCandidate],
    max_inject: int,
    *,
    msg_max_chars: int = 600,
    room_context: str = "",
    recent_context: str = "",
) -> list[dict[str, str]]:
    """Build prefix-cache-friendly multi-turn chat messages for the relevance gate."""
    blocks = [_format_candidate_card(c) for c in candidates]
    candidates_block = (
        f"---\nmax_inject: {max_inject}\n\n"
        f"Candidate memory cards:\n" + "\n\n".join(blocks)
    )
    chat_turns = _append_to_last_user_turn(
        _normalize_chat_turns(context_messages, msg_max_chars),
        candidates_block,
    )
    return [
        {
            "role": "system",
            "content": _build_system_content(GATE_SYSTEM_PROMPT, room_context, recent_context),
        },
        *chat_turns,
    ]


def build_jev_card_messages(
    context_messages: Sequence[ContextMessage] | str,
    candidate: RuntimeCandidate,
    *,
    msg_max_chars: int = 600,
    room_context: str = "",
    recent_context: str = "",
) -> list[dict[str, str]]:
    """Build shared-prefix single-card Yes/No prompt for Jev log-odds gating."""
    card_block = (
        f"---\nCandidate memory card:\n{_format_candidate_card(candidate)}\n\n"
        "Does this historical memory card contain a concrete forgotten precedent, "
        "prior decision, or non-obvious blind spot directly relevant to the "
        "ongoing conversation above? Reply with ONLY Yes or No."
    )
    chat_turns = _append_to_last_user_turn(
        _normalize_chat_turns(context_messages, msg_max_chars),
        card_block,
    )
    return [
        {
            "role": "system",
            "content": _build_system_content(JEV_SYSTEM_PROMPT, room_context, recent_context),
        },
        *chat_turns,
    ]


def select_by_log_odds(
    scored: Sequence[tuple[RuntimeCandidate, float]],
    *,
    threshold: float,
    max_inject: int,
) -> list[RuntimeCandidate]:
    """Select cards meeting ``threshold``, deduped per leaf cluster, capped at ``max_inject``."""
    if max_inject <= 0:
        return []
    eligible = [(c, float(s)) for c, s in scored if math.isfinite(float(s)) and float(s) >= threshold]
    eligible.sort(key=lambda item: (-item[1], item[0].card_id))
    selected: list[RuntimeCandidate] = []
    seen_clusters: set[str] = set()
    for cand, _ in eligible:
        if cand.cluster_id:
            if cand.cluster_id in seen_clusters:
                continue
            seen_clusters.add(cand.cluster_id)
        selected.append(cand)
        if len(selected) >= max_inject:
            break
    return selected


def parse_gate_response(
    raw_text: str,
    valid_ids: set[str],
    max_inject: int,
) -> list[str]:
    """Extract and validate 0..max_inject candidate card IDs from model output."""
    text = (raw_text or "").strip()
    if not text or max_inject <= 0:
        return []
    fence_match = _CODE_FENCE_RE.search(text)
    if fence_match:
        text = fence_match.group(1).strip()

    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        obj_match = _JSON_OBJ_RE.search(text)
        if not obj_match:
            return []
        try:
            parsed = json.loads(obj_match.group(0))
        except json.JSONDecodeError:
            return []

    if not isinstance(parsed, dict):
        return []
    raw_ids = parsed.get("ids")
    if not isinstance(raw_ids, list):
        return []

    selected: list[str] = []
    seen: set[str] = set()
    for item in raw_ids:
        if not isinstance(item, str):
            continue
        cid = item.strip()
        if cid in valid_ids and cid not in seen:
            seen.add(cid)
            selected.append(cid)
            if len(selected) >= max_inject:
                break
    return selected


def format_pointer_block(selected: list[RuntimeCandidate]) -> str:
    """Format ultra-light pointer hints without card share/private bodies."""
    if not selected:
        return ""
    lines = [
        "<neroli_hint>",
        "以下历史记忆可能与当前话题隐性相关；如需详情请调用 neroli_card(card_id) 或 neroli_recall：",
    ]
    for c in selected:
        headline = c.headline.replace("\n", " ").strip()
        lines.append(f"- {_date_prefix(c.timestamp)} · {c.card_id} [{c.room}] {headline}")
    lines.append("</neroli_hint>")
    return "\n".join(lines)
