-- Season 2: positional familiarity and in-season practice.
-- (services/familiarity.py, docs/position_familiarity.md)
--
-- Idempotent: CREATE IF NOT EXISTS, INSERT IGNORE and information_schema
-- guarded ALTERs, so it is safe to re-run.
--
-- After applying: run the one-time backfill (POST /admin/familiarity/backfill
-- or the "familiarity_backfill" job), then raise familiarity_intensity from 0.

-- ── player_position_experience: the familiarity score itself.
--    One row per (player, position) the player has any points at. ──
SET @sql := IF(
    (SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'player_position_experience'
       AND COLUMN_NAME = 'familiarity') = 0,
    'ALTER TABLE player_position_experience ADD COLUMN familiarity DECIMAL(5,2) NOT NULL DEFAULT 0 AFTER position_code',
    'SELECT 1');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- League year (e.g. 2027) the position was last played, practised or drilled.
-- Drives decay: nothing else is stored per season.
SET @sql := IF(
    (SELECT COUNT(*) FROM information_schema.COLUMNS
     WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'player_position_experience'
       AND COLUMN_NAME = 'last_active_year') = 0,
    'ALTER TABLE player_position_experience ADD COLUMN last_active_year INT NULL AFTER familiarity',
    'SELECT 1');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- ── Practice: one row per player per season. camp_position is the preseason
--    position drill; position_code / attr are the standing in-season picks. ──
CREATE TABLE IF NOT EXISTS player_practice (
  player_id      INT          NOT NULL,
  league_year_id INT          NOT NULL,
  org_id         INT          NULL,
  position_code  VARCHAR(4)   NULL,
  attr           VARCHAR(32)  NULL,
  camp_position  VARCHAR(4)   NULL,
  source         ENUM('auto','user') NOT NULL DEFAULT 'auto',
  set_by         VARCHAR(64)  NULL,
  updated_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (player_id, league_year_id),
  KEY idx_pp_org_year (org_id, league_year_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Weeks of in-season attribute practice, per attribute. Spent at end-season
-- progression (and read again by the following camp's replay).
CREATE TABLE IF NOT EXISTS player_practice_attr_weeks (
  player_id      INT          NOT NULL,
  league_year_id INT          NOT NULL,
  attr           VARCHAR(32)  NOT NULL,
  weeks          SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  PRIMARY KEY (player_id, league_year_id, attr),
  KEY idx_ppaw_year (league_year_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One row per resolution step that has run (weekly practice, camp drills,
-- decay, backfill). The primary key is the idempotency claim.
CREATE TABLE IF NOT EXISTS familiarity_runs (
  run_key  VARCHAR(64) NOT NULL,
  ran_at   DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  summary  JSON        NULL,
  PRIMARY KEY (run_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- ── Tunables (code defaults in services/familiarity.py apply when a key is
--    missing). Intensity starts at 0: the system records and displays but
--    applies no penalty until the dial is raised. ──
INSERT IGNORE INTO league_config (config_key, config_value, description) VALUES
  ('familiarity_intensity',      '0',    'Positional familiarity: global penalty intensity, 0 (off) to 1 (full)'),
  ('familiarity_practice_share', '0.25', 'In-season practice position: share of a starter''s weekly familiarity gain'),
  ('familiarity_camp_points',    '12',   'Camp position drill: familiarity points granted (scaled by age)'),
  ('familiarity_lineup_weight',  '0.25', 'Auto-lineup: position rating lost at a full familiarity penalty'),
  ('practice_attr_steps',        '1',    'In-season attribute practice: grade steps for a full season on one attribute');
