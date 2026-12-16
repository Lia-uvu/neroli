-- schema v21（2026-12-16，记录已审查但暂未归并的 df=1 标签水位，避免稳态重复调用裁判）
BEGIN;

CREATE TABLE IF NOT EXISTS tag_resolve_state (
  tag                   TEXT PRIMARY KEY,
  checked_df            INTEGER NOT NULL,
  checked_max_entity_id INTEGER NOT NULL DEFAULT 0,
  checked_at            TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

PRAGMA user_version = 21;

COMMIT;
