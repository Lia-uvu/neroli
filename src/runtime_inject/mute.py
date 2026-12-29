"""Muted-card persistence and cluster-member lookup for runtime_inject."""
from __future__ import annotations

from collections.abc import Collection
import json
import os
from pathlib import Path
import sqlite3
import tempfile

import config

from .core import RuntimeConfig, filter_muted_candidates

__all__ = [
    "default_muted_cards_path",
    "fetch_cluster_member_ids",
    "filter_muted_candidates",
    "load_muted_card_ids",
    "save_muted_card_ids",
]


def default_muted_cards_path(rt_cfg: RuntimeConfig) -> Path:
    if rt_cfg.muted_cards_file:
        return Path(rt_cfg.muted_cards_file).expanduser()
    return config.MEMORY / "data" / "runtime_muted_cards.json"


def load_muted_card_ids(path: Path | None) -> set[str]:
    """Fail-open loader for card-level mute list JSON."""
    if path is None or not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if isinstance(data, dict):
        raw = data.get("muted_card_ids")
    elif isinstance(data, list):
        raw = data
    else:
        return set()
    if not isinstance(raw, list):
        return set()
    return {item.strip() for item in raw if isinstance(item, str) and item.strip()}


def save_muted_card_ids(path: Path, card_ids: Collection[str]) -> None:
    """Atomically write sorted unique card IDs to the mute list JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned = sorted({cid.strip() for cid in card_ids if isinstance(cid, str) and cid.strip()})
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"muted_card_ids": cleaned}, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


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


