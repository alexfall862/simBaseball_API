-- Season 2: a club's scouting watchlist.
-- (services/scouting_board.py, docs/scouting_board_frontend_guide.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- Nothing changes for the league until this table exists: without it the
-- scouting board still works, nobody reads as watched, and adding to a
-- watchlist answers 400.
--
-- One list per club for any player it scouts: pros now, the draft later.
-- International prospects keep their own list (ifa_shortlist).
CREATE TABLE IF NOT EXISTS scouting_watchlist (
    org_id     INT NOT NULL,
    player_id  INT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (org_id, player_id),
    KEY ix_scouting_watchlist_player (player_id)
);
