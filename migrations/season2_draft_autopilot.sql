-- Season 2: draft plans, autopilot and the draft's clock settings.
-- (services/draft_auto.py, docs/draft_autopilot.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- Nothing changes for the league until both tables exist: without them the
-- draft runs as before (one clock length, rounds marked live or auto, auto
-- picks by the consensus ranking) and the plan endpoints answer 400.

-- One row per club per draft: whether it is on autopilot, and the plan its
-- automatic picks follow once its board (draft_player_queue) is used up.
CREATE TABLE IF NOT EXISTS draft_plans (
    league_year_id INT NOT NULL,
    org_id         INT NOT NULL,
    autopilot      TINYINT(1) NOT NULL DEFAULT 0,
    plan_json      TEXT NULL,
    updated_by     VARCHAR(64) NULL,
    updated_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (league_year_id, org_id)
);

-- One row per draft: the clock by round, the rounds of each draft day, and
-- the switches the admin holds (automate every club; waiting for a day).
CREATE TABLE IF NOT EXISTS draft_settings (
    league_year_id INT NOT NULL,
    settings_json  TEXT NULL,
    updated_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (league_year_id)
);
