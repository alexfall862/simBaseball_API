-- Season 2: the champions' crown.
-- (services/champion_crown.py, docs/champion_crown_frontend_guide.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- Nothing changes for the league until this table exists: without it
-- GET /awards/crown answers installed: false and the writes answer 400.
--
-- One row per season a World Series was won. The artwork is made off-site
-- and uploaded by an admin; each champion adds one item, so every season
-- keeps its own version. `enabled` is the champion club's own choice to show
-- the crown on its players, and starts off.
CREATE TABLE IF NOT EXISTS champion_crowns (
    league_year_id     INT NOT NULL,
    enabled            TINYINT NOT NULL DEFAULT 0,
    enabled_updated_at DATETIME NULL,
    image              MEDIUMBLOB NULL,
    image_mime         VARCHAR(40) NULL,
    image_updated_at   DATETIME NULL,
    PRIMARY KEY (league_year_id)
);
