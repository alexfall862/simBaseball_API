-- Season 2: college moves to five seasons of eligibility ("5 for 5") with no
-- redshirt. (services/college_classes.py, docs/college_five_for_five.md)
--
-- Idempotent: CREATE IF NOT EXISTS, so it is safe to re-run.
-- This only creates the record of the conversion. The conversion itself is
-- run afterwards from the admin panel (Market -> Amateur Seeding -> "College
-- five-for-five", dry run first). It adds a season to every college contract
-- that never took a redshirt and clears the redshirt mark from those that did.

-- One row for each college contract the conversion handled, so it can never
-- handle one twice, and so what it did can be read back or undone.
CREATE TABLE IF NOT EXISTS college_five_year_conversion (
    contract_id   INT NOT NULL,
    player_id     INT NOT NULL,
    kind          VARCHAR(24) NOT NULL,      -- 'year_added' | 'redshirt_cleared'
    years_from    INT NOT NULL,
    years_to      INT NOT NULL,
    converted_by  VARCHAR(64) NULL,
    converted_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (contract_id)
);
