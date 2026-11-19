"""事件卡管线：从 turns 生成事件卡。"""
from __future__ import annotations

import datetime as dt
import sqlite3

from config import DEFAULT_ROOM, ROOMS, load_settings
from context import rebuild_context
from db import get_session_cards, room_for_session, source_for_session
from gen_cards import process_session_cards, update_session_cards
from model import ModelRunner


def process_session(
    conn: sqlite3.Connection,
    run_id: str,
    session_id: str,
    model: ModelRunner,
    room: str | None = None,
) -> bool:
    existing = get_session_cards(conn, session_id)
    if existing:
        return False
    resolved = room or room_for_session(conn, session_id) or DEFAULT_ROOM
    process_session_cards(conn, run_id, session_id, model, room=resolved)
    return True


def rebuild_index(conn: sqlite3.Connection) -> dict:
    """Rebuild the derived card index according to settings.

    The v2 production path is the Leiden hierarchy:
    build_graph -> build_hierarchy -> store_hierarchy.
    """
    s = load_settings().get("index", {})
    if not s.get("enabled", True):
        return {"status": "skipped", "reason": "settings.index.enabled=false"}

    algorithm = s.get("algorithm", "leiden")
    if algorithm in ("none", "off", "disabled"):
        return {"status": "skipped", "reason": f"settings.index.algorithm={algorithm}"}
    if algorithm != "leiden":
        raise ValueError(f"unknown index algorithm: {algorithm!r}")

    card_count = conn.execute("SELECT COUNT(*) AS n FROM cards").fetchone()["n"]
    if card_count == 0:
        return {"status": "skipped", "reason": "no cards"}

    # Fold new tags into existing entities before building the graph, so new
    # synonyms don't refragment the index. Fail-soft: if the LLM judge is
    # unavailable the unresolved tags just stay out of the entity edges.
    resolve_stats = {"status": "skipped"}
    if s.get("resolve_entities", True):
        try:
            from entity_resolve import resolve_new_tags
            resolve_stats = resolve_new_tags(conn)
        except Exception as e:  # noqa: BLE001 -- index rebuild must not die on judge errors
            resolve_stats = {"status": "resolve_failed", "error": str(e)[:200]}

    from graph import build_graph
    from community import build_hierarchy, store_hierarchy

    ids, edges = build_graph(conn, k=s.get("knn_k", 12))
    forest = build_hierarchy(ids, edges)
    stats = store_hierarchy(conn, ids, forest, edges)
    return {"status": "rebuilt", "resolve": resolve_stats, **stats}


def finalize_card_updates(conn: sqlite3.Connection, viewer: str | None = None) -> dict:
    """Refresh derived index and context after cards change."""
    index_stats = {"status": "skipped", "reason": "settings.index.rebuild_after_cards=false"}
    if load_settings().get("index", {}).get("rebuild_after_cards", True):
        index_stats = rebuild_index(conn)
    rebuild_context(conn, viewer=viewer)
    return index_stats


def reroom_cards(conn: sqlite3.Connection) -> dict:
    """把每张卡的 room 校正为其 session 来源派生出的房间。

    v2 adapter 以 source_sessions.room（本机 policy 结果）为权威；legacy 来源再按
    source_file 所在的房间 project_dir 推断。历史上新 session 首次
    出卡曾一律回退默认房间，导致其他房间内容被误标；这里按 session 重新派生并批量改正。
    来源落在房间外（导出等）无法派生的卡保持不动。返回改动统计。
    """
    session_ids = [r["session_id"] for r in conn.execute(
        "SELECT DISTINCT session_id FROM cards"
    ).fetchall()]
    changed = 0
    moves: dict[str, int] = {}
    for session_id in session_ids:
        derived = room_for_session(conn, session_id)
        if not derived:
            continue
        cur = conn.execute(
            "UPDATE cards SET room = ? WHERE session_id = ? AND room != ?",
            (derived, session_id, derived),
        )
        if cur.rowcount:
            changed += cur.rowcount
            moves[f"->{derived}"] = moves.get(f"->{derived}", 0) + cur.rowcount
    if changed:
        conn.commit()
    return {"cards_rerooted": changed, "by_target": moves}


def _card_policy(source: str) -> dict:
    """Merge global Card Gen defaults with one source's local policy."""
    base = dict(load_settings().get("card_gen", {}))
    policies = base.pop("source_policies", {})
    override = policies.get(source, {}) if isinstance(policies, dict) else {}
    if isinstance(override, dict):
        base.update(override)
    return base


def _minutes_since(ts: str | None) -> float:
    if not ts:
        return float("inf")
    try:
        parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
    except ValueError:
        return float("inf")
    return (dt.datetime.now(dt.UTC) - parsed).total_seconds() / 60


def _last_model_call_time(
    conn: sqlite3.Connection, steps: tuple[str, ...], source: str | None = None
) -> str | None:
    placeholders = ",".join("?" for _ in steps)
    if not source:
        row = conn.execute(
            f"SELECT MAX(created_at) AS ts FROM model_calls WHERE step IN ({placeholders})",
            steps,
        ).fetchone()
        return row["ts"] if row and row["ts"] else None

    rows = conn.execute(
        f"""
        SELECT session_id, MAX(created_at) AS ts
        FROM model_calls
        WHERE step IN ({placeholders}) AND session_id IS NOT NULL
        GROUP BY session_id
        ORDER BY ts DESC
        """,
        steps,
    ).fetchall()
    for row in rows:
        if row["ts"] and source_for_session(conn, row["session_id"]) == source:
            return row["ts"]
    return None


def check_card_gen_threshold(
    conn: sqlite3.Connection, source: str | None = None
) -> tuple[bool, str]:
    """Check new-round and cooldown gates globally or for one adapter source."""
    s = _card_policy(source) if source else load_settings().get("card_gen", {})
    if source and not s.get("enabled", True):
        return False, f"source {source} disabled"
    min_rounds = s.get("min_new_turns", 5)
    min_minutes = s.get("min_interval_minutes", 60)

    last_attempt = _last_model_call_time(
        conn,
        ("gen_cards", "gen_cards_update", "gen_cards_attempt", "gen_cards_attempt_error"),
        source=source,
    )
    elapsed = _minutes_since(last_attempt)
    if elapsed < min_minutes:
        return False, f"too soon ({elapsed:.0f}min < {min_minutes}min)"

    last_success = _last_model_call_time(
        conn,
        ("gen_cards", "gen_cards_update"),
        source=source,
    )
    if not source:
        new_since_success = conn.execute(
            """
            SELECT COUNT(*) AS n FROM (
                SELECT DISTINCT session_id, round
                FROM turns
                WHERE is_context = 0 AND (? IS NULL OR created_at > ?)
            )
            """,
            (last_success, last_success),
        ).fetchone()["n"]
    else:
        turn_rows = conn.execute(
            """
            SELECT DISTINCT session_id, round
            FROM turns WHERE is_context = 0
              AND (? IS NULL OR created_at > ?)
            """,
            (last_success, last_success),
        ).fetchall()
        new_since_success = len({
            (row["session_id"], row["round"])
            for row in turn_rows
            if source_for_session(conn, row["session_id"]) == source
        })

    details = _sessions_needing_update_details(conn)
    if source:
        details = [d for d in details if d["source"] == source]
    uncovered_count = sum(d["uncovered_rounds"] for d in details)
    new_count = max(new_since_success, uncovered_count)

    if new_count >= min_rounds:
        return True, f"{new_count} new rounds, {elapsed:.0f}min elapsed"

    # 若候选 session 已满足首次门槛或已有卡，但末尾剩余轮数不足 min_rounds，
    # 等该批对话静置满一个冷却周期（min_minutes）后自动收尾出卡，避免尾卡永久悬空。
    latest_activity = max(
        (d["last_activity"] for d in details if d["last_activity"]), default=None
    )
    idle_minutes = _minutes_since(latest_activity)
    if uncovered_count > 0 and idle_minutes >= min_minutes:
        return True, f"{uncovered_count} pending rounds flushed after {idle_minutes:.0f}min idle"

    return False, f"only {new_count} new rounds (need {min_rounds})"


def _sessions_needing_update_details(conn: sqlite3.Connection) -> list[dict]:
    """找出有未覆盖新 turns 的候选 session 及其未覆盖轮数与最后活跃时间。"""
    s = load_settings().get("card_gen", {})
    min_first_session_turns = s.get("min_first_session_turns", 3)
    policies = s.get("source_policies", {})
    policy_minima = [
        policy.get("min_first_session_turns", min_first_session_turns)
        for policy in policies.values()
        if isinstance(policy, dict) and policy.get("enabled", True)
    ] if isinstance(policies, dict) else []
    query_min_first = min([min_first_session_turns, *policy_minima])
    raw_exempt_globs = s.get("min_first_session_turns_exempt_source_globs", [])
    if isinstance(raw_exempt_globs, str):
        raw_exempt_globs = [raw_exempt_globs]
    exempt_globs = [
        pattern for pattern in raw_exempt_globs
        if isinstance(pattern, str) and pattern
    ] if isinstance(raw_exempt_globs, list) else []
    raw_exempt_sources = s.get("min_first_session_turns_exempt_sources", [])
    if isinstance(raw_exempt_sources, str):
        raw_exempt_sources = [raw_exempt_sources]
    exempt_sources = {
        source for source in raw_exempt_sources
        if isinstance(source, str) and source
    } if isinstance(raw_exempt_sources, list) else set()
    exempt_clause = ""
    if exempt_globs:
        matches = " OR ".join("et.source_file GLOB ?" for _ in exempt_globs)
        exempt_clause = f"""
            OR EXISTS (
              SELECT 1
              FROM turns et
              WHERE et.session_id = t.session_id
                AND ({matches})
            )
        """

    rows = conn.execute(f"""
        WITH turn_stats AS (
            SELECT session_id,
                   MAX(round) as max_round,
                   COUNT(*) as turn_count,
                   COUNT(DISTINCT round) as round_count,
                   MAX(created_at) as last_activity
            FROM turns
            GROUP BY session_id
        ),
        card_stats AS (
            SELECT session_id,
                   MAX(turn_end) as last_card_end,
                   MAX(room) as card_room,
                   COUNT(*) as card_count
            FROM cards
            GROUP BY session_id
        ),
        fork_delta AS (
            SELECT t.session_id,
                   COUNT(*) as delta_turn_count,
                   COUNT(DISTINCT t.round) as delta_round_count
            FROM turns t
            JOIN session_forks f ON f.child_session_id = t.session_id
            WHERE t.round > f.fork_round
            GROUP BY t.session_id
        )
        SELECT t.session_id, t.max_round, t.turn_count, t.last_activity,
               c.last_card_end,
               COALESCE(c.card_room, pc.card_room) as card_room,
               COALESCE(c.card_count, 0) as card_count,
               f.fork_round,
               CASE
                 WHEN f.child_session_id IS NOT NULL THEN COALESCE(fd.delta_round_count, 0)
                 ELSE t.round_count
               END as effective_round_count
        FROM turn_stats t
        LEFT JOIN card_stats c ON c.session_id = t.session_id
        LEFT JOIN session_forks f ON f.child_session_id = t.session_id
        LEFT JOIN fork_delta fd ON fd.session_id = t.session_id
        LEFT JOIN card_stats pc ON pc.session_id = f.parent_session_id
        WHERE t.max_round > COALESCE(c.last_card_end, f.fork_round, 0)
          AND NOT EXISTS (
            SELECT 1 FROM conversation_card_branches tree_branch
            WHERE tree_branch.session_id = t.session_id
          )
          AND (
            COALESCE(c.card_count, 0) > 0
            OR CASE
                 WHEN f.child_session_id IS NOT NULL THEN COALESCE(fd.delta_round_count, 0)
                 ELSE t.round_count
               END >= ?
            {exempt_clause}
          )
          AND NOT (
            COALESCE(c.card_count, 0) = 0
            AND EXISTS (
              SELECT 1
              FROM session_forks child_fork
              JOIN cards child_card
                ON child_card.session_id = child_fork.child_session_id
              WHERE child_fork.parent_session_id = t.session_id
                AND child_card.turn_start <= child_fork.fork_round
            )
          )
        ORDER BY last_activity DESC
    """, (query_min_first, *exempt_globs)).fetchall()
    ranked_results: list[dict] = []
    for r in rows:
        source = source_for_session(conn, r["session_id"])
        policy = _card_policy(source)
        if not policy.get("enabled", True):
            continue
        if (r["card_count"] == 0
                and r["effective_round_count"] < policy.get(
                    "min_first_session_turns", min_first_session_turns)
                and not any(conn.execute(
                    "SELECT 1 FROM turns WHERE session_id=? AND source_file GLOB ? LIMIT 1",
                    (r["session_id"], pattern),
                ).fetchone() for pattern in exempt_globs)):
            continue
        room = room_for_session(conn, r["session_id"]) or (
            r["card_room"] if r["card_room"] in ROOMS else DEFAULT_ROOM
        )
        baseline_round = r["last_card_end"] or r["fork_round"] or 0
        if baseline_round == 0:
            uncovered_rounds = int(r["effective_round_count"] or 0)
        else:
            uncovered_rounds = conn.execute(
                """
                SELECT COUNT(DISTINCT round) AS n
                FROM turns
                WHERE session_id = ? AND is_context = 0 AND round > ?
                """,
                (r["session_id"], baseline_round),
            ).fetchone()["n"]
        ranked_results.append({
            "session_id": r["session_id"],
            "room": room,
            "source": source,
            "last_activity": r["last_activity"] or "",
            "uncovered_rounds": int(uncovered_rounds or 0),
        })

    tree_rows = conn.execute(
        """
        SELECT branch.session_id, branch.room, branch.source,
               COUNT(DISTINCT CASE WHEN t.is_context = 0 THEN t.round END) AS owned_rounds,
               (
                 SELECT COUNT(*) FROM cards own_card
                 WHERE own_card.session_id = branch.session_id
               ) AS card_count,
               MAX(t.created_at) AS last_activity,
               SUM(CASE WHEN t.is_context = 0 AND NOT EXISTS (
                 SELECT 1
                 FROM card_nodes covered
                 JOIN cards covering_card ON covering_card.card_id = covered.card_id
                 WHERE covered.node_id = t.source_uuid
                   AND covering_card.session_id = branch.session_id
               ) THEN 1 ELSE 0 END)
                 AS uncovered_nodes,
               COUNT(DISTINCT CASE WHEN t.is_context = 0 AND NOT EXISTS (
                 SELECT 1
                 FROM card_nodes covered
                 JOIN cards covering_card ON covering_card.card_id = covered.card_id
                 WHERE covered.node_id = t.source_uuid
                   AND covering_card.session_id = branch.session_id
               ) THEN t.round END)
                 AS uncovered_rounds
        FROM conversation_card_branches branch
        JOIN turns t ON t.session_id = branch.session_id
        GROUP BY branch.session_id, branch.room, branch.source
        HAVING uncovered_nodes > 0
        """
    ).fetchall()
    for row in tree_rows:
        policy = _card_policy(row["source"])
        if not policy.get("enabled", True):
            continue
        if (
            row["card_count"] > 0
            or row["owned_rounds"] >= policy.get(
                "min_first_session_turns", min_first_session_turns)
            or row["source"] in exempt_sources
        ):
            ranked_results.append({
                "session_id": row["session_id"],
                "room": row["room"],
                "source": row["source"],
                "last_activity": row["last_activity"] or "",
                "uncovered_rounds": int(row["uncovered_rounds"] or 0),
            })

    ranked_results.sort(
        key=lambda item: (item["last_activity"], item["session_id"]),
        reverse=True,
    )
    return ranked_results


def sessions_needing_update(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """找出有新 turns 超过最后一张卡的 session。按最近活跃排序，返回 [(session_id, room), ...]"""
    return [
        (item["session_id"], item["room"])
        for item in _sessions_needing_update_details(conn)
    ]


def auto_generate_cards(
    conn: sqlite3.Connection,
    run_id: str,
    model: ModelRunner,
) -> int:
    """双阈值触发：检查条件 → 找需要更新的 session → 增量出卡 → 刷 last-24。返回处理的 session 数。"""
    s = load_settings().get("card_gen", {})
    max_per_trigger = s.get("max_sessions_per_trigger", 3)

    targets = sessions_needing_update(conn)
    if not targets:
        return 0

    ok, _reason = check_card_gen_threshold(conn)
    if not ok:
        return 0

    targets = targets[:max_per_trigger]

    count = 0
    failures: list[tuple[str, Exception]] = []
    for session_id, room in targets:
        try:
            update_session_cards(conn, run_id, session_id, model, room=room)
            count += 1
        except Exception as exc:
            conn.rollback()
            failures.append((session_id, exc))
            print(f"  auto-cards FAILED {session_id}: {exc}")

    if count:
        finalize_card_updates(conn)

    if failures:
        raise RuntimeError(
            f"auto-cards failed for {len(failures)}/{len(targets)} sessions; "
            "see preceding FAILED lines"
        )

    return count
