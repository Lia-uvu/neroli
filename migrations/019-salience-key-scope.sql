-- schema v19（2026-12-13，card_salience 新增 key_scope，区分公开层与 private 层关键卡）
BEGIN;

ALTER TABLE card_salience
  ADD COLUMN key_scope TEXT NOT NULL DEFAULT 'share'
  CHECK(key_scope IN ('share', 'private'));

PRAGMA user_version = 19;

COMMIT;
