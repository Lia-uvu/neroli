"""事件卡生成：滚动窗口 + 冻结-重喂机制。

从 pipeline-lab/cluster_lab/gen_cards.py 移植。
核心算法：
  1. 把 session 的 turns 按 init_rounds 轮一批喂模型出卡。
  2. 冻结除最后一张卡以外的所有卡；从倒数第二张卡的 turn_end 重喂，
     让最后一张卡和新 turns 一起重判，避免窗口边界切断话题。
  3. 重复直到所有 turns 处理完毕。
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import config
import tree_cards
from config import MEMORY, Config, agent_name, default_persona_path, fill_username, load_settings, read_persona_text, user_name
from db import (
    attach_card_nodes,
    attach_card_nodes_direct,
    delete_card,
    get_session_cards,
    get_session_fork,
    insert_card,
    load_turns_from_round,
    record_model_call,
    source_for_session,
)
from memory_types import Message
from model import ModelRunner, model_attempts

PROMPTS_DIR = MEMORY / "prompts"
PROMPT_FILE = PROMPTS_DIR / "gen-cards-prompt.md"

CARD_RE = re.compile(
    r"turns?\s*[:：]\s*(?:[*_]{1,2})?\s*R?([0-9]+)\s*[-–]?\s*R?([0-9]*)", re.I
)
ModelCallObserver = Callable[
    [str, str, list[dict], Exception | None, list[dict[str, object]]], None
]


@dataclass(frozen=True)
class _TailRewritePlan:
    """Current Card Planner boundary for a behavior-preserving tail rewrite."""

    context_cards: tuple[sqlite3.Row, ...]
    context_start_round: int
    owned_tail_card_id: str | None
    owned_prefix_count: int
    next_card_seq: int


@dataclass(frozen=True)
class TailWindowPlan:
    """Prepared single-window prompt and boundary metadata for a tail rewrite."""

    session_id: str
    room: str
    card_source: str
    branch: tree_cards.TreeBranch | None
    plan: _TailRewritePlan
    prior_summary: str
    messages: list[Message]
    window_messages: list[Message]
    window_end_round: int
    prompt: str | None


def _settings_card_gen(cfg: Config | None = None) -> dict:
    settings = cfg.settings if (cfg is not None and cfg.settings) else load_settings()
    return settings.get("card_gen", {})


def _prompt_template() -> str:
    if not PROMPT_FILE.exists():
        return ""
    text = PROMPT_FILE.read_text(encoding="utf-8")
    block = re.search(r"##\s*当前运行prompt版本.*?```[a-zA-Z]*\n(.*?)\n```", text, re.S)
    return block.group(1).strip() if block else ""


def _agent_persona(room: str, *, cfg: Config | None = None) -> str:
    room = (room or "").strip()
    if not room:
        raise ValueError("room is required to load persona for card generation")
    active_cfg = cfg or config.load()
    room_cfg = active_cfg.room(room)
    path = (
        room_cfg.persona
        if room_cfg is not None
        else default_persona_path(room, base_dir=active_cfg.base_dir)
    )
    if not path.is_file():
        raise FileNotFoundError(f"missing persona file for room {room!r}: {path}")
    return read_persona_text(path)


def _render_window(messages: list[Message], lo: int, hi: int, turn_cap: int = 1600) -> str:
    lines: list[str] = []
    cur = None
    u_name, a_name = user_name(), agent_name()
    for m in messages:
        if m.round < lo or m.round > hi:
            continue
        if m.round != cur:
            cur = m.round
            lines.append(f"\nR{cur}")
        who = u_name if m.role == "user" else a_name
        txt = m.text.strip()
        if len(txt) > turn_cap:
            txt = txt[:turn_cap] + " …(截断)"
        lines.append(f"{who}: {txt}")
    return "\n".join(lines).strip()


def _ordered_rounds(messages: list[Message]) -> list[int]:
    seen: list[int] = []
    for m in messages:
        if m.round not in seen:
            seen.append(m.round)
    return seen


_MD_PREFIX = r"[ \t]*(?:[-*•][ \t]+|[*_]{1,2})*"
_KEY_SEP = r"[ \t]*(?:[*_]{1,2})?[ \t]*[:：][ \t]*(?:[*_]{1,2})?[ \t]*"
_TURNS_RANGE_RE = re.compile(r"R?([0-9]+)\s*[-–]?\s*R?([0-9]*)", re.I)


def _parse_turns_value(val: object) -> list[int | None]:
    if isinstance(val, (list, tuple)) and val:
        lo = int(val[0]) if val[0] is not None else None
        hi = int(val[1]) if len(val) > 1 and val[1] is not None else lo
        return [lo, hi]
    if isinstance(val, int) and not isinstance(val, bool):
        return [val, val]
    if isinstance(val, str):
        m = _TURNS_RANGE_RE.search(val)
        if m:
            lo = int(m.group(1))
            hi = int(m.group(2)) if m.group(2) else lo
            return [lo, hi]
    return [None, None]


def _parse_tags_value(val: object) -> list[str]:
    if isinstance(val, list):
        return [str(t).strip() for t in val if str(t).strip()]
    if isinstance(val, str):
        return [t.strip() for t in re.split(r"[/、,，]+", val.strip()) if t.strip()]
    return []


def _extract_json_payload(text: str) -> object | None:
    stripped = text.strip()
    if not stripped:
        return None
    candidates = [stripped]
    fenced = re.search(r"```(?:json)?\s*\n(.*?)\n```", stripped, re.S | re.I)
    if fenced:
        candidates.insert(0, fenced.group(1).strip())
    decoder = json.JSONDecoder()
    for cand in candidates:
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            pass
        for idx, ch in enumerate(cand):
            if ch in "[{":
                try:
                    obj, _ = decoder.raw_decode(cand, idx)
                    return obj
                except json.JSONDecodeError:
                    continue
    return None


def _parse_cards_json(text: str) -> list[dict]:
    payload = _extract_json_payload(text)
    if payload is None:
        return []
    if isinstance(payload, dict):
        if isinstance(payload.get("cards"), list):
            items = payload["cards"]
        else:
            items = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        return []

    card_keys = {"turns", "headline", "share", "private", "tags"}
    cards: list[dict] = []
    for item in items:
        if not isinstance(item, dict) or not (card_keys & item.keys()):
            continue
        cards.append({
            "turns": _parse_turns_value(item.get("turns")),
            "headline": str(item.get("headline") or "").strip(),
            "share": str(item.get("share") or "").strip(),
            "private": str(item.get("private") or "").strip(),
            "tags": _parse_tags_value(item.get("tags")),
            "raw": json.dumps(item, ensure_ascii=False),
        })
    return cards


def _parse_cards_text(text: str) -> list[dict]:
    idxs = [
        m.start()
        for m in re.finditer(rf"(?mi)^{_MD_PREFIX}turns?{_KEY_SEP}R?[0-9]+", text)
    ]
    if not idxs:
        return []
    idxs.append(len(text))
    cards = []
    for a, b in zip(idxs, idxs[1:]):
        block = text[a:b].strip()
        m = CARD_RE.search(block)
        lo = int(m.group(1)) if m else None
        hi = int(m.group(2)) if (m and m.group(2)) else lo

        def field(name, blk=block):
            mm = re.search(
                rf"(?mi)^{_MD_PREFIX}{name}{_KEY_SEP}(.*?)(?=\n{_MD_PREFIX}(?:headline|share|private|tags|turns?){_KEY_SEP}|\Z)",
                blk, re.S,
            )
            return mm.group(1).strip() if mm else ""

        cards.append({
            "turns": [lo, hi],
            "headline": field("headline"),
            "share": field("share"),
            "private": field("private"),
            "tags": _parse_tags_value(field("tags")),
            "raw": block,
        })
    return cards


def parse_cards(text: str) -> list[dict]:
    """Parse card blocks from strict JSON (preferred) or Markdown/text fallback."""
    return _parse_cards_json(text) or _parse_cards_text(text)


def _card_memory_text(card: dict) -> str:
    parts = [
        (card.get("share") or "").strip(),
        (card.get("private") or "").strip(),
    ]
    text = "\n".join(part for part in parts if part)
    if text:
        return text
    return (card.get("raw") or "").strip()


def _cards_to_summary(cards: list[dict]) -> str:
    if not cards:
        return "（无）"
    chunks = [_card_memory_text(c) for c in cards]
    return "\n\n".join(chunk for chunk in chunks if chunk) or "（无）"


def _fill_prompt(
    existing: str, conversation: str, room: str, *, cfg: Config | None = None
) -> str:
    # {username} 只在模板层替换，先于注入——对话正文/persona 里的字面文本不受波及。
    template = fill_username(_prompt_template())
    if "{agent-persona}" in template or "{agent_persona}" in template:
        persona = _agent_persona(room, cfg=cfg)
        template = template.replace("{agent-persona}", persona).replace(
            "{agent_persona}", persona
        )
    return template.replace("{existing_summary}", existing or "（无）").replace(
        "{conversation}", conversation
    )


def generate(
    messages: list[Message],
    model: ModelRunner,
    init_rounds: int | None = None,
    grow: int | None = None,
    prior_summary: str = "",
    room: str = "",
    call_observer: ModelCallObserver | None = None,
    *,
    cfg: Config | None = None,
) -> list[dict]:
    s = _settings_card_gen(cfg)
    if init_rounds is None:
        init_rounds = s.get("init_rounds", 14)
    if grow is None:
        grow = s.get("grow_rounds", 14)
    turn_cap = s.get("turn_cap", 1600)

    rounds = _ordered_rounds(messages)
    if not rounds:
        return []
    n = len(rounds)

    def call(existing: str, conversation: str) -> list[dict]:
        prompt = _fill_prompt(existing, conversation, room, cfg=cfg)
        raw = ""
        cards: list[dict] = []
        error: Exception | None = None
        try:
            raw = model.run(prompt)
            cards = parse_cards(raw)
            if not cards:
                raise RuntimeError("model output contained no parseable cards")
        except Exception as exc:
            error = exc
            raise
        finally:
            if call_observer is not None:
                call_observer(prompt, raw, cards, error, model_attempts(model))
        return cards

    if n <= init_rounds:
        conv = _render_window(messages, rounds[0], rounds[-1], turn_cap)
        return call(prior_summary or "（无）", conv)

    frozen: list[dict] = []
    seen_hi_idx = init_rounds - 1
    refeed_lo = rounds[0]
    conv = _render_window(messages, rounds[0], rounds[seen_hi_idx], turn_cap)
    cards = call(prior_summary or "（无）", conv)

    while seen_hi_idx < n - 1:
        if len(cards) >= 2:
            frozen = frozen + cards[:-1]
            refeed_lo = cards[-2]["turns"][1] or cards[-1]["turns"][0] or rounds[seen_hi_idx]
        elif not frozen:
            # Bootstrap: until the model has split the opening into at least
            # two cards, keep the whole current raw prefix in view.
            refeed_lo = rounds[0]
        # Else: frozen already holds earlier cards, so keep refeed_lo at the
        # existing frozen boundary rather than rewinding to rounds[0].
        new_hi_idx = min(seen_hi_idx + grow, n - 1)
        conv = _render_window(messages, refeed_lo, rounds[new_hi_idx], turn_cap)
        all_frozen = ([{"raw": prior_summary}] if prior_summary else []) + frozen
        existing = _cards_to_summary(all_frozen) if all_frozen else "（无）"
        cards = call(existing, conv)
        seen_hi_idx = new_hi_idx

    return frozen + cards


def process_session_cards(
    conn: sqlite3.Connection,
    run_id: str,
    session_id: str,
    model: ModelRunner,
    room: str,
    *,
    cfg: Config | None = None,
) -> list[dict]:
    return _rewrite_session_tail(
        conn, run_id, session_id, model, room, allow_noop=False, cfg=cfg
    )


def update_session_cards(
    conn: sqlite3.Connection,
    run_id: str,
    session_id: str,
    model: ModelRunner,
    room: str,
    *,
    cfg: Config | None = None,
) -> list[dict]:
    """增量更新：重写最后一张卡，保留已冻结的卡。"""
    return _rewrite_session_tail(
        conn, run_id, session_id, model, room, allow_noop=True, cfg=cfg
    )


def prepare_session_tail_window(
    conn: sqlite3.Connection,
    session_id: str,
    room: str,
    *,
    allow_noop: bool = True,
    build_prompt: bool = True,
    cfg: Config | None = None,
    source: str | None = None,
    branches_by_id: dict[str, tree_cards.TreeBranch] | None = None,
) -> TailWindowPlan | None:
    """Resolve branch/legacy tail rewrite state and slice the leading single window."""
    if not room or not room.strip():
        raise ValueError(f"room is required for session {session_id!r}")
    own_cards = get_session_cards(conn, session_id)
    branch, branches_by_id = tree_cards.resolve_tree_branch(
        conn,
        session_id,
        source=source,
        room=room,
        branches_by_id=branches_by_id,
    )
    if branch is not None:
        if not branch.rounds:
            return None
        if allow_noop and not tree_cards.branch_uncovered_rounds(conn, branch):
            return None
        effective_cards = tree_cards.effective_tree_cards(
            conn, branch, own_cards, branches_by_id
        )
        initial_context_round = branch.owned_round_start or 1
        plan = _plan_tail_rewrite(
            session_id, effective_cards, initial_context_round=initial_context_round
        )
        frozen_dicts = _rows_to_card_dicts(conn, plan.context_cards)
        prior_summary = _cards_to_summary(frozen_dicts) if frozen_dicts else ""
        messages = tree_cards.branch_messages_from_round(branch, plan.context_start_round)
        if not messages:
            return None
        card_source = branch.source
    else:
        effective_cards = _effective_existing_cards(conn, session_id, own_cards)
        all_messages = load_turns_from_round(conn, session_id, 1)
        if not all_messages:
            return None

        max_round = max(m.round for m in all_messages)
        last_effective_card = effective_cards[-1] if effective_cards else None
        covered_round = _covered_round_for(session_id, last_effective_card)
        if allow_noop and covered_round and covered_round >= max_round:
            return None

        fork = get_session_fork(conn, session_id)
        initial_context_round = fork["delta_start_round"] if fork else 1
        plan = _plan_tail_rewrite(
            session_id, effective_cards, initial_context_round=initial_context_round
        )

        frozen_dicts = _rows_to_card_dicts(conn, plan.context_cards)
        prior_summary = _cards_to_summary(frozen_dicts) if frozen_dicts else ""

        messages = load_turns_from_round(conn, session_id, plan.context_start_round)
        if not messages:
            return None
        card_source = source_for_session(conn, session_id, cfg=cfg)

    tail_covered_end = effective_cards[-1]["turn_end"] if effective_cards else None
    s = _settings_card_gen(cfg)
    init_rounds = s.get("init_rounds", 14)
    grow_rounds = s.get("grow_rounds", 14)
    turn_cap = s.get("turn_cap", 1600)
    rounds = _ordered_rounds(messages)
    if not rounds:
        return None
    end_idx = min(init_rounds, len(rounds)) - 1
    if tail_covered_end is not None and rounds[end_idx] <= tail_covered_end:
        uncovered_idx = next(
            (idx for idx, r in enumerate(rounds) if r > tail_covered_end),
            len(rounds) - 1,
        )
        end_idx = min(uncovered_idx + max(1, grow_rounds) - 1, len(rounds) - 1)
    window_end_round = rounds[end_idx]
    window_messages = [m for m in messages if m.round <= window_end_round]
    prompt: str | None = None
    if build_prompt:
        conv = _render_window(window_messages, rounds[0], window_end_round, turn_cap)
        prompt = _fill_prompt(prior_summary or "（无）", conv, room, cfg=cfg)
    return TailWindowPlan(
        session_id=session_id,
        room=room,
        card_source=card_source,
        branch=branch,
        plan=plan,
        prior_summary=prior_summary,
        messages=messages,
        window_messages=window_messages,
        window_end_round=window_end_round,
        prompt=prompt,
    )


def _sanitize_tail_commit_cards(
    plan: _TailRewritePlan,
    new_cards: list[dict],
    *,
    window_end_round: int | None = None,
) -> list[dict]:
    """Drop cards wholly inside frozen context and ensure forward coverage to window_end_round."""
    cards: list[dict] = []
    for card in new_cards:
        copied = dict(card)
        turns = list(card.get("turns") or [None, None])
        if len(turns) < 2:
            turns = (turns + [None, None])[:2]
        copied["turns"] = turns
        cards.append(copied)

    frozen_max_end = max(
        ((c["turn_end"] or c["turn_start"] or 0) for c in plan.context_cards),
        default=0,
    )
    if frozen_max_end > 0 and len(cards) > 1:
        has_new = any(
            (c["turns"][1] or c["turns"][0] or 0) > frozen_max_end for c in cards
        )
        if has_new:
            cards = [
                c
                for c in cards
                if not (
                    c["turns"][1] is not None
                    and c["turns"][1] <= frozen_max_end
                    and (c["turns"][0] is None or c["turns"][0] <= frozen_max_end)
                )
            ]

    if cards and window_end_round is not None:
        max_end = max(((c["turns"][1] or c["turns"][0] or 0) for c in cards), default=0)
        if max_end < window_end_round:
            if cards[-1]["turns"][0] is None:
                cards[-1]["turns"][0] = window_end_round
            cards[-1]["turns"][1] = window_end_round

    return cards


def commit_session_cards(
    conn: sqlite3.Connection,
    run_id: str,
    session_id: str,
    room: str,
    card_source: str,
    model_name: str,
    plan: _TailRewritePlan,
    branch: tree_cards.TreeBranch | None,
    messages: list[Message],
    new_cards: list[dict],
    *,
    window_end_round: int | None = None,
) -> list[dict]:
    """Atomically replace the owned tail card, insert new cards, bind nodes, and audit."""
    target_end = (
        window_end_round
        if window_end_round is not None
        else max((m.round for m in messages), default=None)
    )
    new_cards = _sanitize_tail_commit_cards(
        plan, new_cards, window_end_round=target_end
    )

    if plan.owned_tail_card_id is not None:
        delete_card(conn, plan.owned_tail_card_id)

    for i, c in enumerate(new_cards):
        c["session_id"] = session_id
        c["timestamp"] = _timestamp_for_card(messages, c)
        c["card_id"] = f"{session_id[:8]}#{plan.next_card_seq + i}"
        c["room"] = room
        c["model"] = model_name
        c["source"] = card_source
        insert_card(conn, c, label="pipeline", source_file="")
        lo, hi = c.get("turns", [None, None])[0], c.get("turns", [None, None])[1]
        if branch is not None:
            if lo is not None:
                attach_card_nodes_direct(
                    conn,
                    c["card_id"],
                    tree_cards.branch_node_ids_for_range(branch, lo, hi),
                )
        else:
            attach_card_nodes(conn, c["card_id"], session_id, lo, hi)

    rewrote_own_card = plan.owned_tail_card_id is not None
    step = "gen_cards_update" if rewrote_own_card else "gen_cards"
    summary = f"rewrite: -1 +{len(new_cards)} cards" if rewrote_own_card else f"{len(new_cards)} cards"
    record_model_call(
        conn, run_id, step, f"session={session_id}",
        summary, new_cards, session_id=session_id,
    )
    conn.commit()
    return new_cards


def _rewrite_session_tail(
    conn: sqlite3.Connection,
    run_id: str,
    session_id: str,
    model: ModelRunner,
    room: str,
    *,
    allow_noop: bool,
    cfg: Config | None = None,
) -> list[dict]:
    prepared = prepare_session_tail_window(
        conn, session_id, room, allow_noop=allow_noop, build_prompt=False, cfg=cfg
    )
    if prepared is None:
        return []

    window_no = 0

    def audit_call(prompt: str, raw: str, parsed: list[dict], error: Exception | None,
                   attempts: list[dict[str, object]]) -> None:
        nonlocal window_no
        window_no += 1
        rows = attempts or [{
            "attempt": 1,
            "status": "error" if error else "success",
            "returncode": None,
            "stdout": raw,
            "stderr": str(error) if error else "",
        }]
        for attempt in rows:
            stdout = str(attempt.get("stdout") or "")
            stderr = str(attempt.get("stderr") or "")
            raw_attempt = stdout or (f"(error: {stderr or error})" if error or stderr else "")
            meta = {
                "window": window_no,
                "attempt": attempt.get("attempt"),
                "status": attempt.get("status"),
                "returncode": attempt.get("returncode"),
                "parse_error": str(error) if error else None,
                "cards": parsed if not error else [],
            }
            record_model_call(
                conn, run_id,
                "gen_cards_attempt_error" if error else "gen_cards_attempt",
                prompt, raw_attempt, meta, session_id=session_id,
            )
        # 审计先于业务替换独立提交：后窗失败时，前面已经付费的输出仍可追查，
        # 而旧卡尚未被触碰，不会被这个 commit 提前落成半套业务状态。
        conn.commit()

    new_cards = generate(
        prepared.messages, model, prior_summary=prepared.prior_summary, room=room,
        call_observer=audit_call, cfg=cfg,
    )
    return commit_session_cards(
        conn,
        run_id,
        session_id,
        room,
        prepared.card_source,
        model.name,
        prepared.plan,
        prepared.branch,
        prepared.messages,
        new_cards,
    )


def _card_seq_num(card_id: str) -> int:
    if "#" not in card_id:
        return 0
    suffix = card_id.rsplit("#", 1)[1]
    return int(suffix) if suffix.isdigit() else 0


def _plan_tail_rewrite(
    session_id: str,
    effective_cards: list[sqlite3.Row],
    *,
    initial_context_round: int,
) -> _TailRewritePlan:
    """Separate readable context from the child/session-owned replacement tail."""
    if len(effective_cards) >= 2:
        context_cards = tuple(effective_cards[:-1])
        prev_end = context_cards[-1]["turn_end"] or 1
        tail_start = effective_cards[-1]["turn_start"]
        if tail_start is not None and tail_start > prev_end:
            context_start_round = min(tail_start, prev_end + 1)
        else:
            context_start_round = prev_end
    else:
        context_cards = ()
        context_start_round = initial_context_round

    effective_tail = effective_cards[-1] if effective_cards else None
    owned_tail_card_id = (
        effective_tail["card_id"]
        if effective_tail is not None and effective_tail["session_id"] == session_id
        else None
    )
    owned_prefix_cards = [
        row for row in context_cards if row["session_id"] == session_id
    ]
    owned_prefix_count = len(owned_prefix_cards)
    max_prefix_seq = max(
        (_card_seq_num(row["card_id"]) for row in owned_prefix_cards),
        default=0,
    )
    next_card_seq = max(owned_prefix_count, max_prefix_seq) + 1
    return _TailRewritePlan(
        context_cards=context_cards,
        context_start_round=context_start_round,
        owned_tail_card_id=owned_tail_card_id,
        owned_prefix_count=owned_prefix_count,
        next_card_seq=next_card_seq,
    )


def _effective_existing_cards(
    conn: sqlite3.Connection,
    session_id: str,
    own_cards: list[sqlite3.Row],
) -> list[sqlite3.Row]:
    fork = get_session_fork(conn, session_id)
    if not fork:
        return own_cards

    parent_cards = conn.execute(
        """
        SELECT * FROM cards
        WHERE session_id = ? AND turn_start <= ?
        ORDER BY turn_start
        """,
        (fork["parent_session_id"], fork["parent_fork_round"]),
    ).fetchall()

    if own_cards:
        first_own_start = own_cards[0]["turn_start"] or fork["delta_start_round"]
        parent_cards = [
            row for row in parent_cards
            if (row["turn_end"] or 0) <= first_own_start
        ]

    return [*parent_cards, *own_cards]


def _covered_round_for(session_id: str, card: sqlite3.Row | None) -> int | None:
    if card is None:
        return None
    if card["session_id"] != session_id:
        # A parent card is only virtual context for a fork child. It should make
        # us refeed like normal update, not prove the child branch is complete.
        return None
    return card["turn_end"]


def _timestamp_for_card(messages: list[Message], card: dict) -> str | None:
    turns = card.get("turns") or []
    lo = turns[0] if turns else None
    hi = turns[1] if len(turns) > 1 else lo
    if lo is not None:
        for message in reversed(messages):
            if message.timestamp and message.round >= lo and (hi is None or message.round <= hi):
                return message.timestamp
    return next((m.timestamp for m in reversed(messages) if m.timestamp), None)


def _rows_to_card_dicts(conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> list[dict]:
    result = []
    for r in rows:
        raw_row = conn.execute(
            "SELECT raw FROM card_raw WHERE card_id = ?", (r["card_id"],)
        ).fetchone()
        tags_rows = conn.execute(
            "SELECT tag FROM card_tags WHERE card_id = ?", (r["card_id"],)
        ).fetchall()
        result.append({
            "card_id": r["card_id"],
            "session_id": r["session_id"],
            "turns": [r["turn_start"], r["turn_end"]],
            "headline": r["headline"] or "",
            "share": r["share"] or "",
            "private": r["private"] or "",
            "tags": [t["tag"] for t in tags_rows],
            "raw": raw_row["raw"] if raw_row else "",
        })
    return result
