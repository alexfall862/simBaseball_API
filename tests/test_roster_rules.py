"""Roster rules (services/roster_rules.py): the pure rules, and the
injured-list terms, forced moves and trade block against an in-memory
database."""
import pytest
from sqlalchemy import create_engine, text

from services import roster_rules as R


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def test_defaults_enforce_limits_and_a_two_week_injured_list():
    s = R.normalize_settings(None)
    assert s == {"enforce_limits": True, "il_min_weeks": 2, "il_requires_injury": True}


def test_settings_are_checked():
    assert R.normalize_settings({"il_min_weeks": "4", "enforce_limits": 0})["il_min_weeks"] == 4
    assert R.normalize_settings({"enforce_limits": 0})["enforce_limits"] is False
    for bad in ({"il_min_weeks": -1}, {"il_min_weeks": 99}, {"il_min_weeks": "soon"}):
        with pytest.raises(ValueError):
            R.normalize_settings(bad)


# --------------------------------------------------------------------------- #
# Injured-list terms
# --------------------------------------------------------------------------- #

TERM = {"league_year_id": 4, "placed_week": 10, "min_weeks": 2}


def test_a_player_stays_on_the_injured_list_for_his_term():
    assert R.il_eligible_week(10, 2) == 12
    assert "week 12" in R.il_block_reason(TERM, 4, 10, False)
    assert "1 more week" in R.il_block_reason(TERM, 4, 11, False)
    assert R.il_block_reason(TERM, 4, 12, False) is None
    assert R.il_block_reason(TERM, 4, 30, False) is None


def test_a_term_does_not_bind_in_the_offseason_another_season_or_without_one():
    assert R.il_block_reason(TERM, 4, 10, True) is None
    assert R.il_block_reason(TERM, 5, 1, False) is None
    assert R.il_block_reason(None, 4, 10, False) is None
    assert R.il_block_reason({**TERM, "min_weeks": 0}, 4, 10, False) is None


# --------------------------------------------------------------------------- #
# Roster limits
# --------------------------------------------------------------------------- #

def p(pid, overall, age=25, level=9, on_ir=False):
    return {"player_id": pid, "overall": overall, "age": age, "level_id": level, "on_ir": on_ir}


def test_the_surplus_is_the_lowest_by_the_scouts_overall():
    players = [p(1, 60), p(2, 45), p(3, "55"), p(4, 40), p(5, 70)]
    assert [x["player_id"] for x in R.pick_surplus(players, 3)] == [4, 2]
    assert R.pick_surplus(players, 5) == [] and R.pick_surplus(players, None) == []


def test_ties_go_to_the_older_player_then_the_higher_id_and_unknowns_first():
    players = [p(1, 50, age=24), p(2, 50, age=31), p(3, 50, age=31), p(4, None), p(5, 80)]
    assert [x["player_id"] for x in R.pick_surplus(players, 1)] == [4, 3, 2, 1]


def test_overalls_read_as_numbers():
    assert R.overall_value("55") == 55.0 and R.overall_value(60) == 60.0
    assert R.overall_value(None) == -1.0 and R.overall_value("B+") == -1.0


def test_level_counts_leave_out_the_injured_list_and_only_warn_for_unassigned():
    limits = {9: {"level_name": "mlb", "min_roster": 2, "max_roster": 2},
              4: {"level_name": "scraps", "min_roster": 0, "max_roster": 1}}
    players = [p(1, 60), p(2, 50), p(3, 40), p(4, 70, on_ir=True), p(5, 30, level=4), p(6, 30, level=4)]
    mlb, unassigned = R.level_counts(players, limits)
    assert (mlb["count"], mlb["injured_list"], mlb["over_limit"], mlb["under_limit"]) == (3, 1, True, False)
    assert (unassigned["count"], unassigned["over_limit"], unassigned["warning"]) == (2, False, True)
    short = R.level_counts([p(1, 60)], limits)[0]
    assert short["under_limit"] and not short["over_limit"]


# --------------------------------------------------------------------------- #
# The trade block's inputs
# --------------------------------------------------------------------------- #

def test_notes_are_one_trimmed_line_and_capped():
    assert R.clean_note("  want   pitching\nback ") == "want pitching back"
    assert R.clean_note("") is None and R.clean_note(None) is None
    assert len(R.clean_note("x" * 500)) == R.MAX_NOTE


def test_positions_are_known_ones_once_in_order():
    assert R.clean_positions(["ss", "SP", "ss", " c "]) == ["SP", "C", "SS"]
    assert R.clean_positions([]) == []
    with pytest.raises(ValueError):
        R.clean_positions(["QB"])
    with pytest.raises(ValueError):
        R.clean_positions("SS")


# --------------------------------------------------------------------------- #
# Against a database
# --------------------------------------------------------------------------- #

@pytest.fixture()
def conn(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(R, "installed", lambda _conn: True)
    with engine.begin() as c:
        for ddl in (
            "CREATE TABLE timestamp_state (id INTEGER PRIMARY KEY, week INTEGER, is_offseason INTEGER)",
            "CREATE TABLE roster_settings (id INTEGER PRIMARY KEY, settings_json TEXT)",
            "CREATE TABLE injured_list_terms (contract_id INTEGER PRIMARY KEY, player_id INTEGER, "
            "org_id INTEGER, league_year_id INTEGER, placed_week INTEGER, min_weeks INTEGER)",
            "CREATE TABLE roster_forced_moves (id INTEGER PRIMARY KEY AUTOINCREMENT, league_year_id INTEGER, "
            "org_id INTEGER, player_id INTEGER, contract_id INTEGER, from_level INTEGER, to_level INTEGER, "
            "season_week INTEGER, overall TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, "
            "resolved_at TEXT, resolved_by TEXT)",
            "CREATE TABLE trade_block (org_id INTEGER, player_id INTEGER, note TEXT, created_by TEXT, "
            "created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (org_id, player_id))",
            "CREATE TABLE trade_block_needs (org_id INTEGER PRIMARY KEY, needs_json TEXT, note TEXT, "
            "updated_by TEXT)",
            "CREATE TABLE contracts (id INTEGER PRIMARY KEY, playerID INTEGER, current_level INTEGER, "
            "current_year INTEGER, isFinished INTEGER DEFAULT 0)",
            "CREATE TABLE contractDetails (id INTEGER PRIMARY KEY, contractID INTEGER, year INTEGER)",
            "CREATE TABLE contractTeamShare (contractDetailsID INTEGER, orgID INTEGER, isHolder INTEGER)",
            "CREATE TABLE player_injury_events (id INTEGER PRIMARY KEY, player_id INTEGER, weeks_remaining INTEGER)",
            "CREATE TABLE player_injury_state (player_id INTEGER PRIMARY KEY, status TEXT)",
        ):
            c.execute(text(ddl))
        c.execute(text("INSERT INTO timestamp_state VALUES (1, 10, 0)"))
        # Player 100 belongs to org 1 at MLB; player 200 to org 2.
        c.execute(text("INSERT INTO contracts VALUES (7, 100, 9, 1, 0), (8, 200, 9, 1, 0)"))
        c.execute(text("INSERT INTO contractDetails VALUES (70, 7, 1), (80, 8, 1)"))
        c.execute(text("INSERT INTO contractTeamShare VALUES (70, 1, 1), (80, 2, 1)"))
    with engine.begin() as c:
        yield c


def test_settings_are_stored_and_merged(conn):
    assert R.get_settings(conn)["il_min_weeks"] == 2
    assert R.save_settings(conn, {"il_min_weeks": 3})["il_min_weeks"] == 3
    saved = R.save_settings(conn, {"enforce_limits": False})
    assert (saved["il_min_weeks"], saved["enforce_limits"]) == (3, False)
    assert R.get_settings(conn) == saved


def test_only_a_hurt_player_goes_on_the_injured_list_in_season(conn):
    with pytest.raises(ValueError):
        R.check_il_placement(conn, 100)
    conn.execute(text("INSERT INTO player_injury_events VALUES (1, 100, 3)"))
    conn.execute(text("INSERT INTO player_injury_state VALUES (100, 'injured')"))
    R.check_il_placement(conn, 100)
    # In the offseason, and with the rule off, anyone may be placed.
    conn.execute(text("UPDATE timestamp_state SET is_offseason = 1"))
    R.check_il_placement(conn, 200)
    conn.execute(text("UPDATE timestamp_state SET is_offseason = 0"))
    R.save_settings(conn, {"il_requires_injury": False})
    R.check_il_placement(conn, 200)


def test_a_placement_starts_a_term_that_blocks_coming_off(conn):
    term = R.record_il_placement(conn, 7, 100, 1, 4)
    assert (term["placed_week"], term["min_weeks"]) == (10, 2)
    with pytest.raises(ValueError):
        R.check_il_activation(conn, 7, 4)
    conn.execute(text("UPDATE timestamp_state SET week = 12"))
    R.check_il_activation(conn, 7, 4)
    # A second placement replaces the first term.
    R.record_il_placement(conn, 7, 100, 1, 4)
    with pytest.raises(ValueError):
        R.check_il_activation(conn, 7, 4)
    R.clear_il_term(conn, 7)
    R.check_il_activation(conn, 7, 4)
    R.check_il_activation(conn, 999, 4)      # never placed under these rules


def test_a_forced_move_stays_open_until_acknowledged_or_the_player_moves(conn):
    def force(contract_id, player_id):
        conn.execute(text("UPDATE contracts SET current_level = 4 WHERE id = :c"), {"c": contract_id})
        conn.execute(text(
            "INSERT INTO roster_forced_moves (league_year_id, org_id, player_id, contract_id, "
            "from_level, to_level, season_week, overall) VALUES (4, 1, :p, :c, 9, 4, 10, '45')"),
            {"p": player_id, "c": contract_id})
    force(7, 100)
    opened = R._open_forced(conn, 1)
    assert [(m["player_id"], m["from_level"], m["to_level"]) for m in opened] == [(100, 9, 4)]
    assert R._open_forced(conn, 2) == []
    # Another club cannot acknowledge it; the club itself can, once.
    assert R.resolve_forced(conn, 2, opened[0]["id"], "x") is False
    assert R.resolve_forced(conn, 1, opened[0]["id"], "alex") is True
    assert R.resolve_forced(conn, 1, opened[0]["id"], "alex") is False
    assert R._open_forced(conn, 1) == []
    # Moving the player again closes it without an acknowledgement.
    force(7, 100)
    conn.execute(text("UPDATE contracts SET current_level = 8 WHERE id = 7"))
    assert R._open_forced(conn, 1) == []
    assert conn.execute(text(
        "SELECT resolved_by FROM roster_forced_moves ORDER BY id DESC LIMIT 1")).scalar() == "moved"


def test_a_club_lists_only_its_own_players(conn):
    listed = R.block_add(conn, 1, 100, "  want pitching ", "alex")
    assert listed == {"org_id": 1, "player_id": 100, "note": "want pitching", "on_block": True}
    with pytest.raises(ValueError):
        R.block_add(conn, 1, 200, None, "alex")          # org 2's player
    # Listing again changes the note, not the count.
    R.block_add(conn, 1, 100, "anything", "alex")
    rows = R._block_rows(conn, org_id=1)
    assert list(rows) == [100] and rows[100]["note"] == "anything"
    assert R.block_remove(conn, 1, 100) is True and R.block_remove(conn, 1, 100) is False


def test_a_finished_contract_cannot_be_listed(conn):
    conn.execute(text("UPDATE contracts SET isFinished = 1 WHERE id = 7"))
    with pytest.raises(ValueError):
        R.block_add(conn, 1, 100, None, None)


def test_needs_are_stored_and_replaced(conn):
    assert R.get_needs(conn, 1) == {"positions": [], "note": None}
    assert R.set_needs(conn, 1, ["ss", "RP"], " a bat too ", "alex") == \
        {"positions": ["RP", "SS"], "note": "a bat too"}
    assert R.set_needs(conn, 1, [], None, "alex") == {"positions": [], "note": None}
    with pytest.raises(ValueError):
        R.set_needs(conn, 1, ["QB"], None, "alex")


def test_limits_are_not_enforced_in_the_offseason_or_when_switched_off(conn):
    conn.execute(text("UPDATE timestamp_state SET is_offseason = 1"))
    assert R.enforce_limits(conn, 4) == {"ran": False, "reason": "offseason", "moves": []}
    conn.execute(text("UPDATE timestamp_state SET is_offseason = 0"))
    R.save_settings(conn, {"enforce_limits": False})
    assert R.enforce_limits(conn, 4)["reason"] == "enforcement is switched off"


def test_nothing_applies_before_the_tables_exist(monkeypatch):
    monkeypatch.setattr(R, "installed", lambda _conn: False)
    R.check_il_placement(None, 1)                      # allowed: no rule yet
    assert R.record_il_placement(None, 7, 100, 1, 4) is None
    assert R.enforce_limits(None, 4)["reason"] == "not installed"
    assert R.block_view(None, 1) == {"installed": False, "players": [], "needs": []}
    with pytest.raises(ValueError):
        R.block_add(None, 1, 100, None, None)


def test_only_clubs_over_a_limit_are_looked_at():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE contracts (id INTEGER PRIMARY KEY, playerID INTEGER, current_level INTEGER, "
                       "current_year INTEGER, isActive INTEGER, onIR INTEGER)"))
        c.execute(text("CREATE TABLE contractDetails (id INTEGER PRIMARY KEY, contractID INTEGER, year INTEGER)"))
        c.execute(text("CREATE TABLE contractTeamShare (contractDetailsID INTEGER, orgID INTEGER, isHolder INTEGER)"))
        # org, level, on the injured list, active contract
        players = [(1, 9, 0, 1), (1, 9, 0, 1), (1, 9, 0, 1),          # org 1: three at MLB
                   (2, 9, 0, 1), (2, 9, 0, 1), (2, 9, 1, 1),          # org 2: two, and one on the list
                   (3, 9, 0, 1), (3, 9, 0, 1), (3, 9, 0, 0),          # org 3: two, and a dead contract
                   (4, 4, 0, 1), (4, 4, 0, 1), (4, 4, 0, 1),          # org 4: three unassigned
                   (5, 8, 0, 1), (5, 8, 0, 1), (5, 8, 0, 1)]          # org 5: three at AAA
        for i, (org, level, on_ir, active) in enumerate(players, start=1):
            c.execute(text("INSERT INTO contracts VALUES (:i, :i, :l, 1, :a, :ir)"),
                      {"i": i, "l": level, "a": active, "ir": on_ir})
            # A second-year detail row must not count him twice.
            c.execute(text("INSERT INTO contractDetails VALUES (:d, :i, 1), (:d2, :i, 2)"),
                      {"d": i * 10, "d2": i * 10 + 1, "i": i})
            c.execute(text("INSERT INTO contractTeamShare VALUES (:d, :o, 1), (:d2, :o, 1)"),
                      {"d": i * 10, "d2": i * 10 + 1, "o": org})
        limits = {9: {"max_roster": 2}, 8: {"max_roster": 2}, 4: {"max_roster": 2}}
        assert R.clubs_over(c, limits) == [1, 5]
        assert R.clubs_over(c, limits, org_id=5) == [5] and R.clubs_over(c, limits, org_id=2) == []
        assert R.clubs_over(c, {9: {"max_roster": None}, 8: {"max_roster": 5}}) == []
