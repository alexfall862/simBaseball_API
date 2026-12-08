"""Organization pages (services/team_history.py) and staff history
(services/staff_history.py): the pure rules, and the queries against an
in-memory database."""
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, text

from services import staff_history as S
from services import team_history as T


# --------------------------------------------------------------------------- #
# Pure rules
# --------------------------------------------------------------------------- #

def rec(team, w, l):
    return {"team_id": team, "wins": w, "losses": l}


def test_division_finish_places_by_percentage_and_counts_games_back():
    records = [rec(1, 90, 72), rec(2, 95, 67), rec(3, 90, 70), rec(4, 0, 0)]
    assert T.division_finish(2, records) == {"place": 1, "of": 3, "games_back": 0.0}
    assert T.division_finish(3, records) == {"place": 2, "of": 3, "games_back": 4.0}
    assert T.division_finish(1, records)["games_back"] == 5.0
    assert T.division_finish(4, records) is None       # no games, no finish


def series(sid, rnd, a, b, wa, wb, winner):
    return {"id": sid, "round": rnd, "team_a_id": a, "team_b_id": b,
            "wins_a": wa, "wins_b": wb, "winner_team_id": winner}


def test_a_postseason_run_reads_its_rounds_in_order():
    run = T.postseason_run(5, [series(3, "CS", 9, 5, 4, 2, 9), series(1, "WC", 5, 7, 2, 1, 5),
                               series(2, "DS", 2, 5, 1, 3, 5)])
    assert [r["round"] for r in run["rounds"]] == ["WC", "DS", "CS"]
    assert (run["rounds"][2]["wins"], run["rounds"][2]["losses"]) == (2, 4)
    assert run["result"] == "Lost in Championship Series" and not run["champion"]


def test_a_title_and_a_run_still_going():
    champion = T.postseason_run(5, [series(1, "WS", 5, 8, 4, 3, 5)])
    assert (champion["result"], champion["champion"]) == ("World Series champions", True)
    going = T.postseason_run(5, [series(1, "DS", 5, 8, 1, 1, None)])
    assert going["result"] == "In Division Series"
    assert T.postseason_run(5, [series(1, "WS", 1, 2, 4, 0, 1)]) is None


def test_a_college_run_names_its_stages():
    run = T.postseason_run(3, [series(1, "REG_G1", 3, 4, 1, 0, 3), series(2, "SUP", 3, 6, 2, 1, 3),
                               series(3, "FINAL", 3, 8, 2, 0, 3)])
    assert run["result"] == "National champions"
    assert [r["label"] for r in run["rounds"]] == ["Regional", "Super Regional", "College World Series finals"]


def test_a_trade_touches_mlb_by_the_level_recorded_then_the_level_now():
    details = {"org_a_id": 1, "org_b_id": 2, "players_to_b": [10], "players_to_a": [20, 21],
               "player_levels": {"10": 8, "20": 9}}
    moved = T.trade_moves_mlb(details, 1, {10: 9, 21: 6})
    assert (moved["received"], moved["sent"], moved["touches_mlb"]) == ([20, 21], [10], True)
    other = T.trade_moves_mlb(details, 2, {})
    assert (other["received"], other["sent"]) == ([10], [20, 21])
    old = {"org_a_id": 1, "players_to_b": [10], "players_to_a": [20]}
    assert T.trade_moves_mlb(old, 1, {10: 7, 20: 6})["touches_mlb"] is False
    assert T.trade_moves_mlb(old, 1, {10: 9})["touches_mlb"] is True


def test_the_rotation_is_the_slotted_candidates_in_turn_order():
    candidates = [{"player_id": 7, "slot": 3}, {"player_id": 8, "slot": 4}, {"player_id": 5, "slot": 1},
                  {"player_id": 99, "slot": None}]            # a spot starter
    assert T.rotation_turns(candidates) == [{"player_id": 7, "slot": 3}, {"player_id": 8, "slot": 4},
                                            {"player_id": 5, "slot": 1}]
    assert T.rotation_turns([{"player_id": 1, "slot": None}]) == []     # no rotation set


def test_staff_seats_ignore_empty_and_computer_run_seats():
    assert S.holder("  alex ") == "alex"
    for empty in (None, "", "AI", "ai", " none "):
        assert S.holder(empty) is None


def test_recording_extends_the_same_holder_and_opens_a_term_for_a_new_one():
    seats = [{"org_id": 1, "league": "mlb", "seats": {"owner": "alex", "gm": "sam"}},
             {"org_id": 2, "league": "mlb", "seats": {"owner": "Jo"}}]
    latest = {(1, "owner"): {"id": 7, "username": "ALEX", "last_week": 4},
              (1, "gm"): {"id": 8, "username": "pat", "last_week": 4},
              (2, "owner"): {"id": 9, "username": "jo", "last_week": 6}}
    plan = S.plan_recording(seats, latest, 6)
    assert plan["extend"] == [{"id": 7, "last_week": 6}]           # jo already at week 6
    assert plan["open"] == [{"org_id": 1, "role": "gm", "username": "sam",
                             "first_week": 6, "last_week": 6}]


def test_an_admin_term_is_checked():
    term = S.clean_term({"role": "GM", "username": " sam ", "first_week": "3", "last_week": 9,
                         "note": "  took over  mid-season "})
    assert term == {"role": "gm", "username": "sam", "first_week": 3, "last_week": 9,
                    "note": "took over mid-season"}
    for bad in ({"role": "coachx", "username": "a"}, {"role": "gm", "username": "AI"},
                {"role": "gm", "username": "a", "first_week": 9, "last_week": 3},
                {"role": "gm", "username": "a", "first_week": "soon"}):
        with pytest.raises(ValueError):
            S.clean_term(bad)


# --------------------------------------------------------------------------- #
# Against a database
# --------------------------------------------------------------------------- #

@pytest.fixture()
def conn(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(S, "installed", lambda _conn: True)
    with engine.begin() as c:
        for ddl in (
            "CREATE TABLE organizations (id INTEGER PRIMARY KEY, org_abbrev TEXT, league TEXT, "
            "owner_name TEXT, gm_name TEXT, manager_name TEXT, scout_name TEXT, coach TEXT)",
            "CREATE TABLE teams (id INTEGER PRIMARY KEY, orgID INTEGER, team_abbrev TEXT, team_city TEXT, "
            "team_name TEXT, team_nickname TEXT, team_level INTEGER, conference TEXT, division TEXT, "
            "color_one TEXT, color_two TEXT, color_three TEXT, ballpark_name TEXT, ballpark_attendance INTEGER)",
            "CREATE TABLE seasons (id INTEGER PRIMARY KEY, year INTEGER)",
            "CREATE TABLE league_years (id INTEGER PRIMARY KEY, league_year INTEGER)",
            "CREATE TABLE league_state (current_league_year_id INTEGER)",
            "CREATE TABLE timestamp_state (id INTEGER PRIMARY KEY, week INTEGER)",
            "CREATE TABLE game_results (game_id INTEGER PRIMARY KEY, season INTEGER, league_level INTEGER, "
            "game_type TEXT, home_team_id INTEGER, away_team_id INTEGER, home_score INTEGER, "
            "away_score INTEGER, game_outcome TEXT)",
            "CREATE TABLE playoff_series (id INTEGER PRIMARY KEY, league_year_id INTEGER, league_level INTEGER, "
            "round TEXT, team_a_id INTEGER, team_b_id INTEGER, wins_a INTEGER, wins_b INTEGER, "
            "winner_team_id INTEGER)",
            "CREATE TABLE award_types (code TEXT PRIMARY KEY, name TEXT, category TEXT, sort_order INTEGER)",
            "CREATE TABLE player_awards (id INTEGER PRIMARY KEY, player_id INTEGER, league_year_id INTEGER, "
            "award_code TEXT, sub_league TEXT, position_code TEXT, team_id INTEGER, is_winner INTEGER)",
            "CREATE TABLE simbbPlayers (id INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT, ptype TEXT)",
            "CREATE TABLE player_batting_stats (player_id INTEGER, team_id INTEGER, games INTEGER, "
            "at_bats INTEGER, hits INTEGER, home_runs INTEGER, rbi INTEGER, stolen_bases INTEGER, runs INTEGER)",
            "CREATE TABLE player_pitching_stats (player_id INTEGER, team_id INTEGER, games INTEGER, "
            "wins INTEGER, strikeouts INTEGER, saves INTEGER, innings_pitched_outs INTEGER, earned_runs INTEGER)",
            "CREATE TABLE draft_picks (id INTEGER PRIMARY KEY, league_year_id INTEGER, round INTEGER, "
            "pick_in_round INTEGER, overall_pick INTEGER, original_org_id INTEGER, current_org_id INTEGER, "
            "player_id INTEGER)",
            "CREATE TABLE contracts (id INTEGER PRIMARY KEY, playerID INTEGER, current_level INTEGER, "
            "current_year INTEGER, isActive INTEGER, isFinished INTEGER)",
            "CREATE TABLE contractDetails (id INTEGER PRIMARY KEY, contractID INTEGER, year INTEGER, salary REAL)",
            "CREATE TABLE contractTeamShare (contractDetailsID INTEGER, orgID INTEGER, isHolder INTEGER, "
            "salary_share REAL)",
            "CREATE TABLE transaction_log (id INTEGER PRIMARY KEY, transaction_type TEXT, league_year_id INTEGER, "
            "primary_org_id INTEGER, secondary_org_id INTEGER, player_id INTEGER, details TEXT, "
            "executed_at TIMESTAMP, executed_by TEXT)",
            "CREATE TABLE org_staff_terms (id INTEGER PRIMARY KEY AUTOINCREMENT, org_id INTEGER, "
            "league_year_id INTEGER, role TEXT, username TEXT, first_week INTEGER, last_week INTEGER, "
            "source TEXT DEFAULT 'recorded', note TEXT, updated_by TEXT, updated_at TEXT)",
        ):
            c.execute(text(ddl))
        c.execute(text("INSERT INTO organizations VALUES (1, 'NYM', 'mlb', 'alex', 'sam', '', NULL, NULL), "
                       "(2, 'PHI', 'mlb', NULL, NULL, NULL, NULL, NULL), (3, 'ATL', 'mlb', NULL, NULL, NULL, NULL, NULL)"))
        c.execute(text("INSERT INTO teams (id, orgID, team_abbrev, team_level, conference, division) VALUES "
                       "(1, 1, 'NYM', 9, 'NL', 'East'), (2, 2, 'PHI', 9, 'NL', 'East'), "
                       "(3, 3, 'ATL', 9, 'NL', 'East'), (11, 1, 'SYR', 8, NULL, NULL), "
                       "(12, 1, 'NYU', 4, NULL, NULL), (90, 1, 'USA', 99, NULL, NULL)"))
        c.execute(text("INSERT INTO seasons VALUES (1, 2026)"))
        c.execute(text("INSERT INTO league_years VALUES (1, 2026), (4, 2027)"))
        c.execute(text("INSERT INTO league_state VALUES (4)"))
        c.execute(text("INSERT INTO timestamp_state VALUES (1, 5)"))
        games = [(1, 2, 5, 3), (2, 1, 4, 2), (1, 3, 6, 1), (3, 2, 2, 2), (2, 3, 1, 0)]
        for i, (home, away, hs, as_) in enumerate(games, start=1):
            outcome = "CANCELLED" if hs == as_ else ("HOME_WIN" if hs > as_ else "AWAY_WIN")
            c.execute(text("INSERT INTO game_results VALUES (:i, 1, 9, 'regular', :h, :a, :hs, :as_, :o)"),
                      {"i": i, "h": home, "a": away, "hs": hs, "as_": as_, "o": outcome})
        c.execute(text("INSERT INTO playoff_series VALUES (1, 1, 9, 'DS', 1, 3, 3, 1, 1), "
                       "(2, 1, 9, 'CS', 2, 1, 4, 2, 2)"))
        c.execute(text("INSERT INTO award_types VALUES ('mvp', 'Most Valuable Player', 'major', 1)"))
        c.execute(text("INSERT INTO simbbPlayers VALUES (100, 'Al', 'Able', 'Position'), "
                       "(101, 'Bo', 'Baker', 'Pitcher'), (102, 'Cy', 'Cole', 'Position')"))
        c.execute(text("INSERT INTO player_awards VALUES (1, 100, 1, 'mvp', 'NL', '', 1, 1), "
                       "(2, 102, 1, 'mvp', 'NL', '', 1, 0)"))
        c.execute(text("INSERT INTO player_batting_stats VALUES (100, 1, 150, 600, 180, 30, 90, 5, 80), "
                       "(102, 1, 40, 100, 20, 2, 9, 9, 10)"))
        c.execute(text("INSERT INTO player_pitching_stats VALUES (101, 1, 30, 14, 190, 0, 540, 50)"))
        c.execute(text("INSERT INTO draft_picks VALUES (1, 4, 1, 3, 3, 1, 1, 102), (2, 4, 2, 9, 39, 2, 1, 100), "
                       "(3, 4, 3, 3, 63, 1, 1, NULL)"))
        c.execute(text("INSERT INTO contracts VALUES (5, 100, 9, 1, 1, 0), (6, 101, 8, 2, 1, 0)"))
        c.execute(text("INSERT INTO contractDetails VALUES (50, 5, 1, 1000000), (60, 6, 2, 500000), "
                       "(61, 6, 1, 400000)"))
        c.execute(text("INSERT INTO contractTeamShare VALUES (50, 1, 1, 1.0), (60, 1, 1, 0.5), "
                       "(60, 2, 0, 0.5), (61, 1, 1, 1.0)"))
    with engine.begin() as c:
        yield c


def test_a_season_row_has_the_record_finish_and_postseason(conn):
    page = T.org_page(conn, 1)
    # Neither the unassigned level nor a national team filed under the organization is an affiliate.
    assert page["team"]["team_abbrev"] == "NYM" and [a["team_abbrev"] for a in page["affiliates"]] == ["SYR"]
    (season,) = page["seasons"]
    # NYM: beat PHI 5-3, lost to PHI 2-4, beat ATL 6-1; a cancelled game does not count.
    assert (season["year"], season["wins"], season["losses"], season["run_diff"]) == (2026, 2, 1, 5)
    assert season["group"] == "NL East"
    assert season["finish"] == {"place": 1, "of": 3, "games_back": 0.0}
    assert season["postseason"]["result"] == "Lost in Championship Series"
    assert page["titles"] == []
    # The affiliate has no games: no line.
    assert page["affiliates"][0]["season"] is None
    club = {"id": 1, "team_level": 9}
    (latest,) = T.season_rows(conn, club, latest_only=True)
    assert (latest["wins"], latest["losses"]) == (2, 1)


def test_the_page_lists_awards_leaders_drafts_payroll_and_staff(conn):
    page = T.org_page(conn, 1)
    assert [(a["name"], a["award_name"], a["year"]) for a in page["awards"]] == \
        [("Al Able", "Most Valuable Player", 2026)]             # a finalist is not a winner
    batting = {c["key"]: c for c in page["leaders"]["batting"]}
    assert [r["name"] for r in batting["hr"]["rows"]] == ["Al Able", "Cy Cole"]
    assert [r["value"] for r in batting["avg"]["rows"]] == [".300"]      # only 300 at bats or more
    pitching = {c["key"]: c for c in page["leaders"]["pitching"]}
    assert pitching["era"]["rows"][0]["value"] == "2.50" and pitching["sv"]["rows"] == []
    (draft,) = page["draft_classes"]
    assert [(p["name"], p["acquired"]) for p in draft["picks"]] == [("Cy Cole", False), ("Al Able", True)]
    # 1,000,000 + half of the second (current) year's 500,000; the first year is past.
    assert page["payroll"] == 1250000.0
    assert page["staff"]["current"] == {"owner": "alex", "gm": "sam", "manager": None, "scout": None}


def test_recording_and_backfilling_staff(conn):
    first = S.record_current(conn, 4, 1)
    assert (first["opened"], first["extended"]) == (2, 0)
    assert S.record_current(conn, 4, 2)["extended"] == 2
    conn.execute(text("UPDATE organizations SET gm_name = 'pat' WHERE id = 1"))
    third = S.record_current(conn, 4, 3)
    assert (third["opened"], third["extended"]) == (1, 1)
    terms = [(t["role"], t["username"], t["first_week"], t["last_week"])
             for t in S.terms_for_org(conn, 1) if t["league_year_id"] == 4]
    assert sorted(terms) == [("gm", "pat", 3, 3), ("gm", "sam", 1, 2), ("owner", "alex", 1, 3)]
    # A past season from the seats now, once.
    filled = S.backfill(conn, 1, dry_run=False)
    assert sorted((a["role"], a["username"]) for a in filled["added"]) == [("gm", "pat"), ("owner", "alex")]
    assert S.backfill(conn, 1, dry_run=False)["added"] == []
    # An admin corrects 2026's GM.
    gm = next(t for t in S.terms_for_org(conn, 1) if t["league_year_id"] == 1 and t["role"] == "gm")
    S.update_term(conn, gm["id"], {"role": "gm", "username": "sam"}, "admin")
    fixed = next(t for t in S.terms_for_org(conn, 1) if t["id"] == gm["id"])
    assert (fixed["username"], fixed["source"]) == ("sam", "admin")
    added = S.add_term(conn, 1, 1, {"role": "manager", "username": "lee", "first_week": 20}, "admin")
    assert S.delete_term(conn, added["id"]) is True and S.delete_term(conn, added["id"]) is False
    assert {t["org_abbrev"] for t in S.list_terms(conn, league_year_id=1)} == {"NYM"}
    picks = S.choices(conn)
    assert [s["year"] for s in picks["seasons"]] == [2027, 2026]
    assert picks["orgs"][0]["roles"] == ["owner", "gm", "manager", "scout"]


def test_recent_activity_keeps_the_last_week_and_mlb_trades(conn):
    now = datetime(2027, 5, 10, 12, 0)
    rows = [
        (1, "promote", 4, 1, None, 100, {"from_level": 8, "to_level": 9}, now - timedelta(days=2)),
        (2, "demote", 4, 1, None, 101, {"from_level": 9, "to_level": 8}, now - timedelta(days=9)),
        (3, "release", 4, 1, None, 102, {}, now - timedelta(days=1)),
        (4, "trade", 4, 2, 1, None, {"org_a_id": 2, "players_to_b": [100], "players_to_a": [101],
                                    "player_levels": {"100": 9, "101": 8}}, now - timedelta(days=40)),
        (5, "trade", 4, 1, 3, None, {"org_a_id": 1, "players_to_b": [102], "players_to_a": [],
                                    "player_levels": {"102": 7}}, now - timedelta(days=3)),
        (6, "trade", 1, 1, 2, None, {"org_a_id": 1, "players_to_b": [100], "players_to_a": [],
                                    "player_levels": {"100": 9}}, now - timedelta(days=300)),
    ]
    for r in rows:
        conn.execute(text("INSERT INTO transaction_log VALUES (:i, :t, :ly, :p, :s, :pl, :d, :at, 'alex')"),
                     {"i": r[0], "t": r[1], "ly": r[2], "p": r[3], "s": r[4], "pl": r[5],
                      "d": json.dumps(r[6]), "at": r[7]})
    activity = T.org_activity(conn, 1, 4, now=now)
    assert [(m["kind"], m["name"]) for m in activity["internal_moves"]] == [("promote", "Al Able")]
    (trade,) = activity["mlb_trades"]
    assert (trade["id"], trade["partner_abbrev"]) == (4, "PHI")
    assert [p["name"] for p in trade["received"]] == ["Al Able"]
    assert [p["name"] for p in trade["sent"]] == ["Bo Baker"]


def test_an_unknown_organization_is_refused(conn):
    with pytest.raises(ValueError):
        T.org_page(conn, 99)


# --------------------------------------------------------------------------- #
# The league's payrolls, and a game not yet played
# --------------------------------------------------------------------------- #

def test_the_league_payrolls_rank_every_mlb_club_by_this_season_salary(conn):
    answer = T.league_payrolls(conn)
    # NYM: 1,000,000 + half of 500,000 + the past year's 400,000 is not this season's.
    # PHI: the other half of 500,000. ATL pays nobody and is still ranked.
    assert answer["count"] == 3
    assert [(c["org_abbrev"], c["payroll"], c["rank"]) for c in answer["clubs"]] ==         [("NYM", 1250000.0, 1), ("PHI", 250000.0, 2), ("ATL", 0.0, 3)]
    nym = answer["clubs"][0]["payroll"]
    assert nym == T.org_page(conn, 1)["payroll"]          # the same sum the page shows


def test_clubs_that_pay_the_same_share_a_place(conn):
    conn.execute(text("INSERT INTO contracts VALUES (7, 102, 9, 1, 1, 0)"))
    conn.execute(text("INSERT INTO contractDetails VALUES (70, 7, 1, 250000)"))
    conn.execute(text("INSERT INTO contractTeamShare VALUES (70, 3, 1, 1.0)"))
    ranks = {c["org_abbrev"]: c["rank"] for c in T.league_payrolls(conn)["clubs"]}
    assert ranks == {"NYM": 1, "ATL": 2, "PHI": 2}


def _gamelist(conn):
    conn.execute(text("CREATE TABLE gamelist (id INTEGER PRIMARY KEY, season INTEGER, season_week INTEGER, "
                      "season_subweek TEXT, league_level INTEGER, home_team INTEGER, away_team INTEGER)"))
    # NYM's week 7: a and b against PHI (a played), c at ATL; week 8 day a against PHI.
    conn.execute(text("INSERT INTO gamelist VALUES (201, 1, 7, 'a', 9, 1, 2), (202, 1, 7, 'b', 9, 1, 2), "
                      "(203, 1, 7, 'c', 9, 3, 1), (204, 1, 8, 'a', 9, 2, 1), (205, 1, 7, 'd', 9, 2, 3)"))
    conn.execute(text("INSERT INTO game_results (game_id, season, league_level, game_type, home_team_id, "
                      "away_team_id, home_score, away_score, game_outcome) "
                      "VALUES (201, 1, 9, 'regular', 1, 2, 3, 2, 'HOME_WIN')"))
    return {r["id"]: dict(r) for r in conn.execute(text("SELECT * FROM gamelist")).mappings()}


def test_a_game_counts_the_club_games_still_to_play_before_it(conn):
    games = _gamelist(conn)
    # Game 201 is played, so it is no turn: 202 is NYM's next game.
    assert T.games_before(conn, 1, games[202]) == 0
    assert T.games_before(conn, 1, games[203]) == 1
    assert T.games_before(conn, 1, games[204]) == 2
    # Each club counts its own games: PHI has 202 and its week 7 day d home game
    # against ATL (205) before 204; ATL has none before 203.
    assert T.games_before(conn, 2, games[204]) == 2
    assert T.games_before(conn, 3, games[203]) == 0


def test_the_probable_starter_is_the_turn_a_game_falls_on():
    rotation = {"starter_id": 50,
                "candidates": [{"player_id": 50, "slot": 3}, {"player_id": 51, "slot": 4},
                               {"player_id": 52, "slot": 1}, {"player_id": 60, "slot": None}]}
    assert T.probable_starter(rotation, 0) == (50, "next")
    assert T.probable_starter(rotation, 1) == (51, "rotation")
    assert T.probable_starter(rotation, 3) == (50, "rotation")          # wraps round
    # A tired starter today: the engine's own choice for the next game only.
    tired = {**rotation, "starter_id": 60}
    assert T.probable_starter(tired, 0) == (60, "next")
    assert T.probable_starter(tired, 1) == (51, "rotation")
    # No set rotation: the engine chooses on the day, so today's choice stands in.
    assert T.probable_starter({"starter_id": 70, "candidates": [{"player_id": 70}]}, 2) == (70, "unset")


def test_a_preview_sets_each_lineup_against_the_other_side_starter(conn, monkeypatch):
    from services import game_payload, rotation
    games = _gamelist(conn)
    conn.execute(text("INSERT INTO simbbPlayers VALUES (110, 'Lefty', 'Lou', 'Pitcher'), "
                      "(111, 'Righty', 'Ray', 'Pitcher'), (112, 'Rex', 'Roe', 'Pitcher')"))
    turns = {1: [{"player_id": 110, "slot": 1}], 2: [{"player_id": 111, "slot": 2},
                                                      {"player_id": 112, "slot": 3}]}
    monkeypatch.setattr(rotation, "pick_starting_pitcher", lambda _c, team, _ly: {
        "starter_id": turns[team][0]["player_id"], "candidates": turns[team]})
    monkeypatch.setattr(rotation, "get_rotation_pitcher_ids", lambda _c, team: set())
    monkeypatch.setattr(game_payload, "_resolve_league_year_id_for_game", lambda _c, _g: 1)
    monkeypatch.setattr(game_payload, "_get_level_rules_for_league", lambda _c, _l: {"dh": True})
    monkeypatch.setattr(game_payload, "_get_pitch_hands_bulk",
                        lambda _c, ids: {110: "L", 111: "R", 112: "R"})
    seen = {}

    def build(**kw):
        seen[kw["team_id"]] = (kw["starter_id"], kw["vs_hand"])
        hitters = [100, 102] if kw["team_id"] == 1 else [101]
        return {"starting_pitcher_id": kw["starter_id"], "lineup": hitters,
                "defense": {"c": hitters[0], "rf": None}}
    monkeypatch.setattr(game_payload, "build_team_game_side", build)

    preview = T.game_preview(conn, 204)        # PHI home to NYM, week 8
    assert preview["played"] is False
    # NYM has 202 and 203 to play first: one-man rotation, so 110 again.
    # PHI has 202 and 205 first, so its two-man rotation comes back round to 111.
    assert seen == {1: (110, "R"), 2: (111, "L")}
    away, home = preview["away"], preview["home"]
    assert away["starting_pitcher"] == {"player_id": 110, "name": "Lefty Lou", "ptype": "Pitcher", "throws": "L"}
    assert (away["basis"], away["games_before"], away["vs_hand"]) == ("rotation", 2, "R")
    assert [(p["name"], p["order"], p["position"]) for p in away["lineup"]] ==         [("Al Able", 1, "C"), ("Cy Cole", 2, None)]
    assert home["starting_pitcher"]["name"] == "Righty Ray" and home["games_before"] == 2
    # Game 202, PHI's next: whoever the engine would start today.
    assert T.game_preview(conn, 202)["away"]["basis"] == "next"
    # A played game has its box score instead.
    assert T.game_preview(conn, 201) == {"game_id": 201, "season_week": 7, "season_subweek": "a",
                                         "played": True, "home": None, "away": None}
    with pytest.raises(ValueError):
        T.game_preview(conn, 999)
