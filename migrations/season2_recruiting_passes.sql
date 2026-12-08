-- Season 2: recruits a college program has passed on, so its finder stops
-- showing them. (services/recruit_finder.py, docs/recruit_finder.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- Until this table exists the finder works without the pass action.

CREATE TABLE IF NOT EXISTS recruiting_passes (
    org_id         INT NOT NULL,
    league_year_id INT NOT NULL,
    player_id      INT NOT NULL,
    created_by     VARCHAR(64) NULL,
    created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (org_id, league_year_id, player_id)
);
