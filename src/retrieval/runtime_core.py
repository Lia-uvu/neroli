"""Pure, side-effect-free core logic for Neroli runtime pointer injection.

Handles prompt noise filtering, recency exclusion, change-based debounce,
turn-cooldown ledger transitions, DeepSeek gate prompt/parser, and ultra-light
pointer formatting. Contains zero disk, SQLite, or network I/O.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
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

GATE_SYSTEM_PROMPT = (
    "You are a strict relevance gate for implicit historical memory recall "
    "(unknown unknowns). Given the user's current message and a list of "
    "candidate historical memory cards (with card_id, date, room, cluster, "
    "headline, optional tags, and visible body), pick ONLY cards containing "
    "a concrete forgotten precedent, prior decision, or non-obvious blind "
    "spot directly relevant to what the user is talking about right now.\n"
    "Rules:\n"
    "- Return ONLY a valid JSON object: {\"ids\": [\"...\"]}.\n"
    "- Select 0 to max_inject card_ids, strictly from the provided candidates.\n"
    "- Do NOT select loosely related cards just because a generic term or noun "
    "was mentioned in passing.\n"
    "- Prefer {\"ids\": []} over weak, tangential, or generic keyword matches.\n"
    "- Never invent IDs and never output prose or explanations."
)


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
    cooldown_turns: int = 15
    exclude_recent_hours: float = 24.0
    min_query_chars: int = 4


@dataclass
class ConversationLedger:
    turn: int = 0
    last_step_count: int = 0
    last_top_ids: list[str] = field(default_factory=list)
    last_top_clusters: list[str] = field(default_factory=list)
    cooldown: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn": self.turn,
            "last_step_count": self.last_step_count,
            "last_top_ids": list(self.last_top_ids),
            "last_top_clusters": list(self.last_top_clusters),
            "cooldown": dict(self.cooldown),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> ConversationLedger:
        if not isinstance(raw, dict):
            return cls()
        turn = raw.get("turn", 0)
        last_step_count = raw.get("last_step_count", 0)
        last_top_ids = raw.get("last_top_ids", [])
        last_top_clusters = raw.get("last_top_clusters", [])
        cooldown_raw = raw.get("cooldown", {})
        cooldown: dict[str, int] = {}
        if isinstance(cooldown_raw, dict):
            for k, v in cooldown_raw.items():
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool):
                    cooldown[k] = v
        return cls(
            turn=turn if isinstance(turn, int) and not isinstance(turn, bool) and turn >= 0 else 0,
            last_step_count=(
                last_step_count
                if isinstance(last_step_count, int) and not isinstance(last_step_count, bool) and last_step_count >= 0
                else 0
            ),
            last_top_ids=[str(x) for x in last_top_ids if isinstance(x, str)] if isinstance(last_top_ids, list) else [],
            last_top_clusters=(
                [str(x) for x in last_top_clusters if isinstance(x, str)]
                if isinstance(last_top_clusters, list)
                else []
            ),
            cooldown=cooldown,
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

    def _float(key: str, default: float, *, minimum: float = 0.0) -> float:
        val = sec.get(key, default)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) >= minimum:
            return float(val)
        return default

    raw_profile = sec.get("model_profile")
    profile = raw_profile.strip() if isinstance(raw_profile, str) and raw_profile.strip() else defaults.model_profile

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
        exclude_recent_hours=_float("exclude_recent_hours", defaults.exclude_recent_hours, minimum=0.0),
        min_query_chars=_int("min_query_chars", defaults.min_query_chars, minimum=1),
    )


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
    """Apply compaction reset, turn cooldown, and top-K change debounce."""
    compacted = (
        step_count is not None
        and ledger.last_step_count > 0
        and step_count < ledger.last_step_count
    )
    next_turn = ledger.turn + 1
    if compacted:
        active_cooldown: dict[str, int] = {}
        prev_top_ids: set[str] = set()
        prev_top_clusters: set[str] = set()
    else:
        active_cooldown = {
            cid: injected_turn
            for cid, injected_turn in ledger.cooldown.items()
            if cfg.cooldown_turns > 0 and (next_turn - injected_turn) < cfg.cooldown_turns
        }
        prev_top_ids = set(ledger.last_top_ids)
        prev_top_clusters = set(ledger.last_top_clusters)

    next_step = step_count if step_count is not None else ledger.last_step_count
    eligible = [c for c in candidates if c.card_id not in active_cooldown]

    if not eligible:
        updated = ConversationLedger(
            turn=next_turn,
            last_step_count=next_step,
            last_top_ids=[] if compacted else list(ledger.last_top_ids),
            last_top_clusters=[] if compacted else list(ledger.last_top_clusters),
            cooldown=active_cooldown,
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

    if not has_new_slot:
        updated = ConversationLedger(
            turn=next_turn,
            last_step_count=next_step,
            last_top_ids=list(ledger.last_top_ids),
            last_top_clusters=list(ledger.last_top_clusters),
            cooldown=active_cooldown,
        )
        return [], updated, "debounced"

    updated = ConversationLedger(
        turn=next_turn,
        last_step_count=next_step,
        last_top_ids=cur_top_ids,
        last_top_clusters=cur_top_slots,
        cooldown=active_cooldown,
    )
    return eligible[: cfg.candidate_limit], updated, "trigger"


def record_injected(ledger: ConversationLedger, card_ids: list[str]) -> ConversationLedger:
    """Return a copy of ``ledger`` marking ``card_ids`` injected at ``ledger.turn``."""
    if not card_ids:
        return ledger
    updated_cooldown = dict(ledger.cooldown)
    for cid in card_ids:
        if cid:
            updated_cooldown[cid] = ledger.turn
    return ConversationLedger(
        turn=ledger.turn,
        last_step_count=ledger.last_step_count,
        last_top_ids=list(ledger.last_top_ids),
        last_top_clusters=list(ledger.last_top_clusters),
        cooldown=updated_cooldown,
    )


def _date_prefix(timestamp: str) -> str:
    text = (timestamp or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    dt = _parse_iso_ts(text)
    return dt.strftime("%Y-%m-%d") if dt is not None else (text[:10] or "unknown")


def build_gate_messages(
    user_input: str,
    candidates: list[RuntimeCandidate],
    max_inject: int,
) -> list[dict[str, str]]:
    """Build prefix-cache-friendly chat messages for the relevance gate model."""
    trimmed_input = (user_input or "").strip()[:800]
    blocks: list[str] = []
    for c in candidates:
        headline = c.headline.replace("\n", " ").strip()
        parts = [
            f"- {c.card_id} | {_date_prefix(c.timestamp)} | {c.room} | "
            f"{c.cluster_id or '-'} | {headline}"
        ]
        if c.tags.strip():
            parts.append(f"  tags: {c.tags.strip()}")
        if c.body.strip():
            parts.append(f"  body: {c.body.strip()}")
        blocks.append("\n".join(parts))
    user_content = (
        f"max_inject: {max_inject}\n\n"
        f"Current user message:\n{trimmed_input}\n\n"
        f"Candidate memory cards:\n" + "\n\n".join(blocks)
    )
    return [
        {"role": "system", "content": GATE_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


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
