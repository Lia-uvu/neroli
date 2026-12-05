"""事件卡管线：从 turns 生成事件卡。"""
from __future__ import annotations

import datetime as dt
import sqlite3
from collections.abc import Callable

import config
import tree_cards
from config import Config, load_settings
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
    *,
    cfg: Config | None = None,
) -> bool:
    existing = get_session_cards(conn, session_id)
    if existing:
        return False
    active_cfg = cfg or config.load()
    inferred = room_for_session(conn, session_id, cfg=active_cfg)
    if inferred and room and inferred != room:
        raise ValueError(
            f"session {session_id!r} belongs to room {inferred!r}; cannot override with {room!r}"
        )
    resolved = inferred or room
    if not resolved:
        raise ValueError(
            f"cannot resolve room for session {session_id!r}; refusing default-room fallback"
        )
    process_session_cards(conn, run_id, session_id, model, room=resolved, cfg=active_cfg)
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
    try:
        import embedding
        vec_stats = embedding.pack_vector_index(conn)
    except Exception as e:  # noqa: BLE001 -- packed cache failure must not fail rebuild
        vec_stats = {"status": "pack_failed", "error": str(e)[:200]}
    return {"status": "rebuilt", "resolve": resolve_stats, "vector_index": vec_stats, **stats}


class AutoCardsPartialError(RuntimeError):
    """Raised when auto-cards completes some updates but hits session or index errors."""

    def __init__(
        self,
        message: str,
        *,
        updated_count: int = 0,
        updated_rooms: tuple[str, ...] = (),
        failed_sessions: tuple[tuple[str, str, str], ...] = (),
        total_targets: int = 0,
    ) -> None:
        super().__init__(message)
        self.updated_count = updated_count
        self.updated_rooms = updated_rooms
        self.failed_sessions = failed_sessions
        self.total_targets = total_targets


def finalize_card_updates(
    conn: sqlite3.Connection,
    viewer: str | None = None,
    *,
    cfg: Config | None = None,
) -> dict:
    """Refresh context first (unconditionally) and derived index after cards change."""
    rebuild_context(conn, viewer=viewer, cfg=cfg)
    active_settings = cfg.settings if (cfg is not None and cfg.settings) else load_settings()
    index_stats = {"status": "skipped", "reason": "settings.index.rebuild_after_cards=false"}
    if active_settings.get("index", {}).get("rebuild_after_cards", True):
        index_stats = rebuild_index(conn)
    return index_stats


def reroom_cards(conn: sqlite3.Connection, *, cfg: Config | None = None) -> dict:
    """把每张卡的 room 校正为其 session 来源派生出的房间。

    以 conversation_card_branches.room 或 source_file 所在配置源路径为权威；
    无法派生的卡保持不动。返回改动统计。
    """
    active_cfg = cfg or config.load()
    session_ids = [r["session_id"] for r in conn.execute(
        "SELECT DISTINCT session_id FROM cards"
    ).fetchall()]
    changed = 0
    moves: dict[str, int] = {}
    for session_id in session_ids:
        derived = room_for_session(conn, session_id, cfg=active_cfg)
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


def _card_gen_settings(cfg: Config | None = None) -> dict:
    # Only honor cfg.settings when caller explicitly passed a Config; otherwise allow
    # tests to patch pipeline.load_settings without config.load() overriding it.
    settings = cfg.settings if cfg is not None and cfg.settings else load_settings()
    return settings.get("card_gen", {})


def _card_policy(source: str, cfg: Config | None = None) -> dict:
    """Merge global Card Gen defaults with one source's local policy."""
    base = dict(_card_gen_settings(cfg))
    policies = base.pop("source_policies", {})
    override = policies.get(source, {}) if isinstance(policies, dict) else {}
    if isinstance(override, dict):
        base.update(override)
    return base


def _effective_min_first_session_turns(
    source: str,
    room: str | None,
    *,
    policy: dict,
    default_min: int,
    cfg: Config,
) -> int:
    """Resolve first-card minimum turns: source registration overrides settings policy."""
    if room:
        src_cfg = cfg.source_for(source, room)
        if src_cfg is not None and src_cfg.min_first_session_turns is not None:
            return src_cfg.min_first_session_turns
    return policy.get("min_first_session_turns", default_min)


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
    conn: sqlite3.Connection,
    source: str | None = None,
    *,
    cfg: Config | None = None,
) -> tuple[bool, str]:
    """Check new-round and cooldown gates globally or for one adapter source."""
    active_cfg = cfg or config.load()
    s = _card_policy(source, cfg) if source else _card_gen_settings(cfg)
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
    new_rounds: set[tuple[str, int]] = set()
    eligible_pairs = tree_cards.eligible_source_rooms(conn, cfg=active_cfg)
    for branch in tree_cards.decompose_forest(conn, source_rooms=eligible_pairs).values():
        if source and branch.source != source:
            continue
        policy = _card_policy(branch.source, cfg)
        if not policy.get("enabled", True):
            continue
        for rnd in branch.rounds:
            if rnd.is_owned and (last_success is None or rnd.created_at > last_success):
                new_rounds.add((branch.session_id, rnd.round_no))

    legacy_rows = conn.execute(
        """
        SELECT DISTINCT t.session_id, t.round
        FROM turns t
        WHERE t.is_context = 0
          AND NOT EXISTS (
            SELECT 1 FROM conversation_card_branches b WHERE b.session_id = t.session_id
          )
          AND (? IS NULL OR t.created_at > ?)
        """,
        (last_success, last_success),
    ).fetchall()
    for row in legacy_rows:
        if source and source_for_session(conn, row["session_id"], cfg=active_cfg) != source:
            continue
        new_rounds.add((row["session_id"], row["round"]))
    new_since_success = len(new_rounds)

    details = _sessions_needing_update_details(conn, cfg=cfg)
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


def _tree_sessions_needing_update_details(
    conn: sqlite3.Connection, *, cfg: Config | None = None
) -> list[dict]:
    """Find native ``conversation_nodes`` branches with uncovered owned rounds."""
    active_cfg = cfg or config.load()
    s = _card_gen_settings(cfg)
    min_first_session_turns = s.get("min_first_session_turns", 3)
    raw_exempt_sources = s.get("min_first_session_turns_exempt_sources", [])
    if isinstance(raw_exempt_sources, str):
        raw_exempt_sources = [raw_exempt_sources]
    exempt_sources = {
        source for source in raw_exempt_sources
        if isinstance(source, str) and source
    } if isinstance(raw_exempt_sources, list) else set()

    results: list[dict] = []
    eligible_pairs = tree_cards.eligible_source_rooms(conn, cfg=active_cfg)
    for branch in tree_cards.decompose_forest(conn, source_rooms=eligible_pairs).values():
        policy = _card_policy(branch.source, cfg)
        if not policy.get("enabled", True):
            continue
        owned_rounds = [rnd for rnd in branch.rounds if rnd.is_owned]
        if not owned_rounds:
            continue
        uncov = tree_cards.branch_uncovered_rounds(conn, branch)
        if not uncov:
            continue
        card_count = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE session_id = ?",
            (branch.session_id,),
        ).fetchone()[0]
        effective_min = _effective_min_first_session_turns(
            branch.source,
            branch.room,
            policy=policy,
            default_min=min_first_session_turns,
            cfg=active_cfg,
        )
        if not (
            card_count > 0
            or len(owned_rounds) >= effective_min
            or branch.source in exempt_sources
        ):
            continue
        results.append({
            "session_id": branch.session_id,
            "room": branch.room,
            "source": branch.source,
            "last_activity": max(rnd.created_at for rnd in owned_rounds),
            "last_occurred_at": max((rnd.occurred_at or rnd.created_at) for rnd in owned_rounds),
            "uncovered_rounds": len(uncov),
        })
    results.sort(
        key=lambda item: (item["last_occurred_at"], item["last_activity"], item["session_id"]),
        reverse=True,
    )
    return results


def _legacy_turns_sessions_needing_update_details(
    conn: sqlite3.Connection,
    *,
    cfg: Config | None = None,
    include_tree_branches: bool = False,
) -> list[dict]:
    """Find legacy ``turns``-backed sessions (or compare tree branches via ``turns``)."""
    active_cfg = cfg or config.load()
    s = _card_gen_settings(cfg)
    min_first_session_turns = s.get("min_first_session_turns", 3)
    policies = s.get("source_policies", {})
    policy_minima = [
        policy.get("min_first_session_turns", min_first_session_turns)
        for policy in policies.values()
        if isinstance(policy, dict) and policy.get("enabled", True)
    ] if isinstance(policies, dict) else []
    source_minima = [
        src.min_first_session_turns
        for src in active_cfg.source_configs
        if src.cards and src.min_first_session_turns is not None
    ]
    query_min_first = min([min_first_session_turns, *policy_minima, *source_minima])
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
            SELECT t.session_id,
                   MAX(t.round) as max_round,
                   COUNT(*) as turn_count,
                   COUNT(DISTINCT t.round) as round_count,
                   MAX(t.created_at) as last_activity,
                   MAX(COALESCE(NULLIF(m.timestamp, ''), t.created_at)) as last_occurred_at
            FROM turns t
            JOIN messages m ON m.source_uuid = t.source_uuid
            GROUP BY t.session_id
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
               t.last_occurred_at,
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
        source = source_for_session(conn, r["session_id"], cfg=active_cfg)
        policy = _card_policy(source, cfg)
        if not policy.get("enabled", True):
            continue
        room = room_for_session(conn, r["session_id"], cfg=active_cfg) or (
            r["card_room"] if r["card_room"] and active_cfg.room(r["card_room"]) is not None else None
        )
        src_cfg = active_cfg.source_for(source, room) if room else None
        if src_cfg is not None and not src_cfg.cards:
            continue
        effective_min = _effective_min_first_session_turns(
            source,
            room,
            policy=policy,
            default_min=min_first_session_turns,
            cfg=active_cfg,
        )
        if (r["card_count"] == 0
                and r["effective_round_count"] < effective_min
                and not any(conn.execute(
                    "SELECT 1 FROM turns WHERE session_id=? AND source_file GLOB ? LIMIT 1",
                    (r["session_id"], pattern),
                ).fetchone() for pattern in exempt_globs)):
            continue
        if not room:
            raise ValueError(
                f"cannot resolve room for session {r['session_id']!r}; refusing default-room fallback"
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
            "last_occurred_at": r["last_occurred_at"] or "",
            "uncovered_rounds": int(uncovered_rounds or 0),
        })

    if include_tree_branches:
        tree_rows = conn.execute(
            """
            SELECT branch.session_id, branch.room, branch.source,
                   COUNT(DISTINCT CASE WHEN t.is_context = 0 THEN t.round END) AS owned_rounds,
                   (
                     SELECT COUNT(*) FROM cards own_card
                     WHERE own_card.session_id = branch.session_id
                   ) AS card_count,
                   MAX(t.created_at) AS last_activity,
                   MAX(COALESCE(NULLIF(m.timestamp, ''), t.created_at)) AS last_occurred_at,
                   SUM(CASE WHEN t.is_context = 0
                     AND t.round >= COALESCE((
                       SELECT MAX(COALESCE(c.turn_end, c.turn_start, 0))
                       FROM cards c
                       WHERE c.session_id = branch.session_id
                     ), 0)
                     AND NOT EXISTS (
                     SELECT 1
                     FROM card_nodes covered
                     JOIN cards covering_card ON covering_card.card_id = covered.card_id
                     WHERE covered.node_id = t.source_uuid
                       AND covering_card.session_id = branch.session_id
                   ) THEN 1 ELSE 0 END)
                     AS uncovered_nodes,
                   COUNT(DISTINCT CASE WHEN t.is_context = 0
                     AND t.round >= COALESCE((
                       SELECT MAX(COALESCE(c.turn_end, c.turn_start, 0))
                       FROM cards c
                       WHERE c.session_id = branch.session_id
                     ), 0)
                     AND NOT EXISTS (
                     SELECT 1
                     FROM card_nodes covered
                     JOIN cards covering_card ON covering_card.card_id = covered.card_id
                     WHERE covered.node_id = t.source_uuid
                       AND covering_card.session_id = branch.session_id
                   ) THEN t.round END)
                     AS uncovered_rounds
            FROM conversation_card_branches branch
            JOIN turns t ON t.session_id = branch.session_id
            JOIN messages m ON m.source_uuid = t.source_uuid
            GROUP BY branch.session_id, branch.room, branch.source
            HAVING uncovered_nodes > 0
            """
        ).fetchall()
        for row in tree_rows:
            policy = _card_policy(row["source"], cfg)
            if not policy.get("enabled", True):
                continue
            src_cfg = active_cfg.source_for(row["source"], row["room"])
            if src_cfg is not None and not src_cfg.cards:
                continue
            effective_min = _effective_min_first_session_turns(
                row["source"],
                row["room"],
                policy=policy,
                default_min=min_first_session_turns,
                cfg=active_cfg,
            )
            if (
                row["card_count"] > 0
                or row["owned_rounds"] >= effective_min
                or row["source"] in exempt_sources
            ):
                ranked_results.append({
                    "session_id": row["session_id"],
                    "room": row["room"],
                    "source": row["source"],
                    "last_activity": row["last_activity"] or "",
                    "last_occurred_at": row["last_occurred_at"] or "",
                    "uncovered_rounds": int(row["uncovered_rounds"] or 0),
                })

    ranked_results.sort(
        key=lambda item: (item["last_occurred_at"], item["last_activity"], item["session_id"]),
        reverse=True,
    )
    return ranked_results


def _sessions_needing_update_details(
    conn: sqlite3.Connection, *, cfg: Config | None = None
) -> list[dict]:
    """Find candidate sessions/branches with uncovered rounds, native tree first."""
    tree_items = _tree_sessions_needing_update_details(conn, cfg=cfg)
    by_session = {item["session_id"]: item for item in tree_items}
    for item in _legacy_turns_sessions_needing_update_details(
        conn, cfg=cfg, include_tree_branches=False
    ):
        by_session.setdefault(item["session_id"], item)
    merged = list(by_session.values())
    merged.sort(
        key=lambda item: (item["last_occurred_at"], item["last_activity"], item["session_id"]),
        reverse=True,
    )
    return merged


def _compare_tree_and_legacy_pending(
    conn: sqlite3.Connection, *, cfg: Config | None = None
) -> dict[str, object]:
    """Compare native ``conversation_nodes`` pending branches with legacy ``turns``."""
    native = _sessions_needing_update_details(conn, cfg=cfg)
    legacy = _legacy_turns_sessions_needing_update_details(
        conn, cfg=cfg, include_tree_branches=True
    )
    native_keys = [
        (d["session_id"], d["room"], d["source"], d["uncovered_rounds"])
        for d in native
    ]
    legacy_keys = [
        (d["session_id"], d["room"], d["source"], d["uncovered_rounds"])
        for d in legacy
    ]
    return {
        "native": native,
        "legacy": legacy,
        "only_native": sorted(set(native_keys) - set(legacy_keys)),
        "only_legacy": sorted(set(legacy_keys) - set(native_keys)),
        "parity": set(native_keys) == set(legacy_keys),
    }


def sessions_needing_update(
    conn: sqlite3.Connection, *, cfg: Config | None = None
) -> list[tuple[str, str]]:
    """找出有新 turns 超过最后一张卡的 session。按最近活跃排序，返回 [(session_id, room), ...]"""
    return [
        (item["session_id"], item["room"])
        for item in _sessions_needing_update_details(conn, cfg=cfg)
    ]


def auto_generate_cards(
    conn: sqlite3.Connection,
    run_id: str,
    model: ModelRunner | Callable[[str | None, str], ModelRunner],
    *,
    cfg: Config | None = None,
    targets: list[dict] | None = None,
) -> int:
    """双阈值触发：检查条件 → 找需要更新的 session → 增量出卡 → 刷 last-24。返回处理的 session 数。"""
    active_cfg = cfg or config.load()
    s = _card_gen_settings(cfg)
    max_per_trigger = s.get("max_sessions_per_trigger", 3)

    if targets is None:
        targets = _sessions_needing_update_details(conn, cfg=active_cfg)
        if not targets:
            return 0

        ok, _reason = check_card_gen_threshold(conn, cfg=active_cfg)
        if not ok:
            return 0

        targets = targets[:max_per_trigger]
    elif not targets:
        return 0

    count = 0
    updated_rooms: list[str] = []
    failures: list[tuple[str, str, Exception]] = []
    for item in targets:
        session_id = item["session_id"]
        room = item["room"]
        source = item.get("source")
        try:
            runner = model(source, room) if callable(model) else model
            update_session_cards(conn, run_id, session_id, runner, room=room, cfg=active_cfg)
            count += 1
            updated_rooms.append(room)
            rebuild_context(conn, cfg=active_cfg)
        except Exception as exc:
            conn.rollback()
            failures.append((session_id, room, exc))
            print(f"  auto-cards FAILED {session_id}: {exc}")

    index_error: Exception | None = None
    if count:
        try:
            index_stats = finalize_card_updates(conn, cfg=active_cfg)
            if isinstance(index_stats, dict):
                resolve_status = (index_stats.get("resolve") or {}).get("status")
                pack_status = (index_stats.get("vector_index") or {}).get("status")
                if resolve_status == "resolve_failed" or pack_status == "pack_failed":
                    print(f"  rebuilt index: {index_stats}")
        except Exception as exc:
            index_error = exc
            print(f"  auto-cards index rebuild FAILED: {exc}")

    if failures or index_error is not None:
        if failures:
            msg = (
                f"auto-cards failed for {len(failures)}/{len(targets)} sessions; "
                "see preceding FAILED lines"
            )
            if index_error is not None:
                msg += f" (and index rebuild failed: {index_error})"
        else:
            msg = f"auto-cards index rebuild failed after updating {count} sessions: {index_error}"
        raise AutoCardsPartialError(
            msg,
            updated_count=count,
            updated_rooms=tuple(dict.fromkeys(updated_rooms)),
            failed_sessions=tuple((sid, rm, str(exc)) for sid, rm, exc in failures),
            total_targets=len(targets),
        )

    return count
