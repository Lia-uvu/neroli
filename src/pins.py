"""Midlayer 模块（四）：每房间极简卡片图钉表（curator_pinned_cards）。

图钉按房间逻辑隔离，直接钉选永久主键 card_id（无二手笔记、不绑每晚重编的 cluster_id）；
通过 policy.where(Field.CARD_ROW) 与 policy.redact(Field.CARD) 保证跨房隐私边界。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any

import policy
import submitcheck
import timefmt
from policy import Field, View

DEFAULT_PINS_MAX_CARDS = 25


def _xml_attr(val: str) -> str:
    return (
        val.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _dedup_ids(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        cid = item.strip()
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def has_pin_ops(pin_ops: Any) -> bool:
    """判断 pin_ops 是否包含至少一条 pin 或 unpin 操作。"""
    if not isinstance(pin_ops, dict):
        return False
    return bool(_dedup_ids(pin_ops.get("pin")) or _dedup_ids(pin_ops.get("unpin")))


def _normalize_room(room: str) -> str:
    if not isinstance(room, str):
        raise ValueError(f"room must be a non-empty single room name, got {room!r}")
    name = room.strip()
    if not name or name == "*" or "," in name:
        raise ValueError(f"room must be a single concrete room name, got {room!r}")
    return name


def _active_pin_ids(conn: sqlite3.Connection, room: str) -> set[str]:
    norm_room = _normalize_room(room)
    rows = conn.execute(
        "SELECT card_id FROM curator_pinned_cards WHERE room = ? AND status = 'active'",
        (norm_room,),
    ).fetchall()
    return {r["card_id"] for r in rows}


def _visible_active_pin_ids(
    conn: sqlite3.Connection, room: str, viewer: View
) -> set[str]:
    norm_room = _normalize_room(room)
    room_sql, room_params = policy.room_filter_sql([norm_room], "p")
    vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
    rows = conn.execute(
        f"""
        SELECT p.card_id
        FROM curator_pinned_cards p
        JOIN cards c ON c.card_id = p.card_id
        WHERE {room_sql} AND p.status = 'active' AND {vis_sql}
        """,
        [*room_params, *vis_params],
    ).fetchall()
    return {r["card_id"] for r in rows}


def list_active_pins(
    conn: sqlite3.Connection, room: str, viewer: View | None = None
) -> list[dict[str, Any]]:
    """返回指定房间所有当前可见的 status='active' 图钉卡片，按卡片时间正序排列。"""
    norm_room = _normalize_room(room)
    eff_viewer = viewer if viewer is not None else policy.parse_view(norm_room)
    room_sql, room_params = policy.room_filter_sql([norm_room], "p")
    vis_sql, vis_params = policy.where(eff_viewer, Field.CARD_ROW, "c")
    rows = conn.execute(
        f"""
        SELECT p.card_id, p.pinned_night, p.updated_night
        FROM curator_pinned_cards p
        JOIN cards c ON c.card_id = p.card_id
        WHERE {room_sql} AND p.status = 'active' AND {vis_sql}
        ORDER BY c.timestamp ASC, p.card_id ASC
        """,
        [*room_params, *vis_params],
    ).fetchall()
    return [
        {
            "card_id": row["card_id"],
            "pinned_night": row["pinned_night"],
            "updated_night": row["updated_night"],
        }
        for row in rows
    ]


def render_pins_xml(
    conn: sqlite3.Connection,
    room: str,
    viewer: View,
    *,
    max_cards: int = DEFAULT_PINS_MAX_CARDS,
    omit_when_empty: bool = False,
    tz: dt.tzinfo | None = None,
) -> str:
    """将当前房间活跃图钉卡片以全文展开方式渲染为 XML。"""
    norm_room = _normalize_room(room)
    room_sql, room_params = policy.room_filter_sql([norm_room], "p")
    vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
    rows = conn.execute(
        f"""
        SELECT c.card_id, c.timestamp, c.room, c.headline, c.share, c.private
        FROM curator_pinned_cards p
        JOIN cards c ON c.card_id = p.card_id
        WHERE {room_sql} AND p.status = 'active' AND {vis_sql}
        ORDER BY c.timestamp ASC, c.card_id ASC
        """,
        [*room_params, *vis_params],
    ).fetchall()
    if not rows:
        if omit_when_empty:
            return ""
        return f'<pins count="0" max="{max_cards}" remaining="{max_cards}" />'

    count = len(rows)
    remaining = max_cards - count
    lines = [f'<pins count="{count}" max="{max_cards}" remaining="{remaining}">']
    for row in rows:
        card = policy.redact(viewer, Field.CARD, dict(row))
        local_ts = timefmt.format_local_timestamp(card.get("timestamp"), tz=tz)
        lines.append(
            f'<card id="{_xml_attr(str(card["card_id"]))}" '
            f'time="{_xml_attr(local_ts)}" '
            f'room="{_xml_attr(str(card.get("room") or ""))}">'
        )
        headline = str(card.get("headline") or "").strip()
        lines.append(f"headline: {headline}")
        share = str(card.get("share") or "").strip()
        if share:
            lines.append(f"share: {share}")
        private = str(card.get("private") or "").strip()
        if private:
            lines.append(f"private: {private}")
        lines.append("</card>")
    lines.append("</pins>")
    return "\n".join(lines)


def _simulate_active_ids(active_ids: set[str], pin_ops: Any) -> set[str]:
    if not isinstance(pin_ops, dict):
        return set(active_ids)
    pin_ids = set(_dedup_ids(pin_ops.get("pin")))
    unpin_ids = set(_dedup_ids(pin_ops.get("unpin")))
    return (active_ids - unpin_ids) | pin_ids


def board_usage_after_ops(
    conn: sqlite3.Connection,
    room: str,
    pin_ops: Any,
    viewer: View | None = None,
) -> int:
    """返回模拟应用 pin_ops 后该房间当前可见活跃图钉卡片总数。"""
    norm_room = _normalize_room(room)
    eff_viewer = viewer if viewer is not None else policy.parse_view(norm_room)
    return len(_simulate_active_ids(_visible_active_pin_ids(conn, norm_room, eff_viewer), pin_ops))


def validate_pin_ops(
    conn: sqlite3.Connection,
    room: str,
    viewer: View,
    pin_ops: Any,
    *,
    max_cards: int | None = None,
) -> list[str]:
    """校验 pin_ops 的格式、卡片可见性、活跃状态以及图钉数量硬上限（即使无改动也检查上限）。"""
    norm_room = _normalize_room(room)
    errors = submitcheck._check_pin_ops(pin_ops)
    if errors:
        return errors

    active_ids = _visible_active_pin_ids(conn, norm_room, viewer)
    pin_ids = _dedup_ids(pin_ops.get("pin")) if isinstance(pin_ops, dict) else []
    unpin_ids = _dedup_ids(pin_ops.get("unpin")) if isinstance(pin_ops, dict) else []

    if pin_ids:
        ph = ",".join("?" for _ in pin_ids)
        vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
        rows = conn.execute(
            f"SELECT c.card_id FROM cards c WHERE c.card_id IN ({ph}) AND {vis_sql}",
            [*pin_ids, *vis_params],
        ).fetchall()
        visible_cards = {r["card_id"] for r in rows}
        missing = [cid for cid in pin_ids if cid not in visible_cards]
        if missing:
            errors.append(
                f"pin_ops.pin 引用了不存在或无权查看的 card_id: {', '.join(missing)}"
            )

    if unpin_ids:
        not_active = [cid for cid in unpin_ids if cid not in active_ids]
        if not_active:
            errors.append(
                f"pin_ops.unpin 引用了当前未钉选的 card_id: {', '.join(not_active)}"
            )

    if not errors and max_cards is not None:
        after = _simulate_active_ids(active_ids, pin_ops)
        if len(after) > max_cards:
            errors.append(
                f"图钉数量将达到 {len(after)} 张，超过上限 {max_cards} 张"
                f"（超出 {len(after) - max_cards} 张）——请先 unpin 一部分再交"
            )

    return errors


def apply_pin_ops(
    conn: sqlite3.Connection,
    room: str,
    night: str,
    pin_ops: Any,
) -> dict[str, int]:
    """在同一事务内执行已校验的 pin_ops（不自动 commit）。"""
    norm_room = _normalize_room(room)
    counts = {"pinned": 0, "unpinned": 0}
    if not isinstance(pin_ops, dict):
        return counts

    unpin_ids = _dedup_ids(pin_ops.get("unpin"))
    pin_ids = _dedup_ids(pin_ops.get("pin"))
    active_ids = _active_pin_ids(conn, norm_room)

    for cid in unpin_ids:
        cur = conn.execute(
            """
            UPDATE curator_pinned_cards
            SET status = 'archived', updated_night = ?
            WHERE room = ? AND card_id = ? AND status = 'active'
            """,
            (night, norm_room, cid),
        )
        if cur.rowcount:
            counts["unpinned"] += 1
            active_ids.discard(cid)

    for cid in pin_ids:
        if cid in active_ids:
            continue
        conn.execute(
            """
            INSERT INTO curator_pinned_cards (room, card_id, status, pinned_night, updated_night)
            VALUES (?, ?, 'active', ?, ?)
            ON CONFLICT(room, card_id) DO UPDATE SET
              status = 'active',
              pinned_night = excluded.pinned_night,
              updated_night = excluded.updated_night
            """,
            (norm_room, cid, night, night),
        )
        counts["pinned"] += 1
        active_ids.add(cid)

    return counts
