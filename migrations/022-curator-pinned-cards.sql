-- schema v22（2027-01-02，极简卡片图钉表 curator_pinned_cards，替代 v20 的 curator_pins/curator_pin_cards）
BEGIN;

DROP TABLE IF EXISTS curator_pin_cards;
DROP TABLE IF EXISTS curator_pins;

CREATE TABLE IF NOT EXISTS curator_pinned_cards (
  room          TEXT NOT NULL,
  card_id       TEXT NOT NULL REFERENCES cards(card_id) ON DELETE CASCADE,
  status        TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived')),
  pinned_night  TEXT NOT NULL,
  updated_night TEXT NOT NULL,
  PRIMARY KEY (room, card_id)
);
CREATE INDEX IF NOT EXISTS curator_pinned_cards_room_status_idx
  ON curator_pinned_cards(room, status, updated_night DESC);
CREATE INDEX IF NOT EXISTS curator_pinned_cards_card_idx
  ON curator_pinned_cards(card_id);

PRAGMA user_version = 22;

COMMIT;
