-- Season 2: who ran each organization, season by season.
-- (services/staff_history.py, docs/team_pages.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- Nothing is recorded until this table exists.

-- One row a person in a seat for a stretch of a season. A seat that changes
-- hands mid-season has a row for each holder. Recorded each week from the
-- seats on `organizations` (source 'recorded'), filled in for 2026 from the
-- seats as they stood when this was turned on (source 'backfill'), or set by
-- an admin who knows better (source 'admin').
CREATE TABLE IF NOT EXISTS org_staff_terms (
    id             INT NOT NULL AUTO_INCREMENT,
    org_id         INT NOT NULL,
    league_year_id INT NOT NULL,
    role           VARCHAR(16) NOT NULL,
    username       VARCHAR(100) NOT NULL,
    first_week     INT NULL,
    last_week      INT NULL,
    source         VARCHAR(16) NOT NULL DEFAULT 'recorded',
    note           VARCHAR(200) NULL,
    updated_by     VARCHAR(64) NULL,
    updated_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY idx_staff_org (org_id, league_year_id),
    KEY idx_staff_user (username)
);
