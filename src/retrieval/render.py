"""Card access logging and compact text rendering shared by CLI and MCP."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from timefmt import format_local_timestamp

from .types import CardDetail


def _db_path_from_conn(conn: sqlite3.Connection) -> Path | None:
    """Return the main database file path for a SQLite connection, or None if in-memory."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        name = row["name"] if isinstance(row, sqlite3.Row) else row[1]
        file_path = row["file"] if isinstance(row, sqlite3.Row) else row[2]
        if name == "main" and file_path:
            return Path(file_path)
    return None


def record_card_access(
    db_path: Path | None,
    card_ids: Sequence[str],
    viewer_label: str,
    *,
    source: str = "search",
    fallback_conn: sqlite3.Connection | None = None,
) -> None:
    """Log read-heat rows into ``card_access`` via a short-lived connection.

    Honors ``RECALL_NO_LOG=1`` and silently skips on SQLite lock/readonly errors
    so access logging never blocks or breaks read-only retrieval.
    """
    unique_ids = list(dict.fromkeys(cid for cid in card_ids if cid))
    if not unique_ids or os.environ.get("RECALL_NO_LOG") == "1":
        return
    now_iso = dt.datetime.now(dt.UTC).isoformat()
    rows = [(cid, viewer_label, source, now_iso) for cid in unique_ids]
    if db_path is not None:
        wconn: sqlite3.Connection | None = None
        try:
            wconn = sqlite3.connect(str(db_path), timeout=1.0)
            wconn.executemany(
                "INSERT INTO card_access (card_id, viewer, source, ts) VALUES (?, ?, ?, ?)",
                rows,
            )
            wconn.commit()
        except sqlite3.OperationalError:
            pass
        finally:
            if wconn is not None:
                wconn.close()
        return
    if fallback_conn is not None:
        try:
            fallback_conn.executemany(
                "INSERT INTO card_access (card_id, viewer, source, ts) VALUES (?, ?, ?, ?)",
                rows,
            )
            fallback_conn.commit()
        except sqlite3.OperationalError:
            pass


def _clip_text(text: str, limit: int | None) -> str:
    if limit is None or len(text) <= limit:
        return text
    return text[:limit] + "…[已截断]"


def _format_platter_lines_text(lines: Sequence[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for ln in lines:
        cid = ln.get("cluster_id") or "unclustered"
        dr = ln.get("date_range") or ["", ""]
        rng = f"{dr[0]}~{dr[1]}" if dr[0] or dr[1] else ""
        if out:
            out.append("")
        out.append(
            f"📁 [{cid}] {ln.get('window_cards', 0)}/{ln.get('total_cards', 0)}卡 {rng}  {ln.get('summary', '')}".rstrip()
        )
        out.extend(_format_timeline_items(ln.get("timeline", [])))
    return out


def _format_timeline_items(timeline_items: Sequence[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for item in timeline_items:
        if "folded" in item:
            fdr = item.get("date_range") or ["", ""]
            out.append(f"  … 折叠 {item['folded']} 张过程卡（{fdr[0]}~{fdr[1]}）")
        else:
            mark = "★" if item.get("is_key") else "📄"
            cl = f" [{item['cluster_id']}]" if item.get("cluster_id") else ""
            out.append(
                f"  {mark} {item['card_id']}  {item['local_time']}  [{item['room']}]{cl} {item['headline']}"
            )
            if item.get("why"):
                out.append(f"      ⌙ {item['why']}")
    return out


def format_card_detail(
    d: CardDetail,
    *,
    show_raw: bool = False,
    max_field_chars: int | None = None,
    max_raw_chars: int | None = None,
    meta: dict[str, Any] | None = None,
    siblings: Sequence[CardDetail] | None = None,
    selected_card_id: str | None = None,
    sibling_header: str | None = None,
    notes: Sequence[str] = (),
) -> tuple[str, int]:
    """Format one CardDetail into compact readable text; returns (text, raw_chars_used)."""
    lines: list[str] = [
        f"== {d.card_id} ==  {d.local_time}  [{d.room}]",
        f"headline: {_clip_text(d.headline, max_field_chars)}",
    ]
    if d.share:
        lines.append(f"\nshare: {_clip_text(d.share, max_field_chars)}")
    if d.private:
        lines.append(f"\nprivate: {_clip_text(d.private, max_field_chars)}")
    if d.tags:
        lines.append(f"\ntags: {' / '.join(d.tags)}")
    if meta is not None:
        meta_parts: list[str] = []
        cl = meta.get("cluster")
        if cl:
            meta_parts.append(f"簇: [{cl['cluster_id']}] {cl['summary']}")
        sal = meta.get("salience")
        if sal is not None:
            key_flag = " ★ 关键卡" if sal.get("is_key") else ""
            meta_parts.append(f"salience: {sal['salience']}{key_flag}")
        if meta_parts:
            lines.append("\n" + " | ".join(meta_parts))

    raw_used = 0
    if show_raw:
        if d.raw is None:
            lines.append(f"\n（原文仅同房间可见：{d.raw_unavailable or '请切换视角'}）")
        elif not d.raw:
            lines.append("\n（原文未入库）")
        else:
            lines.append(f"\n── 原文（{len(d.raw)} 条）──")
            truncated = False
            for t in d.raw:
                remaining = (max_raw_chars - raw_used) if max_raw_chars is not None else None
                if remaining is not None and remaining <= 0:
                    truncated = True
                    break
                text = t.text
                limit = max_field_chars
                if remaining is not None:
                    limit = min(limit, remaining) if limit is not None else remaining
                if limit is not None and len(text) > limit:
                    text = text[:limit] + "\n…[已截断]"
                    truncated = True
                raw_used += len(text)
                lines.append(f"\n[{t.speaker}] {t.local_time}")
                lines.append(text)
                if truncated:
                    break
            if truncated and not lines[-1].endswith("…[已截断]"):
                lines.append("…[原文已达长度上限，已截断]")
    elif d.turn_start is not None:
        lines.append(f"原文: 可按需展开（R{d.turn_start}–R{d.turn_end}）")

    if siblings is not None:
        header = sibling_header or f"同对话兄弟卡（{len(siblings)} 张）"
        lines.append(f"\n── {header} ──")
        for s in siblings:
            prefix = ""
            if selected_card_id is not None:
                prefix = "→ " if s.card_id == selected_card_id else "  "
            rng = f"R{s.turn_start}–R{s.turn_end}" if s.turn_start is not None else "R?"
            lines.append(f"{prefix}📄 {s.card_id}  {s.local_time}  {rng}  {s.headline}")

    if notes:
        lines.append("")
        for note in notes:
            lines.append(f"注：{note}")

    return "\n".join(lines).lstrip("\n"), raw_used


def _format_expanded_cards(
    cards: Sequence[CardDetail],
    *,
    show_raw: bool = False,
    max_field_chars: int | None = None,
    max_raw_chars: int | None = None,
) -> list[str]:
    blocks: list[str] = []
    remaining_raw = max_raw_chars
    for card_detail in cards:
        block, used = format_card_detail(
            card_detail,
            show_raw=show_raw,
            max_field_chars=max_field_chars,
            max_raw_chars=remaining_raw,
        )
        if remaining_raw is not None:
            remaining_raw = max(0, remaining_raw - used)
        blocks.append("")
        blocks.append(block)
    return blocks


def render_recall(
    res: dict[str, Any],
    *,
    show_raw: bool = False,
    notes: Sequence[str] = (),
    max_field_chars: int | None = None,
    max_raw_chars: int | None = None,
) -> str:
    """Render a recall_platter() result into the canonical compact text shared by CLI & MCP."""
    out: list[str] = []
    if res.get("warning"):
        out.append(f"⚠ {res['warning']}")

    kind = res.get("kind")
    if kind == "query":
        if res.get("total_hits", 0) == 0:
            hint = "" if res.get("mode") == "semantic" else "；试试切换语义检索或按时间范围浏览"
            out.append(f"（无命中）{hint}")
        else:
            out.extend(_format_platter_lines_text(res.get("lines", [])))
            other_branches = res.get("other_branches") or []
            if other_branches:
                out.append("\n── 其他相关枝条 ──")
                for b in other_branches:
                    out.append(
                        f"  📁 [{b['cluster_id']}] ({b['hit_count']}卡命中)  {b.get('summary', '')}"
                    )
                    top_hit = b.get("top_hit")
                    if top_hit:
                        out.append(
                            f"      ↳ {top_hit['card_id']}  {top_hit['local_time']}  "
                            f"[{top_hit['room']}] {top_hit['headline']}"
                        )
            other_hits = res.get("other_hits") or []
            if other_hits:
                out.append("\n── 其他命中 ──")
                for item in other_hits:
                    mark = "★" if item.get("is_key") else "📄"
                    out.append(
                        f"  {mark} {item['card_id']}  {item['local_time']}  "
                        f"[{item['room']}] {item['headline']}"
                    )
                    if item.get("why"):
                        out.append(f"      ⌙ {item['why']}")
            out.extend(
                _format_expanded_cards(
                    res.get("expanded_cards", []),
                    show_raw=show_raw,
                    max_field_chars=max_field_chars,
                    max_raw_chars=max_raw_chars,
                )
            )
        hist = res.get("history")
        if hist and hist.get("contexts"):
            out.append(f"\n── 原始对话命中（{len(hist['contexts'])} 条）──")
            for ctx in hist["contexts"]:
                ts = format_local_timestamp(ctx.get("observed_at"))
                out.append(f"  💬 [{ctx['room']}] {ts}  {_clip_text(ctx.get('preview', ''), 200)}")
                if ctx.get("snippet"):
                    out.append(f"      ⌙ {_clip_text(ctx['snippet'], max_field_chars)}")
    elif kind == "browse":
        out.extend(_format_platter_lines_text(res.get("lines", [])))
        rem = res.get("remaining_branches") or {}
        if rem.get("branch_count", 0) > 0:
            out.append(
                f"\n（其余 {rem['branch_count']} 个分支共 {rem['card_count']} 张；传 select='full' 或提高 max_lines 查看）"
            )
        out.extend(
            _format_expanded_cards(
                res.get("expanded_cards", []),
                show_raw=show_raw,
                max_field_chars=max_field_chars,
                max_raw_chars=max_raw_chars,
            )
        )
    elif kind == "tag_timeline":
        q_tag = res.get("tag", "")
        if res.get("total_cards", 0) == 0:
            out.append(f"（标签「{q_tag}」无可见命中；可换关键词直接搜索）")
        else:
            dr = res.get("date_range") or ["", ""]
            rng = f" {dr[0]}~{dr[1]}" if (dr[0] or dr[1]) else ""
            exp_tags = res.get("expanded_tags") or []
            syn_note = ""
            if len(exp_tags) > 1 or (
                len(exp_tags) == 1 and exp_tags[0].lower() != q_tag.strip().lower()
            ):
                shown = "、".join(exp_tags[:8])
                tail = f"…等{len(exp_tags)}个" if len(exp_tags) > 8 else ""
                syn_note = f"  （同义展开：{shown}{tail}）"
            fb_note = " [子串匹配]" if res.get("used_fallback") else ""
            out.append(
                f"🏷 [{q_tag}] {res.get('total_cards', 0)}卡 跨{res.get('cluster_count', 0)}簇{rng}{fb_note}{syn_note}".rstrip()
            )
            out.extend(_format_timeline_items(res.get("timeline", [])))
            out.extend(
                _format_expanded_cards(
                    res.get("expanded_cards", []),
                    show_raw=show_raw,
                    max_field_chars=max_field_chars,
                    max_raw_chars=max_raw_chars,
                )
            )
    elif kind == "sample":
        for item in res.get("cards", []):
            mark = "★" if item.get("is_key") else "📄"
            cl = f" [{item['cluster_id']}]" if item.get("cluster_id") else ""
            out.append(
                f"{mark} {item['card_id']}  {item['local_time']}  [{item['room']}]{cl} {item['headline']}"
            )
            if item.get("why"):
                out.append(f"    ⌙ {item['why']}")
        out.extend(
            _format_expanded_cards(
                res.get("expanded_cards", []),
                show_raw=show_raw,
                max_field_chars=max_field_chars,
                max_raw_chars=max_raw_chars,
            )
        )

    if notes:
        out.append("")
        for note in notes:
            out.append(f"注：{note}")

    return "\n".join(out).lstrip("\n")


def render_cluster(
    res: dict[str, Any],
    *,
    show_raw: bool = False,
    notes: Sequence[str] = (),
    max_field_chars: int | None = None,
    max_raw_chars: int | None = None,
) -> str:
    """Render a cluster_view() result into compact text shared by CLI & MCP."""
    out: list[str] = []
    if res.get("kind") == "directory":
        for c in res.get("communities", []):
            dr = c.get("date_range") or ["", ""]
            rng = f"{dr[0]}~{dr[1]}" if dr[0] or dr[1] else ""
            kind = "叶" if c.get("is_leaf") else "社区"
            out.append(
                f"📁 [{c['cluster_id']}] {c['size']:>3}卡 {rng} ({kind})  {c.get('summary', '')[:44]}"
            )
    else:
        path = res.get("path") or []
        if len(path) > 1:
            trail = " > ".join(f"[{p['cluster_id']}] {p['summary'][:24]}" for p in path[:-1])
            out.append(f"路径: {trail}")
        dr = res.get("date_range") or ["", ""]
        rng = f"{dr[0]}~{dr[1]}" if dr[0] or dr[1] else ""
        out.append(
            f"📁 [{res['cluster_id']}] {res.get('total_cards', 0)}卡 {rng}  {res.get('summary', '')}".rstrip()
        )
        children = res.get("children") or []
        if children:
            out.append("\n── 子分支 ──")
            for c in children:
                cdr = c.get("date_range") or ["", ""]
                crng = f"{cdr[0]}~{cdr[1]}" if cdr[0] or cdr[1] else ""
                kind = "叶" if c.get("is_leaf") else "社区"
                out.append(
                    f"  📁 [{c['cluster_id']}] {c['size']:>3}卡 {crng} ({kind})  {c.get('summary', '')[:44]}"
                )
        timeline_items = res.get("timeline") or []
        if timeline_items:
            if children:
                out.append("\n── 时间线 ──")
            out.extend(_format_timeline_items(timeline_items))
        out.extend(
            _format_expanded_cards(
                res.get("expanded_cards", []),
                show_raw=show_raw,
                max_field_chars=max_field_chars,
                max_raw_chars=max_raw_chars,
            )
        )

    if notes:
        out.append("")
        for note in notes:
            out.append(f"注：{note}")

    return "\n".join(out).lstrip("\n")
