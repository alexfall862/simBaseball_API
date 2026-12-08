"""The recruit finder (services/recruit_finder.py): its pure rules, and
annotating a pool against an in-memory database."""
import pytest
from sqlalchemy import create_engine, text
from werkzeug.datastructures import MultiDict

from services import familiarity
from services import recruit_finder as F


def settings():
    return familiarity.settings_from_config({})


def args(**values):
    return MultiDict({k: str(v) for k, v in values.items()})


def recruit(pid, own=None, **changes):
    player = {"id": pid, "bat_hand": "R", "pitch_hand": "R", "star_rating": 3,
              "familiarity": F.familiarity_rows(own or {}, settings()),
              "recruiting": {"status": "Open", "committed_to": None, "interest_gauge": "Low",
                             "competitor_team_ids": [], "on_board": False, "passed": False,
                             "your_points": 0}}
    player["recruiting"].update(changes.pop("recruiting", {}))
    player.update(changes)
    return player


def test_positions_read_most_familiar_first_with_a_college_tier():
    rows = F.familiarity_rows({"ss": 28.0, "cf": 8.0}, settings())
    assert rows[0]["position"] == "SS" and rows[0]["played"]
    assert rows[0]["tier"] in familiarity.TIERS
    # Shortstop carries over to other infield spots he has not played.
    carried = [r for r in rows if not r["played"]]
    assert carried and all(r["score"] <= rows[0]["score"] for r in carried)
    assert F.familiarity_rows({}, settings()) == []


def test_a_position_is_named_either_way():
    assert (F.position_code("SS"), F.position_code("1b"), F.position_code("fb")) == ("ss", "fb", "fb")
    assert F.position_code("QB") is None and F.position_code(None) is None


def test_the_leading_competitors_are_those_near_the_leader():
    points = [(40, 400, 100), (41, 410, 60), (42, 420, 40), (43, 430, 50)]
    assert F.leading_competitors(points, 43) == [400, 410]          # 420 is under half; 430 is us
    assert F.leading_competitors([], 43) == []


def test_filters_read_from_a_query_string():
    f = F.parse_filters(args(fam_pos="SS", fam_min="capable", hide_committed=1, competitors_max=0,
                             bats="l", passed="only", board="off"))
    assert (f["position"], f["min_tier"], f["hide_committed"], f["max_competitors"]) == \
        ("ss", "Capable", True, 0)
    assert (f["bats"], f["passed"], f["board"]) == ("L", "only", False)
    plain = F.parse_filters(args())
    assert (plain["position"], plain["passed"], plain["board"], plain["max_competitors"]) == \
        (None, "hide", None, None)


def test_passed_committed_and_contested_recruits_are_filtered():
    plain = F.parse_filters(args())
    assert F.keep(recruit(1), plain)
    assert not F.keep(recruit(1, recruiting={"passed": True}), plain)
    assert F.keep(recruit(1, recruiting={"passed": True}), F.parse_filters(args(passed="only")))
    assert not F.keep(recruit(1), F.parse_filters(args(passed="only")))
    signed = recruit(1, recruiting={"committed_to": {"org_id": 40}})
    assert F.keep(signed, plain) and not F.keep(signed, F.parse_filters(args(hide_committed=1)))
    busy = recruit(1, recruiting={"competitor_team_ids": [400, 410]})
    assert not F.keep(busy, F.parse_filters(args(competitors_max=1)))
    assert F.keep(busy, F.parse_filters(args(competitors_max=2)))
    assert not F.keep(recruit(1), F.parse_filters(args(board="on")))
    assert not F.keep(recruit(1, bat_hand="L"), F.parse_filters(args(bats="R")))
    assert F.keep(recruit(1, pitch_hand="L"), F.parse_filters(args(throws="L")))


def test_a_position_filter_wants_familiarity_there():
    shortstop = recruit(1, {"ss": 28.0})
    catcher = recruit(2, {"c": 28.0})
    at_short = F.parse_filters(args(fam_pos="SS"))
    assert F.keep(shortstop, at_short) and not F.keep(catcher, at_short)
    # Second base only by carry-over: a seasoned shortstop can play it, but has not.
    veteran = recruit(5, {"ss": 99.0})
    assert F.keep(veteran, F.parse_filters(args(fam_pos="2B")))
    assert not F.keep(veteran, F.parse_filters(args(fam_pos="2B", fam_played=1)))
    top = F.parse_filters(args(fam_pos="SS", fam_min="Proficient"))
    assert F.keep(recruit(3, {"ss": 99.0}), top) and not F.keep(recruit(4, {"ss": 1.0}), top)


def test_sorting_by_familiarity_competition_and_interest():
    a, b = recruit(1, {"ss": 28.0, "cf": 7.0}), recruit(2, {"ss": 21.0, "cf": 20.0})
    at_short, anywhere = F.parse_filters(args(fam_pos="SS")), F.parse_filters(args())
    assert F.sort_value(a, "familiarity", at_short) > F.sort_value(b, "familiarity", at_short)
    at_center = F.parse_filters(args(fam_pos="CF"))
    assert F.sort_value(b, "familiarity", at_center) > F.sort_value(a, "familiarity", at_center)
    assert F.sort_value(a, "familiarity", anywhere) == 28.0           # his best position
    assert F.sort_value(recruit(3), "familiarity", at_short) == 0.0
    busy = recruit(4, recruiting={"competitor_team_ids": [1, 2], "interest_gauge": "High"})
    assert F.sort_value(busy, "competitors", anywhere) == 2.0
    assert F.sort_value(busy, "interest", anywhere) > F.sort_value(a, "interest", anywhere)


def test_scores_never_leave_and_columns_sort_like_the_pool():
    players = [recruit(1, {"ss": 28.0})]
    F.strip_private(players)
    assert all("score" not in row for row in players[0]["familiarity"])
    rows = [{"lastname": "baker", "power_pot": "B"}, {"lastname": "Able", "power_pot": "A+"},
            {"lastname": None, "power_pot": None}]
    F.column_sort(rows, "lastname", False)
    assert [r["lastname"] for r in rows] == ["Able", "baker", None]
    F.column_sort(rows, "power_pot", False)
    assert [r["power_pot"] for r in rows] == ["A+", "B", None]
    F.column_sort(rows, "power_pot", True)
    assert [r["power_pot"] for r in rows] == ["B", "A+", None]


def test_only_what_the_program_has_scouted_counts_as_scouted():
    assert not F.is_scouted({"id": 1, "power_pot": "?", "eye_pot": None})
    assert F.is_scouted({"id": 1, "power_pot": "?", "eye_pot": "B+"})
    seen = recruit(1, recruiting={"scouted": True})
    wanted = F.parse_filters(args(scouted=1))
    assert F.keep(seen, wanted) and not F.keep(recruit(2), wanted)
    rows = [{"power_pot": "?"}, {"power_pot": "C"}]
    F.column_sort(rows, "power_pot", False)
    assert [r["power_pot"] for r in rows] == ["C", "?"]          # unseen sorts last


def test_a_roster_is_counted_by_position_and_class():
    # Five seasons: year 1 of 5 is a freshman, the last year a graduate; a
    # transfer on a two-year contract is a senior in its first year.
    assert [F.class_of(5, 1), F.class_of(5, 4), F.class_of(5, 5), F.class_of(2, 1)] == [
        "FR", "SR", "GR", "SR"]
    table = F.needs_table([
        {"position": "SS", "class": "SR", "leaving": True}, {"position": "SS", "class": "FR", "leaving": False},
        {"position": "SP", "class": "JR", "leaving": False}, {"position": "RP", "class": "GR", "leaving": True},
        {"position": "DH", "class": "SO", "leaving": False}])
    by = {row["position"]: row for row in table}
    assert (by["SS"]["total"], by["SS"]["leaving"], by["SS"]["returning"]) == (2, 1, 1)
    assert (by["P"]["total"], by["P"]["classes"]["JR"], by["P"]["leaving"]) == (2, 1, 1)
    assert by["C"]["total"] == 0 and by["Other"]["total"] == 1


@pytest.fixture()
def conn(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(F, "installed", lambda _conn: True)
    monkeypatch.setattr(familiarity, "is_installed", lambda _conn: True)
    monkeypatch.setattr(familiarity, "load_settings", lambda _conn: settings())
    with engine.begin() as c:
        for ddl in (
            "CREATE TABLE recruiting_state (league_year_id INTEGER, current_week INTEGER)",
            "CREATE TABLE recruiting_config (config_key TEXT, config_value TEXT)",
            "CREATE TABLE recruiting_board (org_id INTEGER, league_year_id INTEGER, player_id INTEGER)",
            "CREATE TABLE recruiting_passes (org_id INTEGER, league_year_id INTEGER, player_id INTEGER, "
            "created_by TEXT, created_at TEXT)",
            "CREATE TABLE recruiting_investments (org_id INTEGER, league_year_id INTEGER, player_id INTEGER, "
            "week INTEGER, points INTEGER)",
            "CREATE TABLE recruiting_commitments (player_id INTEGER, org_id INTEGER, league_year_id INTEGER, "
            "week_committed INTEGER)",
            "CREATE TABLE organizations (id INTEGER PRIMARY KEY, org_abbrev TEXT)",
            "CREATE TABLE teams (id INTEGER PRIMARY KEY, orgID INTEGER, team_level INTEGER)",
            "CREATE TABLE simbbPlayers (id INTEGER PRIMARY KEY, signing_tendency TEXT, ptype TEXT)",
            "CREATE TABLE player_position_experience (player_id INTEGER, position_code TEXT, "
            "familiarity REAL, last_active_year INTEGER)",
        ):
            c.execute(text(ddl))
        c.execute(text("INSERT INTO recruiting_state VALUES (4, 3)"))
        c.execute(text("INSERT INTO organizations VALUES (40, 'AAA'), (41, 'BBB'), (42, 'CCC')"))
        c.execute(text("INSERT INTO teams VALUES (400, 40, 3), (410, 41, 3), (420, 42, 3)"))
        c.execute(text("INSERT INTO simbbPlayers VALUES (1, 'Signs Normal', 'Position'), "
                       "(2, 'Signs Early', 'Position'), (3, NULL, 'Pitcher')"))
        c.execute(text("INSERT INTO recruiting_board VALUES (40, 4, 1)"))
        # Player 1: we have 30, BBB 40 (10 of it this week, hidden), CCC 5.
        c.execute(text("INSERT INTO recruiting_investments VALUES (40, 4, 1, 1, 20), (40, 4, 1, 2, 10), "
                       "(41, 4, 1, 2, 30), (41, 4, 1, 3, 10), (42, 4, 1, 1, 5)"))
        c.execute(text("INSERT INTO recruiting_commitments VALUES (2, 41, 4, 2)"))
        c.execute(text("INSERT INTO player_position_experience VALUES (1, 'ss', 27.0, NULL), "
                       "(3, 'p', 25.0, NULL)"))
    with engine.begin() as c:
        yield c


def pool():
    return [{"id": 1, "star_rating": 3, "bat_hand": "R", "pitch_hand": "R"},
            {"id": 2, "star_rating": 5, "bat_hand": "L", "pitch_hand": "R"},
            {"id": 3, "star_rating": None, "bat_hand": "R", "pitch_hand": "L"}]


def test_a_pool_is_annotated_as_the_board_would(conn):
    players = pool()
    F.annotate(conn, players, 40, 4)
    one, two, three = (p["recruiting"] for p in players)
    assert (one["on_board"], one["your_points"], one["passed"]) == (True, 30, False)
    assert one["competitor_team_ids"] == [410]          # BBB's 30 leads; CCC's 5 is under half
    assert one["interest_gauge"] in F.INTEREST_ORDER and one["status"] != "Open"
    assert two["status"] == "Signed to BBB" and two["committed_to"]["team_id"] == 410
    assert (three["status"], three["competitor_team_ids"], three["your_points"]) == ("Open", [], 0)
    assert players[0]["familiarity"][0]["position"] == "SS"
    assert players[2]["familiarity"][0]["position"] == "P" and players[1]["familiarity"] == []


def test_passing_hides_a_recruit_until_it_is_taken_back(conn):
    assert F.add_pass(conn, 40, 4, 3, "coach") == {"player_id": 3, "passed": True}
    F.add_pass(conn, 40, 4, 3)                           # twice is once
    assert F.pass_ids(conn, 40, 4) == {3} and F.pass_ids(conn, 41, 4) == set()
    shown = F.apply(conn, pool(), 40, 4, args(), None, False)
    assert [p["id"] for p in shown] == [1, 2]
    only = F.apply(conn, pool(), 40, 4, args(passed="only"), None, False)
    assert [p["id"] for p in only] == [3]
    F.remove_pass(conn, 40, 4, 3)
    assert len(F.apply(conn, pool(), 40, 4, args(), None, False)) == 3


def test_the_finder_filters_and_sorts_the_pool(conn):
    open_only = F.apply(conn, pool(), 40, 4, args(hide_committed=1, competitors_max=0), None, False)
    assert [p["id"] for p in open_only] == [3]
    by_fam = F.apply(conn, pool(), 40, 4, args(), "familiarity", True)
    assert [p["id"] for p in by_fam] == [1, 3, 2]
    shortstops = F.apply(conn, pool(), 40, 4, args(fam_pos="SS", fam_played=1), "familiarity", True)
    assert [p["id"] for p in shortstops] == [1]
