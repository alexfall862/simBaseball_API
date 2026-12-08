"""Five seasons of college eligibility (services/college_classes.py): the
class rules, and the one-time conversion against an in-memory database."""
import pytest
from sqlalchemy import create_engine, text

from services import college_classes as C


def test_a_class_is_the_seasons_left_of_five():
    assert [C.class_abbrev(5, year) for year in (1, 2, 3, 4, 5)] == ["FR", "SO", "JR", "SR", "GR"]
    # A transfer's shorter contract: two seasons left is a senior, then a graduate.
    assert [C.class_abbrev(2, 1), C.class_abbrev(2, 2)] == ["SR", "GR"]
    # Nothing odd about a contract past its end or longer than five.
    assert C.class_abbrev(5, 9) == "GR" and C.class_abbrev(7, 1) == "FR"
    assert [C.class_name_for_left(n) for n in (5, 1, 0, 9)] == \
        ["Freshman", "Graduate", "Graduate", "Freshman"]


def test_the_draft_class_is_by_seasons_left_after_this_one():
    assert [C.draft_class(n) for n in (-1, 0, 1, 2, 3, 4, 6)] == \
        ["graduate", "graduate", "senior", "junior", "sophomore", "freshman", "freshman"]
    sql = C.draft_class_sql("c")
    assert "c.years - c.current_year <= 0 THEN 'graduate'" in sql and sql.endswith("ELSE 'freshman' END")


def contract(cid, years, year, redshirt=0):
    return {"id": cid, "playerID": cid * 10, "years": years, "current_year": year,
            "isExtension": redshirt}


def test_the_conversion_adds_a_season_or_clears_a_redshirt():
    plan = C.conversion_plan([contract(1, 4, 4), contract(2, 4, 1), contract(3, 5, 4, 1),
                              contract(4, 2, 1)])
    by = {p["contract_id"]: p for p in plan}
    # A senior comes back as a senior with a graduate year to come.
    assert (by[1]["kind"], by[1]["years_to"], by[1]["class_from"], by[1]["class_to"]) == \
        ("year_added", 5, "SR", "SR")
    assert (by[2]["years_to"], by[2]["class_to"]) == (5, "FR")
    # A redshirt junior (year 4 of 5) keeps his five seasons and reads as a senior.
    assert (by[3]["kind"], by[3]["years_to"], by[3]["class_from"], by[3]["class_to"]) == \
        ("redshirt_cleared", 5, "RS JR", "SR")
    # A transfer with two seasons left gets a third.
    assert (by[4]["years_to"], by[4]["class_to"]) == (3, "JR")


@pytest.fixture()
def conn(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(C, "conversion_installed", lambda _conn: True)
    with engine.begin() as c:
        for ddl in (
            "CREATE TABLE contracts (id INTEGER PRIMARY KEY, playerID INTEGER, years INTEGER, "
            "current_year INTEGER, isExtension INTEGER, isFinished INTEGER, current_level INTEGER)",
            "CREATE TABLE contractDetails (id INTEGER PRIMARY KEY AUTOINCREMENT, contractID INTEGER, "
            "year INTEGER, salary REAL)",
            "CREATE TABLE contractTeamShare (contractDetailsID INTEGER, orgID INTEGER, isHolder INTEGER, "
            "salary_share REAL)",
            "CREATE TABLE college_five_year_conversion (contract_id INTEGER PRIMARY KEY, player_id INTEGER, "
            "kind TEXT, years_from INTEGER, years_to INTEGER, converted_by TEXT, converted_at TEXT)",
            "CREATE TABLE league_state (current_league_year_id INTEGER)",
            "CREATE TABLE draft_eligible_players (player_id INTEGER, league_year_id INTEGER, source TEXT, "
            "class_year TEXT)",
            "CREATE TABLE draft_picks (id INTEGER PRIMARY KEY, league_year_id INTEGER, player_id INTEGER)",
            "CREATE TABLE draft_signing (draft_pick_id INTEGER, class_year TEXT)",
        ):
            c.execute(text(ddl))
        c.execute(text("INSERT INTO league_state VALUES (4)"))
        # 1: senior, 2: redshirt junior, 3: finished (left school), 4: a pro, 5: a high schooler
        rows = [(1, 10, 4, 4, 0, 0, 3, 40), (2, 20, 5, 4, 1, 0, 3, 40), (3, 30, 4, 4, 0, 1, 3, 41),
                (4, 40, 3, 1, 0, 0, 9, 1), (5, 50, 4, 2, 0, 0, 1, 340)]
        for cid, pid, years, year, rs, done, level, org in rows:
            c.execute(text("INSERT INTO contracts VALUES (:c, :p, :y, :cy, :rs, :d, :l)"),
                      {"c": cid, "p": pid, "y": years, "cy": year, "rs": rs, "d": done, "l": level})
            for yr in range(1, years + 1):
                detail = c.execute(text(
                    "INSERT INTO contractDetails (contractID, year, salary) VALUES (:c, :y, 40000)"),
                    {"c": cid, "y": yr})
                c.execute(text("INSERT INTO contractTeamShare VALUES (:d, :o, 1, 1.0)"),
                          {"d": detail.lastrowid, "o": org})
        # Player 20 was drafted this year and his signing is open.
        c.execute(text("INSERT INTO draft_picks VALUES (7, 4, 20), (8, 1, 20)"))
        c.execute(text("INSERT INTO draft_signing VALUES (7, 'junior'), (8, 'junior')"))
        c.execute(text("INSERT INTO draft_eligible_players VALUES (10, 4, 'college', 'senior'), "
                       "(20, 4, 'college', 'junior'), (30, 4, 'college', 'senior'), "
                       "(50, 4, 'hs', 'hs_senior'), (10, 1, 'college', 'junior')"))
    with engine.begin() as c:
        yield c


def years_of(conn):
    return {int(r[0]): (int(r[1]), int(r[2])) for r in conn.execute(text(
        "SELECT id, years, isExtension FROM contracts")).all()}


def test_a_dry_run_changes_nothing(conn):
    before = years_of(conn)
    summary = C.convert_to_five(conn, dry_run=True)
    assert (summary["contracts"], summary["year_added"], summary["redshirt_cleared"]) == (2, 1, 1)
    assert summary["by_class"] == {"SR -> SR": 1, "RS JR -> SR": 1}
    assert years_of(conn) == before
    assert conn.execute(text("SELECT COUNT(*) FROM college_five_year_conversion")).scalar() == 0


def test_the_conversion_runs_once(conn):
    first = C.convert_to_five(conn, dry_run=False, executed_by="admin")
    assert first["contracts"] == 2
    after = years_of(conn)
    # Only the two college contracts changed; the finished one, the pro and the high schooler did not.
    assert after == {1: (5, 0), 2: (5, 0), 3: (4, 0), 4: (3, 0), 5: (4, 0)}
    # The added season can be paid: it has its detail and its holder.
    added = conn.execute(text("""
        SELECT cts.orgID, cts.isHolder FROM contractDetails cd
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
        WHERE cd.contractID = 1 AND cd.year = 5""")).all()
    assert [tuple(r) for r in added] == [(40, 1)]
    assert conn.execute(text(
        "SELECT COUNT(*) FROM contractDetails WHERE contractID = 2")).scalar() == 5
    # This year's pool is relabelled: one season left is a senior, none a graduate,
    # and the player who already left school is a graduate. Other years are untouched.
    pool = {(int(r[0]), int(r[1])): r[2] for r in conn.execute(text(
        "SELECT player_id, league_year_id, class_year FROM draft_eligible_players")).all()}
    assert pool == {(10, 4): "senior", (20, 4): "senior", (30, 4): "graduate",
                    (50, 4): "hs_senior", (10, 1): "junior"}
    signing = dict(conn.execute(text("SELECT draft_pick_id, class_year FROM draft_signing")).all())
    assert signing == {7: "senior", 8: "junior"}
    # Again: nothing left to do.
    again = C.convert_to_five(conn, dry_run=False)
    assert again["contracts"] == 0 and years_of(conn) == after
