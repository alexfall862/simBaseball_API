-- Season 2: college transfer portal.
-- (services/transfer_portal.py, docs/transfer_portal.md)
--
-- Idempotent: CREATE IF NOT EXISTS and INSERT IGNORE, so it is safe to re-run.
-- Nothing changes for the league until these tables exist: with them in
-- place, completing the draft leaves unsigned high school graduates for the
-- portal instead of placing them as walk-ons straight away.

-- ── One row per league year: where the portal window stands. ──
CREATE TABLE IF NOT EXISTS transfer_portal_state (
    league_year_id INT NOT NULL,
    current_week   INT NOT NULL DEFAULT 0,
    total_weeks    INT NOT NULL DEFAULT 5,
    status         ENUM('pending', 'active', 'complete') NOT NULL DEFAULT 'pending',
    opened_at      DATETIME NULL,
    closed_at      DATETIME NULL,
    created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (league_year_id)
);

-- ── Players in the portal. `source` says how they got there: cut by a
--    program, or a high school graduate nobody signed. ──
CREATE TABLE IF NOT EXISTS transfer_portal_entries (
    id                INT NOT NULL AUTO_INCREMENT,
    league_year_id    INT NOT NULL,
    player_id         INT NOT NULL,
    source            ENUM('cut', 'unsigned') NOT NULL,
    -- The program that cut him; it cannot recruit him back this window.
    from_org_id       INT NULL,
    -- Seasons of college eligibility he has left, the coming one included.
    eligibility_years INT NOT NULL DEFAULT 4,
    redshirted        TINYINT(1) NOT NULL DEFAULT 0,
    star_rating       TINYINT NOT NULL DEFAULT 1,
    composite_score   DECIMAL(8,4) NULL,
    entered_week      INT NOT NULL DEFAULT 0,
    status            ENUM('available', 'committed', 'walkon', 'retired') NOT NULL DEFAULT 'available',
    created_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_portal_entry (league_year_id, player_id),
    KEY ix_portal_entry_status (league_year_id, status)
);

-- ── Weekly points, as recruiting_investments. ──
CREATE TABLE IF NOT EXISTS transfer_portal_investments (
    id             INT NOT NULL AUTO_INCREMENT,
    org_id         INT NOT NULL,
    player_id      INT NOT NULL,
    league_year_id INT NOT NULL,
    week           INT NOT NULL,
    points         INT NOT NULL,
    created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_portal_investment (org_id, player_id, league_year_id, week),
    KEY ix_portal_investment_player (league_year_id, player_id)
);

-- ── Who signed where. The contract is created when the row is. ──
CREATE TABLE IF NOT EXISTS transfer_portal_commitments (
    id             INT NOT NULL AUTO_INCREMENT,
    player_id      INT NOT NULL,
    org_id         INT NOT NULL,
    league_year_id INT NOT NULL,
    week_committed INT NOT NULL,
    points_total   INT NOT NULL DEFAULT 0,
    star_rating    TINYINT NOT NULL DEFAULT 1,
    contract_id    INT NULL,
    created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uq_portal_commitment (league_year_id, player_id),
    KEY ix_portal_commitment_org (league_year_id, org_id)
);

-- ── Settings, beside the recruiting ones they mirror. Missing keys fall
--    back to the recruiting value or the default in the service. ──
INSERT IGNORE INTO recruiting_config (config_key, config_value) VALUES
    ('portal_enabled', '1'),
    ('portal_weeks', '5');
