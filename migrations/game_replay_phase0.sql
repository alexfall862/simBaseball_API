-- Visual game replay, phase 0 (docs/game_replay_plan.md sections 5, 9, 10).
-- Idempotent: guarded ADD COLUMNs and CREATE TABLE IF NOT EXISTS. Works with
-- the mysql client and with scripts/game_replay_phase0.py migrate.
--
-- APPLY BEFORE DEPLOYING THE CODE. The result-storing INSERT and every
-- play-by-play reader name game_results.play_by_play_z.

-- ── Compressed play-by-play. Old rows keep their text in play_by_play_json;
--    new rows write here and leave the text column NULL. ──
SET @sql := IF(
    (SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'game_results' AND COLUMN_NAME = 'play_by_play_z') = 0,
    'ALTER TABLE game_results ADD COLUMN play_by_play_z MEDIUMBLOB NULL AFTER play_by_play_json',
    'SELECT 1');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- ── Archive copy of the action list that older rows carry inside
--    boxscore_json (stats.playbyplay). scripts/game_replay_phase0.py
--    slim-boxscores moves it here, compressed. NO endpoint reads this column:
--    archived games keep showing exactly what they showed before. ──
SET @sql := IF(
    (SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'game_results' AND COLUMN_NAME = 'play_by_play_archive_z') = 0,
    'ALTER TABLE game_results ADD COLUMN play_by_play_archive_z MEDIUMBLOB NULL AFTER play_by_play_z',
    'SELECT 1');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- ── Team logo URL (seeded by scripts/game_replay_phase0.py seed-logos). ──
SET @sql := IF(
    (SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'teams' AND COLUMN_NAME = 'logo_url') = 0,
    'ALTER TABLE teams ADD COLUMN logo_url VARCHAR(255) NULL AFTER color_three',
    'SELECT 1');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- ── Jersey numbers. A separate table, not columns on simbbPlayers: roster
--    queries select every player column, and preferred_number must stay
--    hidden from users. Numbers are strings because "0" and "00" differ. ──
CREATE TABLE IF NOT EXISTS player_jersey (
    player_id        INT NOT NULL,
    jersey_number    VARCHAR(2) NULL,
    preferred_number VARCHAR(2) NULL,
    org_id           INT NULL,
    level_id         INT NULL,
    user_chosen      TINYINT(1) NOT NULL DEFAULT 0,
    updated_at       TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (player_id),
    KEY idx_player_jersey_roster (org_id, level_id, jersey_number),
    CONSTRAINT fk_player_jersey_player FOREIGN KEY (player_id) REFERENCES simbbPlayers (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- user_chosen: the worn number was picked by the organisation's user, so it
-- follows the player to later rosters while it is free there. Guarded add for
-- databases that created player_jersey before this column existed.
SET @sql := IF(
    (SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'player_jersey' AND COLUMN_NAME = 'user_chosen') = 0,
    'ALTER TABLE player_jersey ADD COLUMN user_chosen TINYINT(1) NOT NULL DEFAULT 0 AFTER level_id',
    'SELECT 1');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;
