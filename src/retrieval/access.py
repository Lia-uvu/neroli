"""Boundary helpers for retrieval: view validation and card_access logging."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from policy import View


def _require_view(view: Any) -> View:
    if not isinstance(view, View):
        raise TypeError(f"view must be policy.View, got {type(view).__name__}")
    return view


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
