"""事件卡生成：滚动窗口 + 冻结-重喂机制。

从 pipeline-lab/cluster_lab/gen_cards.py 移植。
核心算法：
  1. 把 session 的 turns 按 init_rounds 轮一批喂模型出卡。
  2. 冻结除最后一张卡以外的所有卡；从倒数第二张卡的 turn_end 重喂，
     让最后一张卡和新 turns 一起重判，避免窗口边界切断话题。
  3. 重复直到所有 turns 处理完毕。
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import config
from config import MEMORY, Config, agent_name, default_persona_path, fill_username, load_settings, user_name
from db import (
    attach_card_nodes,
    delete_card,
    get_session_cards,
    get_session_fork,
    insert_card,
    is_tree_card_session,
    load_turns_from_round,
    record_model_call,
    source_for_session,
    tree_session_has_uncovered_nodes,
)
from memory_types import Message
from model import ModelRunner, model_attempts

PROMPTS_DIR = MEMORY / "prompts"
PROMPT_FILE = PROMPTS_DIR / "gen-cards-prompt.md"

CARD_RE = re.compile(r"turns?\s*[:：]\s*R?([0-9]+)\s*[-–]?\s*R?([0-9]*)", re.I)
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


def _settings_card_gen() -> dict:
    return load_settings().get("card_gen", {})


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
    return path.read_text(encoding="utf-8").strip()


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


def parse_cards(text: str) -> list[dict]:
    idxs = [m.start() for m in re.finditer(r"(?mi)^\s*turns?\s*[:：]\s*R?[0-9]+", text)]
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
                rf"(?mi)^[ \t]*{name}[ \t]*[:：][ \t]*(.*?)(?=\n[ \t]*(?:headline|share|private|tags|turns?)[ \t]*[:：]|\Z)",
                blk, re.S,
            )
            return mm.group(1).strip() if mm else ""

        cards.append({
            "turns": [lo, hi],
            "headline": field("headline"),
            "share": field("share"),
            "private": field("private"),
            "tags": [t for t in re.split(r"[/、,，\s]+", field("tags")) if t],
            "raw": block,
        })
    return cards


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
    s = _settings_card_gen()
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
    conv = _render_window(messages, rounds[0], rounds[seen_hi_idx], turn_cap)
    cards = call(prior_summary or "（无）", conv)

    while seen_hi_idx < n - 1:
        if len(cards) >= 2:
            frozen = frozen + cards[:-1]
            refeed_lo = cards[-2]["turns"][1] or cards[-1]["turns"][0] or rounds[seen_hi_idx]
        else:
            # Bootstrap: until the model has split the opening into at least
            # two cards, keep the whole current raw prefix in view.
            refeed_lo = rounds[0]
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
    if not room or not room.strip():
        raise ValueError(f"room is required for session {session_id!r}")
    own_cards = get_session_cards(conn, session_id)
    effective_cards = _effective_existing_cards(conn, session_id, own_cards)
    all_messages = load_turns_from_round(conn, session_id, 1)
    if not all_messages:
        return []

    max_round = max(m.round for m in all_messages)
    last_effective_card = effective_cards[-1] if effective_cards else None
    covered_round = _covered_round_for(session_id, last_effective_card)
    if allow_noop:
        if is_tree_card_session(conn, session_id):
            if not tree_session_has_uncovered_nodes(conn, session_id):
                return []
        elif covered_round and covered_round >= max_round:
            return []

    fork = get_session_fork(conn, session_id)
    initial_context_round = fork["delta_start_round"] if fork else 1
    plan = _plan_tail_rewrite(
        session_id, effective_cards, initial_context_round=initial_context_round
    )

    frozen_dicts = _rows_to_card_dicts(conn, plan.context_cards)
    prior_summary = _cards_to_summary(frozen_dicts) if frozen_dicts else ""

    messages = load_turns_from_round(conn, session_id, plan.context_start_round)
    if not messages:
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
        messages, model, prior_summary=prior_summary, room=room,
        call_observer=audit_call, cfg=cfg,
    )

    if plan.owned_tail_card_id is not None:
        delete_card(conn, plan.owned_tail_card_id)

    for i, c in enumerate(new_cards):
        c["session_id"] = session_id
        c["timestamp"] = _timestamp_for_card(messages, c)
        c["card_id"] = f"{session_id[:8]}#{plan.owned_prefix_count + i + 1}"
        c["room"] = room
        c["model"] = model.name
        c["source"] = source_for_session(conn, session_id)
        insert_card(conn, c, label="pipeline", source_file="")
        attach_card_nodes(
            conn,
            c["card_id"],
            session_id,
            c.get("turns", [None, None])[0],
            c.get("turns", [None, None])[1],
        )

    rewrote_own_card = plan.owned_tail_card_id is not None
    step = "gen_cards_update" if rewrote_own_card else "gen_cards"
    summary = f"rewrite: -1 +{len(new_cards)} cards" if rewrote_own_card else f"{len(new_cards)} cards"
    record_model_call(
        conn, run_id, step, f"session={session_id}",
        summary, new_cards, session_id=session_id,
    )
    conn.commit()
    return new_cards


def _plan_tail_rewrite(
    session_id: str,
    effective_cards: list[sqlite3.Row],
    *,
    initial_context_round: int,
) -> _TailRewritePlan:
    """Separate readable context from the child/session-owned replacement tail."""
    if len(effective_cards) >= 2:
        context_cards = tuple(effective_cards[:-1])
        context_start_round = context_cards[-1]["turn_end"] or 1
    else:
        context_cards = ()
        context_start_round = initial_context_round

    effective_tail = effective_cards[-1] if effective_cards else None
    owned_tail_card_id = (
        effective_tail["card_id"]
        if effective_tail is not None and effective_tail["session_id"] == session_id
        else None
    )
    owned_prefix_count = sum(
        1 for row in context_cards if row["session_id"] == session_id
    )
    return _TailRewritePlan(
        context_cards=context_cards,
        context_start_round=context_start_round,
        owned_tail_card_id=owned_tail_card_id,
        owned_prefix_count=owned_prefix_count,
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
