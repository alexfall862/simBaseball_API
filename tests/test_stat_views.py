"""The Statistics page's views (services/stat_views.py): months, lines,
percentiles and rankings as pure functions, and the splits, qualifying and
single-game queries against an in-memory database."""
import pytest
from sqlalchemy import create_engine, text

from services import stat_views as V


# --------------------------------------------------------------------------- #
# Pure
# --------------------------------------------------------------------------- #

def test_months_are_four_four_five_then_the_postseason():
    assert [V.month_of_week(w) for w in (1, 4, 5, 8, 9, 13, 14, 52, 53, 57)] == \
        [1, 1, 2, 2, 3, 3, 4, 12, 13, 13]
    assert V.month_weeks(1) == (1, 4) and V.month_weeks(3) == (9, 13)
    assert V.month_weeks(12) == (48, 52) and V.month_weeks(13)[0] == 53
    assert V.month_label(13) == "Postseason" and V.month_label(2) == "Month 2"


def test_weeks_add_up_into_months_in_order():
    rows = [{"week": 5, "ab": 10, "h": 3}, {"week": 1, "ab": 4, "h": None},
            {"week": 4, "ab": 6, "h": 2}, {"week": 54, "ab": 2, "h": 1}]
    assert V.sum_weeks_into_months(rows) == [
        (1, {"ab": 10, "h": 2}), (2, {"ab": 10, "h": 3}), (13, {"ab": 2, "h": 1})]
    assert V.sum_weeks_into_months([]) == []


def test_a_batting_line_works_out_its_rates():
    line = V.bat_line({"g": 3, "ab": 10, "h": 4, "d2": 1, "d3": 0, "hr": 1, "bb": 2,
                       "hbp": 0, "so": 3, "rbi": 5, "r": 2, "sb": 1})
    assert (line["pa"], line["tb"]) == (12, 8)
    assert (line["avg"], line["obp"], line["slg"], line["ops"]) == ("0.400", "0.500", "0.800", "1.300")
    assert (line["iso"], line["bb_pct"], line["k_pct"]) == ("0.400", "0.167", "0.250")
    assert V.bat_line({})["avg"] == "0.000"


def test_a_pitching_line_works_out_its_rates():
    line = V.pit_line({"g": 2, "gs": 2, "ipo": 40, "er": 4, "bb": 3, "ha": 9, "so": 15, "hra": 1})
    assert line["ip"] == "13.1"
    assert (line["era"], line["whip"], line["k9"], line["k_bb"]) == ("2.70", "0.90", "10.1", "5.00")
    assert V.pit_line({})["era"] == "0.00"


def test_percentile_and_rank_respect_lower_is_better():
    pool = [1.0, 2.0, 3.0, 4.0]
    assert V.percentile(pool, 3.0) == 75.0 and V.rank_in(pool, 3.0) == 2
    assert V.percentile(pool, 2.0, lower_is_better=True) == 75.0
    assert V.rank_in(pool, 2.0, lower_is_better=True) == 2
    assert V.percentile([], 5.0) == 0.0


def test_a_club_is_measured_against_the_pool_of_regulars():
    players = [
        {"player_id": 1, "team_id": 7, "pa": 300, "ops": ".900"},
        {"player_id": 2, "team_id": 7, "pa": 20, "ops": "1.200"},   # too few to be in the pool
        {"player_id": 3, "team_id": 8, "pa": 310, "ops": ".700"},
        {"player_id": 4, "team_id": 8, "pa": 290, "ops": ".950"},
        {"player_id": 5, "team_id": 7, "pa": 0, "ops": ".000"},     # did not bat
    ]
    result = V.measure(players, (("ops", False),), "pa", 100, 7)
    assert result["pool"] == 3
    assert [p["player_id"] for p in result["players"]] == [1, 2]
    regular, cameo = result["players"]
    assert regular["in_pool"] and regular["ranks"]["ops"] == 2
    assert regular["percentiles"]["ops"] == pytest.approx(66.7)
    assert not cameo["in_pool"] and cameo["ranks"]["ops"] == 1


def test_rankings_merge_into_one_row_a_team_in_power_order():
    elo = [{"team_id": 1, "team_abbrev": "AAA", "wins": 5, "losses": 1, "elo": 1550.0, "rank": 1, "trend": 12.0},
           {"team_id": 2, "team_abbrev": "BBB", "wins": 1, "losses": 5, "elo": 1450.0, "rank": 2, "trend": -12.0}]
    rpi = [{"team_id": 2, "rpi": 0.52, "rank": 1, "sos": 0.6}, {"team_id": 1, "rpi": 0.5, "rank": 2, "sos": 0.4}]
    pyth = [{"team_id": 1, "runs_scored": 30, "runs_allowed": 10, "run_diff": 20, "pyth_pct": 0.8,
             "expected_wins": 4.8, "expected_losses": 1.2, "luck": 0.2, "rank": 1}]
    power = [{"team_id": 2, "composite_score": 61.0, "rank": 1, "components": {"recent": {"raw": 0.75}}},
             {"team_id": 1, "composite_score": 58.0, "rank": 2, "components": {}}]
    teams = V.merge_rankings(elo, rpi, pyth, power)
    assert [t["team_id"] for t in teams] == [2, 1]
    assert teams[0]["rpi_rank"] == 1 and teams[0]["recent_pct"] == 0.75 and teams[0]["elo_rank"] == 2
    assert teams[1]["luck"] == 0.2 and teams[1]["power"] == 58.0


def test_public_power_leaves_roster_ratings_out():
    import inspect
    from services import rankings
    source = inspect.getsource(V.public_rankings)
    assert "include_roster=False" in source
    assert "include_roster" in inspect.signature(rankings.compute_power_rankings).parameters


# --------------------------------------------------------------------------- #
# Against a database
# --------------------------------------------------------------------------- #

@pytest.fixture()
def conn():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        for ddl in (
            "CREATE TABLE league_years (id INTEGER PRIMARY KEY, league_year INTEGER)",
            "CREATE TABLE seasons (id INTEGER PRIMARY KEY, year INTEGER)",
            "CREATE TABLE teams (id INTEGER PRIMARY KEY, team_abbrev TEXT, team_level INTEGER)",
            "CREATE TABLE simbbPlayers (id INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT)",
            "CREATE TABLE gamelist (id INTEGER PRIMARY KEY, away_team INTEGER, home_team INTEGER, "
            "season_week INTEGER, season_subweek TEXT, league_level INTEGER, season INTEGER, game_type TEXT)",
            "CREATE TABLE game_results (game_id INTEGER PRIMARY KEY, season INTEGER, league_level INTEGER, "
            "season_week INTEGER, season_subweek TEXT, game_type TEXT, home_team_id INTEGER, "
            "away_team_id INTEGER, home_score INTEGER, away_score INTEGER, game_outcome TEXT)",
            "CREATE TABLE game_batting_lines (game_id INTEGER, player_id INTEGER, team_id INTEGER, "
            "league_year_id INTEGER, at_bats INTEGER DEFAULT 0, runs INTEGER DEFAULT 0, hits INTEGER DEFAULT 0, "
            "doubles_hit INTEGER DEFAULT 0, triples INTEGER DEFAULT 0, home_runs INTEGER DEFAULT 0, "
            "rbi INTEGER DEFAULT 0, walks INTEGER DEFAULT 0, strikeouts INTEGER DEFAULT 0, "
            "stolen_bases INTEGER DEFAULT 0, caught_stealing INTEGER DEFAULT 0, hbp INTEGER DEFAULT 0)",
            "CREATE TABLE game_pitching_lines (game_id INTEGER, player_id INTEGER, team_id INTEGER, "
            "league_year_id INTEGER, games_started INTEGER DEFAULT 0, win INTEGER DEFAULT 0, "
            "loss INTEGER DEFAULT 0, save_recorded INTEGER DEFAULT 0, innings_pitched_outs INTEGER DEFAULT 0, "
            "hits_allowed INTEGER DEFAULT 0, runs_allowed INTEGER DEFAULT 0, earned_runs INTEGER DEFAULT 0, "
            "walks INTEGER DEFAULT 0, strikeouts INTEGER DEFAULT 0, home_runs_allowed INTEGER DEFAULT 0)",
        ):
            c.execute(text(ddl))
        c.execute(text("INSERT INTO league_years VALUES (4, 2026)"))
        c.execute(text("INSERT INTO seasons VALUES (2, 2026)"))
        c.execute(text("INSERT INTO teams VALUES (1,'AAA',9), (2,'BBB',9), (3,'CCC',9)"))
        c.execute(text("INSERT INTO simbbPlayers VALUES (10,'Al','Able'), (11,'Bo','Baker'), (20,'Cy','Cole')"))
        # id, away, home, week, day, type
        games = [(1, 2, 1, 1, "a", "regular"), (2, 2, 1, 2, "a", "regular"), (3, 1, 3, 5, "a", "regular"),
                 (4, 3, 1, 53, "a", "playoff")]
        for gid, away, home, week, day, kind in games:
            c.execute(text("INSERT INTO gamelist VALUES (:i,:a,:h,:w,:d,9,2,:k)"),
                      {"i": gid, "a": away, "h": home, "w": week, "d": day, "k": kind})
        results = [(1, 1, 2, 5, 3, 1, "a", "regular"), (2, 1, 2, 0, 4, 2, "a", "regular"),
                   (3, 3, 1, 2, 9, 5, "a", "regular"), (4, 1, 3, 1, 0, 53, "a", "playoff")]
        for gid, home, away, hs, as_, week, day, kind in results:
            c.execute(text("INSERT INTO game_results VALUES (:g,2,9,:w,:d,:k,:h,:a,:hs,:as,:o)"),
                      {"g": gid, "w": week, "d": day, "k": kind, "h": home, "a": away, "hs": hs,
                       "as": as_, "o": "HOME_WIN" if hs > as_ else "AWAY_WIN"})
        # game, player, team, ab, h, hr, rbi, bb, so
        batting = [(1, 10, 1, 4, 2, 1, 3, 0, 1), (1, 11, 1, 4, 1, 0, 0, 0, 2),
                   (2, 10, 1, 4, 0, 0, 0, 1, 2), (3, 10, 1, 5, 4, 2, 6, 0, 0),
                   (3, 11, 1, 5, 2, 0, 1, 0, 1), (4, 10, 1, 3, 3, 3, 1, 0, 0)]
        for g, p, t, ab, h, hr, rbi, bb, so in batting:
            c.execute(text("INSERT INTO game_batting_lines (game_id, player_id, team_id, league_year_id, "
                           "at_bats, hits, home_runs, rbi, walks, strikeouts) VALUES (:g,:p,:t,4,:ab,:h,:hr,:rbi,:bb,:so)"),
                      {"g": g, "p": p, "t": t, "ab": ab, "h": h, "hr": hr, "rbi": rbi, "bb": bb, "so": so})
        pitching = [(1, 20, 1, 1, 1, 27, 3, 9), (2, 20, 1, 1, 0, 18, 4, 5), (3, 20, 1, 1, 1, 21, 2, 12)]
        for g, p, t, gs, w, outs, er, so in pitching:
            c.execute(text("INSERT INTO game_pitching_lines (game_id, player_id, team_id, league_year_id, "
                           "games_started, win, innings_pitched_outs, earned_runs, strikeouts) "
                           "VALUES (:g,:p,:t,4,:gs,:w,:o,:er,:so)"),
                      {"g": g, "p": p, "t": t, "gs": gs, "w": w, "o": outs, "er": er, "so": so})
    with engine.connect() as c:
        yield c


def test_batting_by_month_is_a_row_a_month(conn):
    result = V.batting_splits(conn, 4, 9, by="month", team_id=1)
    rows = {row["key"]: row for row in result["rows"]}
    assert sorted(rows) == [1, 2]                      # weeks 1-2, then week 5; the playoff game is apart
    assert (rows[1]["g"], rows[1]["ab"], rows[1]["h"], rows[1]["hr"]) == (2, 12, 3, 1)
    assert rows[2]["label"] == "Month 2" and rows[2]["avg"] == "0.600"


def test_batting_by_opponent_and_the_postseason(conn):
    rows = {row["label"]: row for row in V.batting_splits(conn, 4, 9, by="opponent", team_id=1)["rows"]}
    assert sorted(rows) == ["BBB", "CCC"] and rows["CCC"]["rbi"] == 7
    post = V.batting_splits(conn, 4, 9, by="month", team_id=1, game_type="playoff")["rows"]
    assert [(row["key"], row["hr"]) for row in post] == [(13, 3)]


def test_the_players_of_a_month_sort_by_a_rate_and_keep_a_minimum(conn):
    result = V.batting_splits(conn, 4, 9, by="month", slice_value=1, sort="ops")
    assert [row["name"] for row in result["rows"]] == ["Al Able", "Bo Baker"]
    assert result["rows"][0]["pa"] == 9
    assert [row["player_id"] for row in
            V.batting_splits(conn, 4, 9, by="month", slice_value=1, min_pa=5)["rows"]] == [10]
    against = V.batting_splits(conn, 4, 9, by="opponent", slice_value=3, sort="hr")["rows"]
    assert [(row["name"], row["hr"]) for row in against] == [("Al Able", 2), ("Bo Baker", 0)]


def test_pitching_splits(conn):
    months = V.pitching_splits(conn, 4, 9, by="month", team_id=1)["rows"]
    assert [(row["key"], row["ip"], row["era"]) for row in months] == [(1, "15.0", "4.20"), (2, "7.0", "2.57")]
    players = V.pitching_splits(conn, 4, 9, by="opponent", slice_value=2, sort="so")["rows"]
    assert [(row["name"], row["so"], row["w"]) for row in players] == [("Cy Cole", 14, 1)]
    assert V.pitching_splits(conn, 4, 9, by="month", slice_value=1, min_ip=20)["rows"] == []


def test_bad_split_requests_are_refused(conn):
    with pytest.raises(ValueError):
        V.batting_splits(conn, 4, 9, by="handedness")
    with pytest.raises(ValueError):
        V.batting_splits(conn, 4, 9, by="month", slice_value=1, sort="drop table")
    with pytest.raises(ValueError):
        V.batting_splits(conn, 4, 9, game_type="spring")


def test_qualifying_follows_the_games_teams_have_played(conn):
    # Three regular-season games between three teams: two a team.
    assert V.team_games(conn, 4, 9) == pytest.approx(3.0)   # 2 * 3 games / 2 home teams
    q = V.qualifying(conn, 4, 9)
    assert q["min_pa"] == round(3.1 * q["team_games"]) and q["min_ip"] == round(q["team_games"])


def test_single_game_highs(conn):
    highs = {c["key"]: c["rows"] for c in V.game_highs(conn, 4, 9, limit=2)["categories"]}
    assert [(r["name"], r["value"], r["opp_abbrev"]) for r in highs["hits"]] == \
        [("Al Able", 4, "CCC"), ("Al Able", 2, "BBB")]
    assert highs["strikeouts"][0]["value"] == 12 and highs["strikeouts"][0]["game_id"] == 3
    assert (highs["team_runs"][0]["name"], highs["team_runs"][0]["value"], highs["team_runs"][0]["against"]) == ("AAA", 9, 2)
    assert highs["stolen_bases"] == []
    post = {c["key"]: c["rows"] for c in V.game_highs(conn, 4, 9, game_type="playoff")["categories"]}
    assert post["home_runs"][0]["value"] == 3


def test_a_club_against_the_league_from_the_season_tables(conn):
    conn.execute(text(
        "CREATE TABLE player_batting_stats (player_id INTEGER, league_year_id INTEGER, team_id INTEGER, "
        "games INTEGER, at_bats INTEGER, runs INTEGER, hits INTEGER, doubles_hit INTEGER, triples INTEGER, "
        "home_runs INTEGER, rbi INTEGER, walks INTEGER, strikeouts INTEGER, stolen_bases INTEGER, "
        "caught_stealing INTEGER, hbp INTEGER)"))
    conn.execute(text("INSERT INTO simbbPlayers VALUES (30,'Di','Dunn')"))
    for pid, team, ab, hits, hr in ((10, 1, 100, 35, 8), (11, 1, 2, 2, 0), (30, 2, 100, 25, 12)):
        conn.execute(text("INSERT INTO player_batting_stats VALUES (:p,4,:t,30,:ab,10,:h,0,0,:hr,20,0,20,1,0,0)"),
                     {"p": pid, "t": team, "ab": ab, "h": hits, "hr": hr})
    result = V.club_against_league(conn, 4, 9, 1, category="batting")
    assert result["pool"] == 2 and result["pool_minimum"] == round(1.5 * result["team_games"])
    regular, cameo = result["players"]
    assert (regular["name"], regular["ranks"]["avg"], regular["ranks"]["hr"]) == ("Al Able", 1, 2)
    assert not cameo["in_pool"]
    assert result["league"]["ab"] == 202 and result["league"]["avg"] == "0.307"
    with pytest.raises(ValueError):
        V.club_against_league(conn, 4, 9, 1, category="fielding")


def test_league_leaders_need_playing_time_for_rates_only(conn):
    conn.execute(text(
        "CREATE TABLE player_batting_stats (player_id INTEGER, league_year_id INTEGER, team_id INTEGER, "
        "games INTEGER, at_bats INTEGER, runs INTEGER, hits INTEGER, doubles_hit INTEGER, triples INTEGER, "
        "home_runs INTEGER, rbi INTEGER, walks INTEGER, strikeouts INTEGER, stolen_bases INTEGER, "
        "caught_stealing INTEGER, hbp INTEGER)"))
    conn.execute(text(
        "CREATE TABLE player_pitching_stats (player_id INTEGER, league_year_id INTEGER, team_id INTEGER, "
        "games INTEGER, games_started INTEGER, wins INTEGER, losses INTEGER, saves INTEGER, "
        "innings_pitched_outs INTEGER, hits_allowed INTEGER, runs_allowed INTEGER, earned_runs INTEGER, "
        "walks INTEGER, strikeouts INTEGER, home_runs_allowed INTEGER)"))
    for pid, ab, hits, hr in ((10, 100, 35, 8), (11, 2, 2, 3)):
        conn.execute(text("INSERT INTO player_batting_stats VALUES (:p,4,1,30,:ab,10,:h,0,0,:hr,20,0,20,1,0,0)"),
                     {"p": pid, "ab": ab, "h": hits, "hr": hr})
    conn.execute(text("INSERT INTO player_pitching_stats VALUES (20,4,1,3,3,2,1,0,66,20,9,9,5,26,2)"))
    result = V.league_leaders(conn, 4, 9, limit=3)
    by_key = {(c["category"], c["key"]): c["rows"] for c in result["categories"]}
    # Two hits in two at-bats is not a batting title; three home runs still count.
    assert [r["name"] for r in by_key[("batting", "avg")]] == ["Al Able"]
    assert [(r["name"], r["value"]) for r in by_key[("batting", "hr")]] == [("Al Able", 8), ("Bo Baker", 3)]
    assert by_key[("pitching", "era")][0]["value"] == "3.68"
    assert by_key[("pitching", "so")][0]["team_abbrev"] == "AAA"


def test_top_of_orders_lower_is_better_and_breaks_ties_by_playing_time():
    players = [{"player_id": 1, "name": "A", "team_id": 1, "team_abbrev": "X", "era": "3.00", "ipo": 90},
               {"player_id": 2, "name": "B", "team_id": 1, "team_abbrev": "X", "era": "2.00", "ipo": 30},
               {"player_id": 3, "name": "C", "team_id": 1, "team_abbrev": "X", "era": "3.00", "ipo": 120}]
    assert [r["name"] for r in V.top_of(players, "era", True, "ipo", 60, 5)] == ["C", "A"]
