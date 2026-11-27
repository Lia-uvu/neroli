-- v16: card_salience — per-card continuous salience from Jev NONE-sentinel competition.
CREATE TABLE IF NOT EXISTS card_salience (
  card_id      TEXT PRIMARY KEY REFERENCES cards(card_id) ON DELETE CASCADE,
  salience     REAL NOT NULL,
  is_key       INTEGER NOT NULL DEFAULT 0 CHECK(is_key IN (0, 1)),
  pick_round   INTEGER,
  cluster_size INTEGER NOT NULL DEFAULT 1,
  model        TEXT NOT NULL DEFAULT '',
  updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS card_salience_key_idx ON card_salience(is_key, salience DESC);

PRAGMA user_version = 16;
