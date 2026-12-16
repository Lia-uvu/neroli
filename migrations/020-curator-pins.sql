-- schema v20（2026-12-16，每房间动态图钉板 curator_pins + curator_pin_cards）
BEGIN;

CREATE TABLE IF NOT EXISTS curator_pins (
  pin_id        TEXT NOT NULL,
  room          TEXT NOT NULL,
  note          TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'archived')),
  created_night TEXT NOT NULL,
  updated_night TEXT NOT NULL,
  PRIMARY KEY (room, pin_id)
);
CREATE INDEX IF NOT EXISTS curator_pins_room_status_idx
  ON curator_pins(room, status, updated_night DESC);

CREATE TABLE IF NOT EXISTS curator_pin_cards (
  room        TEXT NOT NULL,
  pin_id      TEXT NOT NULL,
  card_id     TEXT NOT NULL REFERENCES cards(card_id) ON DELETE CASCADE,
  added_night TEXT NOT NULL,
  PRIMARY KEY (room, pin_id, card_id),
  FOREIGN KEY (room, pin_id) REFERENCES curator_pins(room, pin_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS curator_pin_cards_card_idx
  ON curator_pin_cards(card_id);

PRAGMA user_version = 20;

COMMIT;
