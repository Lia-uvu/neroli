"""Unified CLI entrypoint for Neroli retrieval."""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import quote

import config
from db import DB, connect
from policy import View, parse_view

from .access import _db_path_from_conn, record_card_access
from .cards import _load_card_details, card, card_metadata, card_siblings
from .platter import cluster_view, recall_platter
from .render import (
    _format_expanded_cards,
    format_card_detail,
    render_cluster,
    render_recall,
)
from .types import CardDetail, CardHit


def _open_cli_db(db_path: Path, *, readonly: bool) -> sqlite3.Connection:
    if readonly:
        resolved = db_path.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"database does not exist: {resolved}")
        uri = f"file:{quote(str(resolved), safe='/')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    return connect(db_path)


def _parse_rooms_arg(raw_rooms: list[str] | None) -> list[str] | None:
    if not raw_rooms:
        return None
    out: list[str] = []
    for item in raw_rooms:
        for part in item.split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out or None


def _infer_viewer_from_cwd(cwd: Path | None = None) -> str | None:
    try:
        cfg = config.load()
    except (FileNotFoundError, ValueError, OSError):
        return None
    here = (cwd or Path.cwd()).resolve()
    best: tuple[int, str] | None = None
    for room in cfg.rooms:
        if room.dir is None:
            continue
        room_dir = room.dir.resolve()
        if here.is_relative_to(room_dir):
            depth = len(room_dir.parts)
            if best is None or depth > best[0]:
                best = (depth, room.name)
    return best[1] if best is not None else None


def _build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="recall 统一检索 CLI（view-first）")
    ap.add_argument("query", nargs="*", help="关键词或语义查询（支持多词）")
    ap.add_argument(
        "--viewer",
        default=os.environ.get("NEROLI_VIEWER"),
        help="房间视角（如 room-a、room-a,room-b、*；在房间目录内自动推断，目录外默认仅看各房 share 并提示）",
    )
    ap.add_argument("--db", type=Path, default=DB, help="SQLite 数据库路径")
    ap.add_argument(
        "--readonly",
        action="store_true",
        help="只读连接主库（mode=ro + query_only=ON）且不写 card_access",
    )
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument(
        "--mode",
        choices=["keyword", "semantic", "auto"],
        default="auto",
        help="检索模式（auto | keyword | semantic）",
    )
    ap.add_argument(
        "--select",
        choices=["platter", "full"],
        default=None,
        help="时间/概览拼盘层级（platter | full；指定 --cluster 时默认 full 展开全部标题）",
    )
    ap.add_argument(
        "--rooms",
        "--room",
        dest="rooms",
        nargs="+",
        default=None,
        help="结果房间过滤（可配合 --time / --cluster / 查询缩窄结果，支持多房或逗号分隔；不扩展权限）",
    )
    ap.add_argument("--top", action="store_true", help="列可见顶层社区")
    ap.add_argument("--cluster", metavar="ID", help="展开社区（拼盘时间线 + 展开卡）")
    ap.add_argument(
        "--tag",
        metavar="TAG",
        help="按标签/规范实体拉跨簇时间线（自动经 tag_entity_map 展开同义标签，默认展开全部标题）",
    )
    ap.add_argument("--card", nargs="+", metavar="ID", help="展开单卡或多卡全文")
    ap.add_argument(
        "--raw", action="store_true",
        help="可选、默认关闭：展开卡片附带原始对话节点（仅 R2 同房视角；原文很长，默认尽量不开，先看卡正文）",
    )
    ap.add_argument(
        "--raw-context", type=int, default=0, metavar="N",
        help="配合 --card --raw：向前/后各延伸 N 条上下文节点",
    )
    ap.add_argument("--around", action="store_true", help="配合 --card：列前后兄弟卡")
    ap.add_argument(
        "--before", nargs="?", const="all", metavar="N|all",
        help="配合 --card：列此前 N 张兄弟卡（或 all）",
    )
    ap.add_argument(
        "--wander", nargs="?", const=3, type=int, metavar="N",
        help="随手翻 N 张冷卡（默认 3）",
    )
    ap.add_argument("--seed", type=int, default=None, help="配合 --wander 的随机种子")
    ap.add_argument("--expand", type=int, metavar="N", help="展开前 N 条命中卡全文")
    ap.add_argument("--time", nargs="+", metavar="DATE", help="时间范围 START [END]")
    ap.add_argument("--hours", type=float, default=None, help="最近 N 小时")
    ap.add_argument("--since")
    ap.add_argument("--until")
    return ap


def _cmd_cluster(
    conn: sqlite3.Connection,
    view: View,
    args: argparse.Namespace,
    rooms_filter: list[str] | None,
    log_expanded: Callable[[Sequence[CardHit | CardDetail]], None],
) -> None:
    res = cluster_view(
        conn,
        view,
        cluster_id=args.cluster,
        select=args.select,
        rooms=rooms_filter,
        since=args.since,
        until=args.until,
        expand=args.expand if args.expand is not None else 3,
        include_raw=args.raw,
    )
    if res is None:
        print(
            f"not found: {args.cluster}"
            "（聚类 ID 会随每晚重建变动；可先 ./recall --top 查看目录，或改用关键词检索）"
        )
        return
    log_expanded(res.get("expanded_cards", []))
    print(render_cluster(res, show_raw=args.raw))


def _cmd_card(
    conn: sqlite3.Connection,
    view: View,
    args: argparse.Namespace,
    before_limit: int | None,
    log_expanded: Callable[[Sequence[CardHit | CardDetail]], None],
) -> None:
    blocks: list[str] = []
    for cid in args.card:
        d = card(
            conn,
            view,
            cid,
            include_raw=args.raw,
            raw_context_turns=args.raw_context,
        )
        if d is None:
            blocks.append(f"not found: {cid}")
            continue
        log_expanded([d])
        siblings_to_show: list[CardDetail] | None = None
        sibling_header: str | None = None
        selected_cid: str | None = None
        before_expanded: list[CardDetail] = []
        if args.around:
            siblings_to_show = card_siblings(conn, view, cid, direction="around", limit=None) or []
            selected_cid = d.card_id
        elif args.before is not None:
            previous = (
                card_siblings(conn, view, cid, direction="before", limit=before_limit)
                or []
            )
            scope = "全部" if before_limit is None else f"最近 {before_limit} 张"
            siblings_to_show = previous
            sibling_header = f"此前卡片（{scope}，找到 {len(previous)} 张；远→近）"
            expand_count = args.expand or 0
            if expand_count and previous:
                need_ids = [s.card_id for s in previous[-expand_count:]]
                if args.raw:
                    fetched = _load_card_details(conn, view, need_ids, include_raw=True)
                    before_expanded = [fetched[need_id] for need_id in need_ids if need_id in fetched]
                else:
                    before_expanded = previous[-expand_count:]
        main_block, _ = format_card_detail(
            d,
            show_raw=args.raw,
            meta=card_metadata(conn, view, cid),
            siblings=siblings_to_show,
            selected_card_id=selected_cid,
            sibling_header=sibling_header,
        )
        if before_expanded:
            log_expanded(before_expanded)
            expanded_lines = _format_expanded_cards(before_expanded, show_raw=args.raw)
            blocks.append("\n".join([main_block, *expanded_lines]))
        else:
            blocks.append(main_block)
    print("\n\n".join(blocks))


def _cmd_wander(
    conn: sqlite3.Connection,
    view: View,
    args: argparse.Namespace,
    rooms_filter: list[str] | None,
    log_expanded: Callable[[Sequence[CardHit | CardDetail]], None],
) -> None:
    since = args.since or (args.time[0] if args.time else None)
    until = args.until or (args.time[1] if args.time and len(args.time) > 1 else None)
    res = recall_platter(
        conn,
        view,
        tag=args.tag,
        since=since,
        until=until,
        hours=args.hours,
        cluster_id=args.cluster,
        rooms=rooms_filter,
        select="sample",
        max_lines=args.wander,
        expand=args.expand or 0,
        seed=args.seed,
        include_raw=args.raw,
    )
    log_expanded(res.get("expanded_cards", []))
    print(render_recall(res, show_raw=args.raw))


def _cmd_tag(
    conn: sqlite3.Connection,
    view: View,
    args: argparse.Namespace,
    rooms_filter: list[str] | None,
    log_expanded: Callable[[Sequence[CardHit | CardDetail]], None],
) -> None:
    since = args.since or (args.time[0] if args.time else None)
    until = args.until or (args.time[1] if args.time and len(args.time) > 1 else None)
    res = recall_platter(
        conn,
        view,
        tag=args.tag,
        since=since,
        until=until,
        hours=args.hours,
        cluster_id=args.cluster,
        rooms=rooms_filter,
        select=args.select,
        expand=args.expand if args.expand is not None else 3,
        include_raw=args.raw,
    )
    log_expanded(res.get("expanded_cards", []))
    print(render_recall(res, show_raw=args.raw))


def _cmd_time(
    conn: sqlite3.Connection,
    view: View,
    args: argparse.Namespace,
    rooms_filter: list[str] | None,
    log_expanded: Callable[[Sequence[CardHit | CardDetail]], None],
) -> None:
    since = args.since or (args.time[0] if args.time else None)
    until = args.until or (args.time[1] if args.time and len(args.time) > 1 else None)
    res = recall_platter(
        conn,
        view,
        since=since,
        until=until,
        hours=args.hours,
        rooms=rooms_filter,
        select=args.select,
        expand=args.expand or 0,
        include_raw=args.raw,
    )
    log_expanded(res.get("expanded_cards", []))
    print(render_recall(res, show_raw=args.raw))


def _cmd_query(
    conn: sqlite3.Connection,
    view: View,
    args: argparse.Namespace,
    rooms_filter: list[str] | None,
    log_expanded: Callable[[Sequence[CardHit | CardDetail]], None],
) -> None:
    since = args.since or (args.time[0] if args.time else None)
    until = args.until or (args.time[1] if args.time and len(args.time) > 1 else None)
    res = recall_platter(
        conn,
        view,
        query=args.query,
        tag=args.tag,
        since=since,
        until=until,
        hours=args.hours,
        cluster_id=args.cluster,
        rooms=rooms_filter,
        mode=args.mode,
        select=args.select,
        expand=args.expand if args.expand is not None else 3,
        include_raw=args.raw,
    )
    log_expanded(res.get("expanded_cards", []))
    print(render_recall(res, show_raw=args.raw))


def _main(argv: list[str] | None = None) -> None:
    ap = _build_arg_parser()
    args = ap.parse_args(argv)
    args.query = " ".join(args.query).strip() or None

    viewer_raw = (
        str(args.viewer).strip()
        if args.viewer and str(args.viewer).strip()
        else _infer_viewer_from_cwd()
    )
    if not viewer_raw:
        view = View.SHARE_ONLY
        print(
            "（当前不在已注册房间目录，仅看各房 share；完整视角请传 --viewer <room|*>）",
            file=sys.stderr,
        )
    else:
        try:
            view = parse_view(viewer_raw)
        except ValueError as exc:
            ap.error(str(exc))

    rooms_filter = _parse_rooms_arg(args.rooms)

    before_limit = None
    if args.before is not None and args.before != "all":
        try:
            before_limit = int(args.before)
        except ValueError:
            ap.error("--before 需要正整数或 all")
        if before_limit < 1:
            ap.error("--before 需要正整数或 all")
    if args.before is not None and not args.card:
        ap.error("--before 需要配合 --card ID")

    conn = _open_cli_db(args.db, readonly=args.readonly)
    db_path_for_log = _db_path_from_conn(conn) if not args.readonly else None
    fallback_log_conn = conn if not args.readonly else None

    def _log_expanded(items: Sequence[CardHit | CardDetail]) -> None:
        if args.readonly or not items:
            return
        record_card_access(
            db_path_for_log,
            [item.card_id for item in items],
            view.label(),
            fallback_conn=fallback_log_conn,
        )

    try:
        if args.top:
            res = cluster_view(conn, view)
            if res is not None:
                print(render_cluster(res))
        elif args.cluster and args.wander is None and not args.query and not args.tag:
            _cmd_cluster(conn, view, args, rooms_filter, _log_expanded)
        elif args.card:
            _cmd_card(conn, view, args, before_limit, _log_expanded)
        elif args.wander is not None:
            _cmd_wander(conn, view, args, rooms_filter, _log_expanded)
        elif args.query:
            _cmd_query(conn, view, args, rooms_filter, _log_expanded)
        elif args.tag:
            _cmd_tag(conn, view, args, rooms_filter, _log_expanded)
        elif args.time or args.hours is not None:
            _cmd_time(conn, view, args, rooms_filter, _log_expanded)
        else:
            ap.print_help()
    finally:
        conn.close()
