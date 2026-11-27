-- schema v18（2026-11-27，Phase 2 Step 1：清理遗留空表、新增 source_cursors / nodes 水位 / conversation_nodes_fts / card_nodes_node_idx）
BEGIN;

DROP INDEX IF EXISTS source_sessions_parent_idx;
DROP TABLE IF EXISTS source_sessions;
DROP TABLE IF EXISTS card_turn_remap_audit;

CREATE INDEX IF NOT EXISTS card_nodes_node_idx ON card_nodes(node_id);

CREATE TABLE IF NOT EXISTS source_cursors (
  adapter    TEXT NOT NULL,
  room       TEXT NOT NULL,
  locator    TEXT NOT NULL,
  mtime      REAL NOT NULL,
  size       INTEGER NOT NULL,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (adapter, room, locator)
);

INSERT OR IGNORE INTO change_watermarks (name, revision) VALUES ('nodes', 0);

CREATE TRIGGER IF NOT EXISTS nodes_watermark_after_insert
AFTER INSERT ON conversation_nodes
WHEN NEW.kind = 'message'
BEGIN
  UPDATE change_watermarks
  SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
  WHERE name = 'nodes';
END;

CREATE TRIGGER IF NOT EXISTS nodes_watermark_after_update
AFTER UPDATE ON conversation_nodes
WHEN (OLD.kind = 'message' OR NEW.kind = 'message')
  AND (
    OLD.parent_node_id IS NOT NEW.parent_node_id
    OR OLD.kind IS NOT NEW.kind
    OR OLD.role IS NOT NEW.role
    OR OLD.text IS NOT NEW.text
  )
BEGIN
  UPDATE change_watermarks
  SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
  WHERE name = 'nodes';
END;

CREATE TRIGGER IF NOT EXISTS nodes_watermark_after_delete
AFTER DELETE ON conversation_nodes
WHEN OLD.kind = 'message'
BEGIN
  UPDATE change_watermarks
  SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP
  WHERE name = 'nodes';
END;

CREATE VIRTUAL TABLE IF NOT EXISTS conversation_nodes_fts USING fts5(
  node_id UNINDEXED,
  room UNINDEXED,
  text
);

PRAGMA user_version = 18;

COMMIT;
