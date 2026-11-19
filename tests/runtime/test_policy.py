"""Matrix, Python/SQL equivalence, and visibility-SQL lint tests for policy.py."""
from __future__ import annotations

import re
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import config  # noqa: E402
import policy  # noqa: E402
from policy import Field, Level, View, parse_view  # noqa: E402


class PolicyMatrixAndEquivalenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE items (
                id TEXT PRIMARY KEY,
                room TEXT NOT NULL,
                share TEXT NOT NULL DEFAULT '',
                private TEXT NOT NULL DEFAULT '',
                shared INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self.rows = [
            {"id": "den_priv", "room": "den", "share": "", "private": "p_den", "shared": 0},
            {"id": "den_share", "room": "den", "share": "s_den", "private": "p_den2", "shared": 0},
            {"id": "loft_priv", "room": "loft", "share": "", "private": "p_loft", "shared": 0},
            {"id": "loft_share", "room": "loft", "share": "   s_loft ", "private": "p_loft2", "shared": 0},
            {"id": "loft_blank_share", "room": "loft", "share": "   ", "private": "p_loft3", "shared": 0},
            {"id": "den_const_priv", "room": "den", "share": "", "private": "", "shared": 0},
            {"id": "loft_const_shared", "room": "loft", "share": "", "private": "", "shared": 1},
        ]
        for row in self.rows:
            self.conn.execute(
                "INSERT INTO items (id, room, share, private, shared) VALUES (?, ?, ?, ?, ?)",
                (row["id"], row["room"], row["share"], row["private"], row["shared"]),
            )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()

    def test_parse_view_variants_and_rejections(self) -> None:
        self.assertEqual(parse_view("*"), View.ALL)
        self.assertEqual(parse_view("den"), View(rooms=frozenset({"den"})))
        self.assertEqual(parse_view(["den", "loft"]), View(rooms=frozenset({"den", "loft"})))
        self.assertEqual(parse_view("den, loft"), View(rooms=frozenset({"den", "loft"})))
        self.assertEqual(parse_view({"rooms": ["loft"]}), View(rooms=frozenset({"loft"})))
        self.assertEqual(parse_view({"all_rooms": True}), View.ALL)
        for bad in (None, "", "   ", [], [" "], ","):
            with self.assertRaises(ValueError):
                parse_view(bad)

        cfg = config.from_dicts({"rooms": [{"name": "den"}, {"name": "loft"}]})
        self.assertEqual(parse_view("dne").unknown(cfg), ("dne",))
        self.assertEqual(parse_view(["den", "dne"]).unknown(cfg), ("dne",))
        self.assertEqual(parse_view("*").unknown(cfg), ())
        self.assertTrue(parse_view("*").covers_all_rooms(cfg))
        self.assertTrue(parse_view(["den", "loft"]).covers_all_rooms(cfg))
        self.assertFalse(parse_view("den").covers_all_rooms(cfg))

    def test_python_and_sql_equivalence_across_view_and_field_matrix(self) -> None:
        views = [
            parse_view("den"),
            parse_view("loft"),
            parse_view(["den", "loft"]),
            parse_view("*"),
            parse_view("unregistered"),
        ]
        fields = [
            Field.HEADLINE,
            Field.SHARE,
            Field.CARD_TAGS,
            Field.ENTITIES,
            Field.CLUSTER_SUMMARY,
            Field.SHARED_CONSTANT,
            Field.CARD_ROW,
            Field.PRIVATE,
            Field.RAW_NODES,
            Field.HISTORY,
            Field.FULL_VECTOR,
            Field.PRIVATE_CONSTANT,
            Field.CONSTANT_ROW,
        ]
        for view in views:
            for field in fields:
                with self.subTest(view=view.label(), field=field.value):
                    py_ids = {
                        row["id"] for row in self.rows if policy.allows(view, field, row)
                    }
                    sql_clause, params = policy.where(view, field, "it")
                    sql_ids = {
                        r["id"]
                        for r in self.conn.execute(
                            f"SELECT id FROM items it WHERE {sql_clause}",
                            params,
                        ).fetchall()
                    }
                    self.assertEqual(py_ids, sql_ids)

    def test_exact_expected_visibility_matrix(self) -> None:
        den_view = parse_view("den")
        multi_view = parse_view(["den", "loft"])
        unknown_view = parse_view("ghost")

        # CARD_ROW: own room (with or without share) + other room with non-blank share
        self.assertTrue(policy.allows(den_view, Field.CARD_ROW, self.rows[0]))
        self.assertFalse(policy.allows(den_view, Field.CARD_ROW, self.rows[2]))
        self.assertTrue(policy.allows(den_view, Field.CARD_ROW, self.rows[3]))
        self.assertFalse(policy.allows(den_view, Field.CARD_ROW, self.rows[4]))
        self.assertTrue(policy.allows(multi_view, Field.CARD_ROW, self.rows[2]))
        self.assertFalse(policy.allows(unknown_view, Field.CARD_ROW, self.rows[0]))
        self.assertTrue(policy.allows(unknown_view, Field.CARD_ROW, self.rows[1]))

        # ROOM-level fields: PRIVATE, RAW_NODES, HISTORY, FULL_VECTOR, PRIVATE_CONSTANT
        for room_field in (
            Field.PRIVATE,
            Field.RAW_NODES,
            Field.HISTORY,
            Field.FULL_VECTOR,
            Field.PRIVATE_CONSTANT,
        ):
            self.assertTrue(policy.allows(den_view, room_field, self.rows[1]))
            self.assertFalse(policy.allows(den_view, room_field, self.rows[3]))
            self.assertTrue(policy.allows(multi_view, room_field, self.rows[3]))
            self.assertTrue(policy.allows(View.ALL, room_field, self.rows[3]))
            self.assertFalse(policy.allows(unknown_view, room_field, self.rows[1]))

        # CONSTANT_ROW: shared=1 visible to any room, shared=0 only to owning room
        self.assertTrue(policy.allows(den_view, Field.CONSTANT_ROW, self.rows[6]))
        self.assertFalse(policy.allows(den_view, Field.CONSTANT_ROW, self.rows[2]))
        self.assertTrue(policy.allows(View.ALL, Field.CONSTANT_ROW, self.rows[2]))

    def test_redact_card_clears_private_for_other_rooms(self) -> None:
        row = {"card_id": "loft#1", "room": "loft", "share": "ok", "private": "secret"}
        self.assertEqual(policy.redact(parse_view("den"), Field.CARD, row)["private"], "")
        self.assertEqual(policy.redact(parse_view("loft"), Field.CARD, row)["private"], "secret")
        self.assertEqual(policy.redact(View.ALL, Field.CARD, row)["private"], "secret")

    def test_every_level_is_covered_by_rules(self) -> None:
        self.assertEqual(set(policy.RULES.keys()), set(Level))
        self.assertEqual(set(policy.FIELDS.keys()), set(Field))

    def test_lint_no_handwritten_visibility_sql_outside_policy_py(self) -> None:
        forbidden = [
            ("qualified room=?", re.compile(r"\.\s*room\s*=\s*\?")),
            ("qualified room IN", re.compile(r"\.\s*room\s+IN\s*\(", re.I)),
            ("share fallback literal", re.compile(r"share,\s*''")),
            ("NULLIF/COALESCE share check", re.compile(r"(?:NULLIF|COALESCE)\s*\([^)]*share", re.I)),
            ("inline shared=1 OR room", re.compile(r"shared\s*=\s*1\s+OR\s+room", re.I)),
            ("CASE WHEN room=", re.compile(r"CASE\s+WHEN[^)]*\.room\s*=", re.I)),
        ]
        src_dir = ROOT / "src"
        violations: list[str] = []
        for path in sorted(src_dir.rglob("*.py")):
            if path.name == "policy.py":
                continue
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                for label, pattern in forbidden:
                    if pattern.search(line):
                        rel = path.relative_to(ROOT)
                        violations.append(f"{rel}:{lineno} [{label}]: {stripped}")
        self.assertEqual(violations, [], "Handwritten visibility SQL outside policy.py:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
