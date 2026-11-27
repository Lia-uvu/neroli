-- v17: remove legacy constants table (midlayer now only generates digest.md).
DROP INDEX IF EXISTS constants_room_idx;
DROP INDEX IF EXISTS constants_shared_idx;
DROP TABLE IF EXISTS constants;

PRAGMA user_version = 17;
