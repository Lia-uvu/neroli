"""Tests for ``source_cursors`` incremental file tracking (v18)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db  # noqa: E402


class SourceCursorsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.conn = db.connect(self.root / "cursors.db")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_detects_new_mtime_size_change_and_prunes_deleted(self) -> None:
        a = self.root / "a.jsonl"
        b = self.root / "b.jsonl"
        a.write_text('{"id":1}\n', encoding="utf-8")
        b.write_text('{"id":2}\n', encoding="utf-8")

        changed, snap = db.select_changed_files_by_cursor(
            self.conn, "claude-code", "den", [a, b]
        )
        self.assertEqual(set(changed), {a, b})
        db.save_source_cursors(self.conn, "claude-code", "den", snap, prune_missing=True)

        # Unchanged files are skipped.
        changed2, snap2 = db.select_changed_files_by_cursor(
            self.conn, "claude-code", "den", [a, b]
        )
        self.assertEqual(changed2, [])
        self.assertEqual(snap2, snap)

        # Appending changes size (and mtime), triggering re-read of a only.
        a.write_text('{"id":1}\n{"id":3}\n', encoding="utf-8")
        os.utime(a, (snap[str(a)][0] + 5, snap[str(a)][0] + 5))
        changed3, snap3 = db.select_changed_files_by_cursor(
            self.conn, "claude-code", "den", [a, b]
        )
        self.assertEqual(changed3, [a])
        db.save_source_cursors(self.conn, "claude-code", "den", snap3, prune_missing=True)

        # Deleting b and saving with prune_missing=True drops b's cursor row.
        b.unlink()
        changed4, snap4 = db.select_changed_files_by_cursor(
            self.conn, "claude-code", "den", [a]
        )
        self.assertEqual(changed4, [])
        db.save_source_cursors(self.conn, "claude-code", "den", snap4, prune_missing=True)
        stored = db.load_source_cursors(self.conn, "claude-code", "den")
        self.assertEqual(set(stored), {str(a)})


if __name__ == "__main__":
    unittest.main()
