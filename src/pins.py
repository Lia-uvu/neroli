"""Midlayer 模块（四）：每房间动态图钉板（curator_pins + curator_pin_cards）。

图钉按房间逻辑隔离，绑定永久主键 card_id 而非每晚重编的 cluster_id；
只做指针与简短进展笔记的持久化，通过 policy.where(Field.CARD_ROW) 保证跨房隐私边界。
"""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from typing import Any

import policy
import submitcheck
import treesnap
from policy import Field, View

DEFAULT_PINS_MAX_TOKENS = 800
_PIN_ID_RE = re.compile(r"^p(\d+)$")


def _pin_sort_key(pin_id: str) -> tuple[int, int, str]:
    m = _PIN_ID_RE.match(pin_id)
    if m:
        return (0, int(m.group(1)), pin_id)
    return (1, 0, pin_id)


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


def _short_date(ts: str | None) -> str:
    d = treesnap._local_date(ts)
    return "" if d == "—" else d[5:]


def notes_token_count(notes: Iterable[str]) -> int:
    """估算多枚图钉纸片（仅 note 正文）合计占用的 token 数。"""
    return sum(
        submitcheck.estimate_tokens(text)
        for raw in notes
        if (text := (raw or "").strip())
    )


def list_active_pins(conn: sqlite3.Connection, room: str) -> list[dict[str, Any]]:
    """返回指定房间所有 status='active' 的图钉，按 p1, p2, ... 排序。"""
    pin_rows = conn.execute(
        """
        SELECT pin_id, note, created_night, updated_night
        FROM curator_pins
        WHERE room = ? AND status = 'active'
        """,
        (room,),
    ).fetchall()
    if not pin_rows:
        return []

    active_ids = [row["pin_id"] for row in pin_rows]
    ph = ",".join("?" for _ in active_ids)
    card_rows = conn.execute(
        f"""
        SELECT pin_id, card_id, added_night
        FROM curator_pin_cards
        WHERE room = ? AND pin_id IN ({ph})
        ORDER BY added_night ASC, card_id ASC
        """,
        [room, *active_ids],
    ).fetchall()
    cards_by_pin: dict[str, list[str]] = {}
    for row in card_rows:
        cards_by_pin.setdefault(row["pin_id"], []).append(row["card_id"])

    pins = [
        {
            "id": row["pin_id"],
            "note": row["note"],
            "cards": cards_by_pin.get(row["pin_id"], []),
            "created_night": row["created_night"],
            "updated_night": row["updated_night"],
        }
        for row in pin_rows
    ]
    pins.sort(key=lambda item: _pin_sort_key(item["id"]))
    return pins


def render_pins_xml(
    conn: sqlite3.Connection,
    room: str,
    viewer: View,
    *,
    fresh_card_ids: set[str] | None = None,
    max_tokens: int = DEFAULT_PINS_MAX_TOKENS,
) -> str:
    """将当前房间活跃图钉板渲染为 XML，并标注容量水位与关联枝条的新卡动态。"""
    pins = list_active_pins(conn, room)
    if not pins:
        return (
            f'<pins empty="true" used_tokens="0" '
            f'max_tokens="{max_tokens}" remaining_tokens="{max_tokens}" />'
        )

    all_bound = sorted({cid for p in pins for cid in p["cards"]})
    visible_cards: dict[str, dict[str, Any]] = {}
    if all_bound:
        ph = ",".join("?" for _ in all_bound)
        vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
        rows = conn.execute(
            f"""
            SELECT c.card_id, c.timestamp, c.room, c.headline
            FROM cards c
            WHERE c.card_id IN ({ph}) AND {vis_sql}
            """,
            [*all_bound, *vis_params],
        ).fetchall()
        visible_cards = {r["card_id"]: dict(r) for r in rows}

    # 查找每个绑定卡当前所属主枝（cluster_members.role='primary'），再查枝内新卡
    pin_fresh: dict[str, list[dict[str, Any]]] = {}
    fresh_set = fresh_card_ids or set()
    if all_bound and fresh_set:
        bound_vis = [cid for cid in all_bound if cid in visible_cards]
        if bound_vis:
            bph = ",".join("?" for _ in bound_vis)
            cm_rows = conn.execute(
                f"""
                SELECT card_id, cluster_id
                FROM cluster_members
                WHERE role = 'primary' AND card_id IN ({bph})
                """,
                bound_vis,
            ).fetchall()
            card_clusters: dict[str, set[str]] = {}
            all_clusters: set[str] = set()
            for r in cm_rows:
                card_clusters.setdefault(r["card_id"], set()).add(r["cluster_id"])
                all_clusters.add(r["cluster_id"])

            if all_clusters:
                cph = ",".join("?" for _ in sorted(all_clusters))
                f_list = sorted(fresh_set)
                fph = ",".join("?" for _ in f_list)
                vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
                fresh_rows = conn.execute(
                    f"""
                    SELECT cm.cluster_id, c.card_id, c.timestamp, c.room, c.headline
                    FROM cluster_members cm
                    JOIN cards c ON c.card_id = cm.card_id
                    WHERE cm.role = 'primary'
                      AND cm.cluster_id IN ({cph})
                      AND c.card_id IN ({fph})
                      AND {vis_sql}
                    ORDER BY c.timestamp ASC, c.card_id ASC
                    """,
                    [*sorted(all_clusters), *f_list, *vis_params],
                ).fetchall()
                fresh_by_cluster: dict[str, list[dict[str, Any]]] = {}
                for r in fresh_rows:
                    fresh_by_cluster.setdefault(r["cluster_id"], []).append(dict(r))

                for p in pins:
                    p_bound = set(p["cards"])
                    seen: dict[str, dict[str, Any]] = {}
                    for cid in p["cards"]:
                        for clid in card_clusters.get(cid, ()):
                            for fc in fresh_by_cluster.get(clid, ()):
                                if fc["card_id"] not in p_bound:
                                    seen[fc["card_id"]] = fc
                    if seen:
                        items = sorted(
                            seen.values(),
                            key=lambda c: ((c.get("timestamp") or ""), c["card_id"]),
                        )[:5]
                        pin_fresh[p["id"]] = items

    used_tokens = notes_token_count(p["note"] for p in pins)
    remaining_tokens = max_tokens - used_tokens
    lines = [
        f'<pins count="{len(pins)}" used_tokens="{used_tokens}" '
        f'max_tokens="{max_tokens}" remaining_tokens="{remaining_tokens}">'
    ]
    for p in pins:
        vis_bound = [cid for cid in p["cards"] if cid in visible_cards]
        cards_attr = ", ".join(vis_bound)
        lines.append(
            f'  <pin id="{_xml_attr(p["id"])}" updated="{_xml_attr(p["updated_night"])}" cards="{_xml_attr(cards_attr)}">'
        )
        note_text = (p["note"] or "").strip()
        if note_text:
            for note_line in note_text.splitlines():
                lines.append(f"    {note_line}")
        for fc in pin_fresh.get(p["id"], ()):
            d = _short_date(fc.get("timestamp"))
            dstr = f"{d} " if d else ""
            rstr = f"[{fc['room']}] " if fc.get("room") else ""
            lines.append(
                f"    <new_activity>✦ {dstr}{rstr}{fc['headline']} ({fc['card_id']})</new_activity>"
            )
        lines.append("  </pin>")
    lines.append("</pins>")
    return "\n".join(lines)


def _active_pin_notes(conn: sqlite3.Connection, room: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT pin_id, note FROM curator_pins WHERE room = ? AND status = 'active'",
        (room,),
    ).fetchall()
    return {r["pin_id"]: (r["note"] or "").strip() for r in rows}


def _simulate_pin_notes(
    active_notes: dict[str, str], pin_ops: Any
) -> dict[str, str]:
    """在内存里模拟应用已通过格式校验的 pin_ops，返回更新后的 {id: note}。"""
    sim = dict(active_notes)
    if not isinstance(pin_ops, list):
        return sim
    for idx, entry in enumerate(pin_ops, start=1):
        if not isinstance(entry, dict):
            continue
        op = entry.get("op")
        if op == "add":
            sim[f"__new_{idx}"] = str(entry.get("note") or "").strip()
        elif op == "update":
            pid = str(entry.get("id") or "").strip()
            if pid in sim and "note" in entry and entry["note"] is not None:
                sim[pid] = str(entry["note"]).strip()
        elif op == "remove":
            pid = str(entry.get("id") or "").strip()
            sim.pop(pid, None)
    return sim


def board_usage_after_ops(
    conn: sqlite3.Connection,
    room: str,
    pin_ops: Any,
) -> tuple[int, int]:
    """返回模拟应用 pin_ops 后活跃图钉的（枚数, note 总 token）。"""
    sim = _simulate_pin_notes(_active_pin_notes(conn, room), pin_ops)
    return len(sim), notes_token_count(sim.values())


def validate_pin_ops(
    conn: sqlite3.Connection,
    room: str,
    viewer: View,
    pin_ops: Any,
    *,
    max_tokens: int | None = None,
) -> list[str]:
    """在数据库层校验 pin_ops 引用到的 pin_id、card_id 与总 token 预算。"""
    if pin_ops is None or pin_ops == []:
        return []
    if not isinstance(pin_ops, list):
        return ["pin_ops 必须是操作列表"]

    active_notes = _active_pin_notes(conn, room)
    active_ids = set(active_notes)

    referenced_cards: set[str] = set()
    for entry in pin_ops:
        if not isinstance(entry, dict):
            continue
        op = entry.get("op")
        if op == "add":
            referenced_cards.update(_dedup_ids(entry.get("cards")))
        elif op == "update":
            referenced_cards.update(_dedup_ids(entry.get("add_cards")))

    visible_cards: set[str] = set()
    if referenced_cards:
        cids = sorted(referenced_cards)
        ph = ",".join("?" for _ in cids)
        vis_sql, vis_params = policy.where(viewer, Field.CARD_ROW, "c")
        rows = conn.execute(
            f"SELECT c.card_id FROM cards c WHERE c.card_id IN ({ph}) AND {vis_sql}",
            [*cids, *vis_params],
        ).fetchall()
        visible_cards = {r["card_id"] for r in rows}

    errors: list[str] = []
    removed_ids: set[str] = set()
    for idx, entry in enumerate(pin_ops, start=1):
        if not isinstance(entry, dict):
            errors.append(f"pin_ops[{idx}] 必须是对象")
            continue
        op = entry.get("op")
        if op == "add":
            cards = _dedup_ids(entry.get("cards"))
            missing = [cid for cid in cards if cid not in visible_cards]
            if missing:
                errors.append(
                    f"pin_ops[{idx}] (add) 引用了不存在或无权查看的 card_id: {', '.join(missing)}"
                )
        elif op == "update":
            pid = str(entry.get("id") or "").strip()
            if not pid or pid not in active_ids:
                errors.append(f"pin_ops[{idx}] (update) 找不到活跃图钉 {pid!r}")
            elif pid in removed_ids:
                errors.append(f"pin_ops[{idx}] (update) 不能更新同批次已移除的图钉 {pid!r}")
            add_cards = _dedup_ids(entry.get("add_cards"))
            missing = [cid for cid in add_cards if cid not in visible_cards]
            if missing:
                errors.append(
                    f"pin_ops[{idx}] (update {pid}) 引用了不存在或无权查看的 card_id: {', '.join(missing)}"
                )
        elif op == "remove":
            pid = str(entry.get("id") or "").strip()
            if not pid or pid not in active_ids:
                errors.append(f"pin_ops[{idx}] (remove) 找不到活跃图钉 {pid!r}")
            elif pid in removed_ids:
                errors.append(f"pin_ops[{idx}] (remove) 重复移除图钉 {pid!r}")
            else:
                removed_ids.add(pid)
        else:
            errors.append(f"pin_ops[{idx}] 不支持的操作类型 {op!r}")

    if not errors and max_tokens is not None:
        sim = _simulate_pin_notes(active_notes, pin_ops)
        total_tokens = notes_token_count(sim.values())
        allowed = int(max_tokens * submitcheck.TOKEN_SLACK)
        if total_tokens > allowed:
            errors.append(
                f"图钉板更新后约 {total_tokens} token，上限 {max_tokens}"
                f"（校验宽限到 {allowed}），超出 {total_tokens - allowed}"
                f"——请合并、精简旧纸片或拔掉已翻篇的图钉再交"
            )

    return errors


def _next_pin_num(conn: sqlite3.Connection, room: str) -> int:
    rows = conn.execute(
        "SELECT pin_id FROM curator_pins WHERE room = ?",
        (room,),
    ).fetchall()
    max_num = 0
    for r in rows:
        m = _PIN_ID_RE.match(r["pin_id"] or "")
        if m:
            max_num = max(max_num, int(m.group(1)))
    return max_num + 1


def apply_pin_ops(
    conn: sqlite3.Connection,
    room: str,
    night: str,
    pin_ops: Any,
) -> dict[str, int]:
    """在同一事务内执行已校验的 pin_ops（不自动 commit）。"""
    counts = {"added": 0, "updated": 0, "removed": 0}
    if not pin_ops:
        return counts

    next_num = _next_pin_num(conn, room)
    for entry in pin_ops:
        op = entry.get("op")
        if op == "add":
            pin_id = f"p{next_num}"
            next_num += 1
            note = str(entry.get("note") or "").strip()
            conn.execute(
                """
                INSERT INTO curator_pins (pin_id, room, note, status, created_night, updated_night)
                VALUES (?, ?, ?, 'active', ?, ?)
                """,
                (pin_id, room, note, night, night),
            )
            for cid in _dedup_ids(entry.get("cards")):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO curator_pin_cards (room, pin_id, card_id, added_night)
                    VALUES (?, ?, ?, ?)
                    """,
                    (room, pin_id, cid, night),
                )
            counts["added"] += 1
        elif op == "update":
            pin_id = str(entry.get("id") or "").strip()
            if "note" in entry and entry["note"] is not None:
                note = str(entry["note"]).strip()
                conn.execute(
                    "UPDATE curator_pins SET note = ?, updated_night = ? WHERE room = ? AND pin_id = ?",
                    (note, night, room, pin_id),
                )
            else:
                conn.execute(
                    "UPDATE curator_pins SET updated_night = ? WHERE room = ? AND pin_id = ?",
                    (night, room, pin_id),
                )
            for cid in _dedup_ids(entry.get("add_cards")):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO curator_pin_cards (room, pin_id, card_id, added_night)
                    VALUES (?, ?, ?, ?)
                    """,
                    (room, pin_id, cid, night),
                )
            for cid in _dedup_ids(entry.get("remove_cards")):
                conn.execute(
                    "DELETE FROM curator_pin_cards WHERE room = ? AND pin_id = ? AND card_id = ?",
                    (room, pin_id, cid),
                )
            counts["updated"] += 1
        elif op == "remove":
            pin_id = str(entry.get("id") or "").strip()
            conn.execute(
                "UPDATE curator_pins SET status = 'archived', updated_night = ? WHERE room = ? AND pin_id = ?",
                (night, room, pin_id),
            )
            counts["removed"] += 1

    return counts
