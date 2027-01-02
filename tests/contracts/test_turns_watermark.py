import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import db
from memory_types import Message


def message(uuid: str, *, round_no: int = 1, line_no: int = 1) -> Message:
    return Message(
        role="user",
        speaker="User",
        text=f"text-{uuid}",
        timestamp="2026-07-31T12:00:00Z",
        session_id="session-1",
        seq=line_no,
        round=round_no,
        label=uuid,
        source_uuid=uuid,
        message_seq=1,
        source_file="/tmp/source.jsonl",
        line_no=line_no,
    )


class TurnsWatermarkTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def revision(self) -> int:
        return self.conn.execute(
            "SELECT revision FROM change_watermarks WHERE name='turns'"
        ).fetchone()[0]

    def test_actual_turn_changes_increment_but_idempotent_ingest_does_not(self) -> None:
        self.assertEqual(self.revision(), 0)

        db.ingest_turns(self.conn, [message("a"), message("b", round_no=2, line_no=2)])
        self.assertEqual(self.revision(), 2)

        # ingest_turns uses ON CONFLICT DO UPDATE; identical values must not wake Card Gen.
        db.ingest_turns(self.conn, [message("a"), message("b", round_no=2, line_no=2)])
        self.assertEqual(self.revision(), 2)

        self.conn.execute(
            "UPDATE turns SET round=3 WHERE session_id='session-1' AND source_uuid='b'"
        )
        self.conn.commit()
        self.assertEqual(self.revision(), 3)

        self.conn.execute(
            "DELETE FROM turns WHERE session_id='session-1' AND source_uuid='a'"
        )
        self.conn.commit()
        self.assertEqual(self.revision(), 4)

    def test_direct_adapter_insert_uses_same_watermark(self) -> None:
        self.conn.execute(
            """
            INSERT INTO messages
            (source_uuid, role, speaker, text, timestamp, source)
            VALUES ('future-source:a', 'user', 'User', 'hello',
                    '2026-07-31T12:00:00Z', 'future-adapter')
            """
        )
        self.conn.execute(
            """
            INSERT INTO turns
            (session_id, source_uuid, round, message_seq, source_file, line_no)
            VALUES ('future-session', 'future-source:a', 1, 1, NULL, NULL)
            """
        )
        self.conn.commit()
        self.assertEqual(self.revision(), 1)

    def test_derived_card_writes_do_not_increment_turns_watermark(self) -> None:
        db.ingest_turns(self.conn, [message("a")])
        self.assertEqual(self.revision(), 1)
        self.conn.execute(
            """
            INSERT INTO cards
            (card_id, session_id, turn_start, turn_end, headline,
             share, private, timestamp, room, model)
            VALUES ('session-1#1', 'session-1', 1, 1, 'headline',
                    'share', '', '2026-07-31T12:00:00Z', 'room', 'fake')
            """
        )
        self.conn.execute(
            "INSERT INTO card_tags (card_id, tag) VALUES ('session-1#1', 'test')"
        )
        self.conn.commit()
        self.assertEqual(self.revision(), 1)

    def test_v9_through_v13_migrations_preserve_turns_and_install_contract(self) -> None:
        db_path = Path(self.tmp.name) / "migration.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE messages (
              source_uuid TEXT PRIMARY KEY,
              role TEXT NOT NULL,
              speaker TEXT,
              text TEXT NOT NULL,
              timestamp TEXT,
              parent_uuid TEXT,
              source TEXT,
              model TEXT,
              has_image INTEGER DEFAULT 0,
              image_count INTEGER DEFAULT 0,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE turns (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              session_id TEXT NOT NULL,
              source_uuid TEXT NOT NULL REFERENCES messages(source_uuid),
              round INTEGER NOT NULL,
              message_seq INTEGER DEFAULT 1,
              source_file TEXT,
              line_no INTEGER,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP,
              UNIQUE(session_id, source_uuid)
            );
            CREATE TABLE cards (
              card_id TEXT PRIMARY KEY,
              session_id TEXT NOT NULL
            );
            INSERT INTO messages
              (source_uuid, role, speaker, text, timestamp, source)
            VALUES
              ('existing', 'user', 'User', 'kept', '2026-07-30T12:00:00Z', 'fixture');
            INSERT INTO turns
              (session_id, source_uuid, round, message_seq, source_file, line_no)
            VALUES
              ('existing-session', 'existing', 1, 1, '/fixture/source.jsonl', 1);
            PRAGMA user_version = 9;
            """
        )
        migration = (ROOT / "migrations" / "010-turns-watermark.sql").read_text(
            encoding="utf-8"
        )
        conn.executescript(migration)

        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)
        self.assertEqual(
            conn.execute(
                "SELECT revision FROM change_watermarks WHERE name='turns'"
            ).fetchone()[0],
            0,
        )

        conn.execute(
            """
            INSERT INTO messages
              (source_uuid, role, speaker, text, timestamp, source)
            VALUES
              ('new', 'user', 'User', 'new', '2026-07-31T12:00:00Z', 'fixture')
            """
        )
        conn.execute(
            """
            INSERT INTO turns
              (session_id, source_uuid, round, message_seq, source_file, line_no)
            VALUES
              ('new-session', 'new', 1, 1, '/fixture/new.jsonl', 1)
            """
        )
        conn.commit()
        self.assertEqual(
            conn.execute(
                "SELECT revision FROM change_watermarks WHERE name='turns'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        migration = (
            ROOT / "migrations" / "011-canonical-adapter-contract.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 11)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 2)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
        self.assertEqual(
            [row[1] for row in conn.execute("PRAGMA table_info(messages)")][-3:],
            ["provider", "native_message_id", "native_parent_message_id"],
        )
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_sessions").fetchone()[0], 0)

        migration = (
            ROOT / "migrations" / "012-conversation-tree.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 12)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 2)
        self.assertEqual(
            [row[1] for row in conn.execute("PRAGMA table_info(turns)")][-1:],
            ["is_context"],
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM conversation_nodes").fetchone()[0],
            0,
        )

        migration = (
            ROOT / "migrations" / "013-card-node-membership.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 13)
        card_node_indexes = conn.execute("PRAGMA index_list(card_nodes)").fetchall()
        self.assertFalse(any(row[2] and row[1] != "sqlite_autoindex_card_nodes_1"
                             for row in card_node_indexes))
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        migration = (
            ROOT / "migrations" / "014-card-source-provenance.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 14)
        self.assertIn(
            "source", [row[1] for row in conn.execute("PRAGMA table_info(cards)")]
        )
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        migration = (
            ROOT / "migrations" / "015-phone-source-provenance.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 15)
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        migration = (
            ROOT / "migrations" / "016-card-salience.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 16)
        self.assertEqual(
            [row[1] for row in conn.execute("PRAGMA table_info(card_salience)")],
            ["card_id", "salience", "is_key", "pick_round", "cluster_size", "model", "updated_at"],
        )
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS constants (
              constant_id TEXT PRIMARY KEY,
              room TEXT NOT NULL,
              shared INTEGER NOT NULL DEFAULT 0,
              content TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS constants_room_idx ON constants(room);
            CREATE INDEX IF NOT EXISTS constants_shared_idx ON constants(shared);
            """
        )
        migration = (
            ROOT / "migrations" / "017-drop-constants.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 17)
        self.assertIsNone(
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='constants'"
            ).fetchone()
        )
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS source_sessions (session_id TEXT PRIMARY KEY);
            CREATE INDEX IF NOT EXISTS source_sessions_parent_idx ON source_sessions(session_id);
            CREATE TABLE IF NOT EXISTS card_turn_remap_audit (card_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS conversation_nodes (
              node_id TEXT PRIMARY KEY,
              source TEXT NOT NULL,
              room TEXT NOT NULL,
              native_node_id TEXT NOT NULL,
              parent_node_id TEXT,
              native_parent_node_id TEXT,
              occurred_at TEXT,
              kind TEXT NOT NULL,
              source_type TEXT NOT NULL,
              role TEXT,
              text TEXT,
              message_json TEXT,
              provider TEXT,
              model TEXT,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS card_nodes (
              card_id TEXT NOT NULL,
              node_id TEXT NOT NULL,
              position INTEGER NOT NULL,
              PRIMARY KEY(card_id, node_id)
            );
            """
        )
        migration = (
            ROOT / "migrations" / "018-phase2-tree-native.sql"
        ).read_text(encoding="utf-8")
        conn.executescript(migration)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 18)
        for dropped in ("source_sessions", "card_turn_remap_audit"):
            self.assertIsNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (dropped,),
                ).fetchone()
            )
        for created in ("source_cursors", "conversation_nodes_fts"):
            self.assertIsNotNone(
                conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (created,),
                ).fetchone()
            )
        self.assertEqual(
            conn.execute(
                "SELECT revision FROM change_watermarks WHERE name='nodes'"
            ).fetchone()[0],
            0,
        )
        conn.execute(
            """
            INSERT INTO conversation_nodes
            (node_id, source, room, native_node_id, kind, source_type, role, text, message_json)
            VALUES ('n-evt', 'pi', 'den', 'e1', 'event', 'event', NULL, NULL, NULL),
                   ('n-msg', 'pi', 'den', 'm1', 'message', 'message', 'user', 'hi', '{}')
            """
        )
        conn.commit()
        self.assertEqual(
            conn.execute(
                "SELECT revision FROM change_watermarks WHERE name='nodes'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        conn.close()

    def test_migration_019_salience_key_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v18.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                PRAGMA user_version = 18;
                CREATE TABLE cards (
                  card_id TEXT PRIMARY KEY,
                  session_id TEXT NOT NULL,
                  headline TEXT NOT NULL DEFAULT '',
                  share TEXT NOT NULL DEFAULT '',
                  private TEXT NOT NULL DEFAULT '',
                  room TEXT NOT NULL
                );
                CREATE TABLE card_salience (
                  card_id      TEXT PRIMARY KEY REFERENCES cards(card_id) ON DELETE CASCADE,
                  salience     REAL NOT NULL,
                  is_key       INTEGER NOT NULL DEFAULT 0 CHECK(is_key IN (0, 1)),
                  pick_round   INTEGER,
                  cluster_size INTEGER NOT NULL DEFAULT 1,
                  model        TEXT NOT NULL DEFAULT '',
                  updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO cards (card_id, session_id, room) VALUES ('c#1', 's1', 'den'), ('c#2', 's1', 'den');
                INSERT INTO card_salience (card_id, salience, is_key, pick_round, cluster_size, model)
                VALUES ('c#1', 2.5, 1, 1, 4, 'old');
                """
            )
            migration = (
                ROOT / "migrations" / "019-salience-key-scope.sql"
            ).read_text(encoding="utf-8")
            conn.executescript(migration)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 19)
            row = conn.execute(
                "SELECT key_scope FROM card_salience WHERE card_id = 'c#1'"
            ).fetchone()
            self.assertEqual(row[0], "share")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO card_salience (card_id, salience, is_key, key_scope) VALUES ('c#2', 1.0, 1, 'bad')"
                )

            mig20 = (
                ROOT / "migrations" / "020-curator-pins.sql"
            ).read_text(encoding="utf-8")
            conn.executescript(mig20)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 20)
            conn.execute(
                "INSERT INTO curator_pins (pin_id, room, note, created_night, updated_night) "
                "VALUES ('p1', 'greenhouse', 'long-term note', '2026-12-16', '2026-12-16')"
            )
            conn.execute(
                "INSERT INTO curator_pin_cards (room, pin_id, card_id, added_night) "
                "VALUES ('greenhouse', 'p1', 'c#1', '2026-12-16')"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO curator_pins (pin_id, room, note, status, created_night, updated_night) "
                    "VALUES ('p2', 'greenhouse', 'bad', 'deleted', '2026-12-16', '2026-12-16')"
                )
            conn.commit()

            mig21 = (
                ROOT / "migrations" / "021-tag-resolve-state.sql"
            ).read_text(encoding="utf-8")
            conn.executescript(mig21)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 21)
            conn.execute(
                "INSERT INTO tag_resolve_state (tag, checked_df, checked_max_entity_id) "
                "VALUES ('一次性标签', 1, 42)"
            )
            state_row = conn.execute(
                "SELECT checked_df, checked_max_entity_id FROM tag_resolve_state WHERE tag = '一次性标签'"
            ).fetchone()
            self.assertEqual(tuple(state_row), (1, 42))
            conn.commit()

            mig22 = (
                ROOT / "migrations" / "022-curator-pinned-cards.sql"
            ).read_text(encoding="utf-8")
            conn.executescript(mig22)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 22)
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            self.assertNotIn("curator_pins", tables)
            self.assertNotIn("curator_pin_cards", tables)
            self.assertIn("curator_pinned_cards", tables)
            conn.execute(
                "INSERT INTO curator_pinned_cards (room, card_id, pinned_night, updated_night) "
                "VALUES ('greenhouse', 'c#1', '2027-01-02', '2027-01-02')"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO curator_pinned_cards (room, card_id, status, pinned_night, updated_night) "
                    "VALUES ('greenhouse', 'c#2', 'deleted', '2027-01-02', '2027-01-02')"
                )
            conn.commit()
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            conn.close()

            checked = db.connect(db_path)
            checked.close()


if __name__ == "__main__":
    unittest.main()
