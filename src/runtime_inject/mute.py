"""Muted-card persistence, cluster-member lookup, and hysteresis auto-mute propagation."""
from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
import json
import os
from pathlib import Path
import sqlite3
import tempfile

import config

from .core import RuntimeConfig, filter_muted_candidates

__all__ = [
    "default_muted_cards_path",
    "fetch_all_cluster_members",
    "fetch_cluster_member_ids",
    "filter_muted_candidates",
    "load_mute_state",
    "load_muted_card_ids",
    "propagate_hysteresis_mutes",
    "save_mute_state",
    "save_muted_card_ids",
    "sync_hysteresis_mutes",
]


def _clean_id_set(raw: object) -> set[str]:
    if not isinstance(raw, list):
        return set()
    return {item.strip() for item in raw if isinstance(item, str) and item.strip()}


def default_muted_cards_path(rt_cfg: RuntimeConfig) -> Path:
    if rt_cfg.muted_cards_file:
        return Path(rt_cfg.muted_cards_file).expanduser()
    return config.MEMORY / "data" / "runtime_muted_cards.json"


def load_mute_state(path: Path | None) -> tuple[set[str], set[str]]:
    """Load ``(seed_card_ids, auto_muted_card_ids)`` with legacy JSON compatibility."""
    if path is None or not path.is_file():
        return set(), set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set(), set()
    if isinstance(data, list):
        return _clean_id_set(data), set()
    if not isinstance(data, dict):
        return set(), set()
    has_split = "seed_card_ids" in data or "auto_muted_card_ids" in data
    if has_split:
        seeds = _clean_id_set(data.get("seed_card_ids"))
        autos = _clean_id_set(data.get("auto_muted_card_ids")) - seeds
        return seeds, autos
    return _clean_id_set(data.get("muted_card_ids")), set()


def load_muted_card_ids(path: Path | None) -> set[str]:
    """Fail-open loader returning effective muted card IDs (seeds union auto)."""
    seeds, autos = load_mute_state(path)
    return seeds | autos


def save_mute_state(
    path: Path,
    seed_ids: Collection[str],
    auto_ids: Collection[str],
) -> None:
    """Atomically write ``seed_card_ids``, ``auto_muted_card_ids``, and their union."""
    path.parent.mkdir(parents=True, exist_ok=True)
    seed_clean = sorted({cid.strip() for cid in seed_ids if isinstance(cid, str) and cid.strip()})
    seed_set = set(seed_clean)
    auto_clean = sorted(
        {cid.strip() for cid in auto_ids if isinstance(cid, str) and cid.strip()} - seed_set
    )
    union_clean = sorted(seed_set | set(auto_clean))
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "muted_card_ids": union_clean,
                    "seed_card_ids": seed_clean,
                    "auto_muted_card_ids": auto_clean,
                },
                fh,
                ensure_ascii=False,
                indent=2,
            )
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_muted_card_ids(path: Path, card_ids: Collection[str]) -> None:
    """Backward-compatible writer storing all IDs as manual seeds."""
    save_mute_state(path, card_ids, ())


def propagate_hysteresis_mutes(
    seed_ids: Collection[str],
    auto_ids: Collection[str],
    cluster_members: Mapping[str, Collection[str]],
    *,
    infect_ratio: float = 0.7,
    clear_ratio: float = 0.3,
) -> tuple[set[str], dict[str, int]]:
    """Propagate auto-mutes with dual-threshold hysteresis and seed-anchor requirement.

    - Clusters with ``has_seed`` and ``muted_ratio >= infect_ratio`` infect non-seed members.
    - Clusters without any seed anchor OR with ``muted_ratio < clear_ratio`` clear auto members.
    - Clusters in ``[clear_ratio, infect_ratio)`` with a seed anchor keep existing auto members.
    - Manual ``seed_ids`` are never cleared. Orphan ``auto_ids`` are cleared.
    """
    seeds = {cid.strip() for cid in seed_ids if isinstance(cid, str) and cid.strip()}
    autos = {cid.strip() for cid in auto_ids if isinstance(cid, str) and cid.strip()} - seeds
    effective = seeds | autos
    next_auto = set(autos)
    seeded_members: set[str] = set()
    infected_clusters = 0
    cleared_clusters = 0

    for _, raw_members in sorted(cluster_members.items()):
        member_set = {m for m in raw_members if m}
        if not member_set:
            continue
        has_seed = any(m in seeds for m in member_set)
        muted_cnt = sum(1 for m in member_set if m in effective)
        ratio = muted_cnt / len(member_set)
        if not has_seed or ratio < clear_ratio:
            if member_set & next_auto:
                cleared_clusters += 1
            next_auto -= member_set
        elif ratio >= infect_ratio:
            seeded_members.update(member_set)
            new_members = member_set - seeds
            if new_members - next_auto:
                infected_clusters += 1
            next_auto.update(new_members)
        else:
            seeded_members.update(member_set)

    next_auto &= seeded_members
    stats = {
        "added": len(next_auto - autos),
        "removed": len(autos - next_auto),
        "infected_clusters": infected_clusters,
        "cleared_clusters": cleared_clusters,
    }
    return next_auto, stats


def fetch_all_cluster_members(
    conn: sqlite3.Connection,
) -> dict[str, list[str]]:
    """Return primary member card_ids for every leaf cluster."""
    out: dict[str, list[str]] = {}
    try:
        rows = conn.execute(
            """
            SELECT cluster_id, card_id
            FROM cluster_members
            WHERE role = 'primary'
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    for r in rows:
        out.setdefault(str(r["cluster_id"]), []).append(str(r["card_id"]))
    return out


def fetch_cluster_member_ids(
    conn: sqlite3.Connection,
    cluster_ids: Collection[str],
) -> dict[str, list[str]]:
    """Return primary member card_ids for each requested leaf cluster."""
    ids = sorted({cid for cid in cluster_ids if cid})
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    out: dict[str, list[str]] = {}
    try:
        rows = conn.execute(
            f"""
            SELECT cluster_id, card_id
            FROM cluster_members
            WHERE role = 'primary' AND cluster_id IN ({placeholders})
            """,
            ids,
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    for r in rows:
        out.setdefault(str(r["cluster_id"]), []).append(str(r["card_id"]))
    return out


def sync_hysteresis_mutes(
    db_path: Path,
    muted_path: Path,
    *,
    opener: Callable[[Path], sqlite3.Connection],
    infect_ratio: float = 0.7,
    clear_ratio: float = 0.3,
) -> dict[str, int]:
    """Run one hysteresis propagation pass against read-only DB and persist if changed."""
    seeds, autos = load_mute_state(muted_path)
    conn = opener(db_path)
    try:
        cluster_members = fetch_all_cluster_members(conn)
    finally:
        conn.close()
    next_auto, stats = propagate_hysteresis_mutes(
        seeds,
        autos,
        cluster_members,
        infect_ratio=infect_ratio,
        clear_ratio=clear_ratio,
    )
    if next_auto != autos:
        save_mute_state(muted_path, seeds, next_auto)
    stats["seeds"] = len(seeds)
    stats["auto"] = len(next_auto)
    return stats


