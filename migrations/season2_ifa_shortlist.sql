-- Season 2: a club's shortlist of international amateur prospects.
-- (services/ifa_signing.py, docs/ifa_signing_frontend_guide.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- Nothing changes for the league until this table exists: without it the
-- prospects list still works, every prospect reads as not shortlisted, and
-- adding to a shortlist answers 400.
--
-- A shortlist is not tied to a league year: a prospect nobody signs stays in
-- the pool, and stays on the shortlists he was on.
CREATE TABLE IF NOT EXISTS ifa_shortlist (
    org_id     INT NOT NULL,
    player_id  INT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (org_id, player_id),
    KEY ix_ifa_shortlist_player (player_id)
);
