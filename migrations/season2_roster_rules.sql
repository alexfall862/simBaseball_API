-- Season 2: roster limits and injured-list terms that are enforced, and the
-- league's trade block. (services/roster_rules.py, docs/roster_rules.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- Nothing changes for the league until these tables exist: without them
-- roster limits stay a warning, a player can come off the injured list at
-- any time, and the movement and trade block endpoints answer "not turned on".

-- One row: the rules as the commissioner has set them (see DEFAULT_SETTINGS).
CREATE TABLE IF NOT EXISTS roster_settings (
    id            TINYINT NOT NULL,
    settings_json TEXT NULL,
    updated_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
);

-- When a player went on the injured list, so he cannot come off it before
-- his term is up. One row a contract, replaced each time he is placed.
CREATE TABLE IF NOT EXISTS injured_list_terms (
    contract_id    INT NOT NULL,
    player_id      INT NOT NULL,
    org_id         INT NOT NULL,
    league_year_id INT NOT NULL,
    placed_week    INT NOT NULL,
    min_weeks      INT NOT NULL,
    placed_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (contract_id)
);

-- A move the league made to bring a club inside its roster limits. Shown to
-- the club until it is acknowledged or the player is moved again.
CREATE TABLE IF NOT EXISTS roster_forced_moves (
    id             INT NOT NULL AUTO_INCREMENT,
    league_year_id INT NOT NULL,
    org_id         INT NOT NULL,
    player_id      INT NOT NULL,
    contract_id    INT NOT NULL,
    from_level     INT NOT NULL,
    to_level       INT NOT NULL,
    season_week    INT NOT NULL,
    overall        VARCHAR(16) NULL,
    created_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at    DATETIME NULL,
    resolved_by    VARCHAR(64) NULL,
    PRIMARY KEY (id),
    KEY idx_forced_org (org_id, resolved_at)
);

-- The trade block: players a club says it will move.
CREATE TABLE IF NOT EXISTS trade_block (
    org_id     INT NOT NULL,
    player_id  INT NOT NULL,
    note       VARCHAR(200) NULL,
    created_by VARCHAR(64) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (org_id, player_id)
);

-- What a club is looking for in a trade: positions and a short note.
CREATE TABLE IF NOT EXISTS trade_block_needs (
    org_id     INT NOT NULL,
    needs_json TEXT NULL,
    note       VARCHAR(200) NULL,
    updated_by VARCHAR(64) NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (org_id)
);
