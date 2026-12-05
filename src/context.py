"""Context module: render the recent-window event-card file per room.

Reads cards from the database and writes each enabled room's `cards-last-24.md`.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path

import config
import policy
from config import Config, load_settings
from policy import Field, parse_view
from timefmt import configured_timezone, format_local_date_time


def cards_path_for(viewer: str, *, cfg: Config | None = None) -> Path:
    active_cfg = cfg or config.load()
    room_cfg = active_cfg.room(viewer)
    if room_cfg is None or room_cfg.dir is None:
        raise ValueError(f"unknown room or missing dir for cards output: {viewer!r}")
    return room_cfg.dir / "cards-last-24.md"


# Compatibility alias for callers written before the output file was renamed.
context_path_for = cards_path_for


def rebuild_context(
    conn: sqlite3.Connection,
    viewer: str | None = None,
    *,
    cfg: Config | None = None,
) -> list[str]:
    active_cfg = cfg or config.load()
    if viewer is None:
        targets = active_cfg.rooms_with("cards_last24")
    else:
        room_cfg = active_cfg.room(viewer)
        if room_cfg is None or not room_cfg.has_output("cards_last24"):
            raise ValueError(f"room {viewer!r} is not enabled for cards_last24")
        targets = (room_cfg,)
    changed: list[str] = []
    for room_cfg in targets:
        if rebuild_context_for(conn, room_cfg.name, cfg=active_cfg):
            changed.append(room_cfg.name)
    return changed


def render_cards_last_24(
    conn: sqlite3.Connection,
    viewer: str,
    *,
    cfg: Config | None = None,
    include_body: bool = False,
) -> str:
    active_cfg = cfg or config.load()
    settings = active_cfg.settings or load_settings()
    s = settings.get("context", {})
    display_tz = configured_timezone()
    today = dt.datetime.now(display_tz).strftime("%Y-%m-%d")
    lookback = s.get("lookback_hours", 24)
    max_cards = s.get("max_cards", 80)
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=lookback)).isoformat()
    view = parse_view(viewer)
    visible_clause, visible_params = policy.where(view, Field.CARD_ROW, "cards")
    rows = conn.execute(
        f"""
        SELECT card_id, session_id, turn_start, turn_end, headline, share, private, timestamp, room
        FROM cards
        WHERE timestamp >= ?
          AND {visible_clause}
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (cutoff, *visible_params, max_cards),
    ).fetchall()
    rows = dedupe_context_rows(conn, rows)
    header_note = (
        f"最近{lookback}小时的事件卡（已展开可见正文）。过期条目从这里淡出，但仍留在 SQLite 中。"
        if include_body
        else (
            f"最近{lookback}小时的事件卡摘要。过期条目从这里淡出，但仍留在 SQLite 中供 recall 检索；"
            "行尾是卡片 id，`--card ID` 直接展开全文。"
        )
    )
    lines = [
        "# cards — last 24h",
        "",
        header_note,
    ]
    current_date = None
    for row in rows:
        date_str, time_str = format_local_date_time(row["timestamp"], display_tz)
        if date_str != current_date:
            current_date = date_str
            lines.append("")
            today_tag = "（今天）" if date_str == today else ""
            lines.append(f"--{date_str}{today_tag}--")
        content = row["headline"]
        room_tag = f" [{row['room']}]" if not view.includes(row["room"]) else ""
        lines.append(f"- {time_str} {content}{room_tag} ·{row['card_id']}")
        if include_body:
            parts: list[str] = []
            share_text = (row["share"] or "").strip()
            if share_text:
                parts.append(share_text)
            if policy.can_read_private(view, row):
                private_text = (row["private"] or "").strip()
                if private_text and private_text != share_text:
                    parts.append(private_text)
            for part in parts:
                for body_line in part.splitlines():
                    stripped = body_line.strip()
                    if stripped:
                        lines.append(f"  {stripped}")
    return "\n".join(lines) + "\n"


def rebuild_context_for(
    conn: sqlite3.Connection,
    viewer: str,
    *,
    cfg: Config | None = None,
) -> bool:
    active_cfg = cfg or config.load()
    text = render_cards_last_24(conn, viewer, cfg=active_cfg)
    path = cards_path_for(viewer, cfg=active_cfg)
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def dedupe_context_rows(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Hide exact duplicate card spans caused by copied Claude sessions."""
    seen: set[tuple[str, ...] | tuple[str, str]] = set()
    kept: list[sqlite3.Row] = []
    for row in rows:
        signature = card_source_span_signature(conn, row)
        if signature in seen:
            continue
        seen.add(signature)
        kept.append(row)
    return kept


def card_source_span_signature(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, ...] | tuple[str, str]:
    if row["turn_start"] is None:
        return ("card", row["card_id"])
    rows = conn.execute(
        """
        SELECT source_uuid
        FROM turns
        WHERE session_id = ?
          AND round >= ?
          AND (? IS NULL OR round <= ?)
        ORDER BY round, message_seq, line_no
        """,
        (row["session_id"], row["turn_start"], row["turn_end"], row["turn_end"]),
    ).fetchall()
    if not rows:
        return ("card", row["card_id"])
    return tuple(r["source_uuid"] for r in rows)
