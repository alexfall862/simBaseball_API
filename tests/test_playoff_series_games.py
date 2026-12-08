"""Playoff series and their games (services/playoffs.py): which games belong
to which series, for the bracket and its skeleton."""
import pytest
from sqlalchemy import create_engine, text

from services import playoffs as P


@pytest.fixture()
def conn():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        for ddl in (
            "CREATE TABLE seasons (id INTEGER PRIMARY KEY, year INTEGER)",
            "CREATE TABLE league_years (id INTEGER PRIMARY KEY, league_year INTEGER)",
            "CREATE TABLE gamelist (id INTEGER PRIMARY KEY, season INTEGER, season_week INTEGER, "
            "season_subweek TEXT, league_level INTEGER, home_team INTEGER, away_team INTEGER, "
            "game_type TEXT)",
            "CREATE TABLE game_results (game_id INTEGER PRIMARY KEY, home_score INTEGER, "
            "away_score INTEGER, winning_team_id INTEGER, game_outcome TEXT)",
        ):
            c.execute(text(ddl))
        c.execute(text("INSERT INTO seasons VALUES (1, 2026)"))
        c.execute(text("INSERT INTO league_years VALUES (1, 2026)"))
        # 10 v 20 meets twice (a double-elimination rematch from week 51);
        # 30 v 40 once. A regular-season game between 10 and 20 is not a playoff game.
        c.execute(text(
            "INSERT INTO gamelist VALUES "
            "(1, 1, 50, 'a', 3, 10, 20, 'playoff'), (2, 1, 50, 'b', 3, 20, 10, 'playoff'), "
            "(3, 1, 50, 'a', 3, 30, 40, 'playoff'), (4, 1, 51, 'c', 3, 10, 20, 'playoff'), "
            "(5, 1, 20, 'a', 3, 10, 20, 'regular'), (6, 1, 50, 'a', 9, 10, 20, 'playoff')"))
        c.execute(text("INSERT INTO game_results VALUES (1, 4, 2, 10, 'HOME_WIN'), "
                       "(2, 6, 1, 20, 'HOME_WIN'), (3, 0, 3, 40, 'AWAY_WIN')"))
    with engine.begin() as c:
        yield c


SERIES = [
    {"id": 100, "team_a_id": 10, "team_b_id": 20, "start_week": 50},
    {"id": 101, "team_a_id": 40, "team_b_id": 30, "start_week": 50},
    {"id": 102, "team_a_id": 20, "team_b_id": 10, "start_week": 51},
]


def test_each_series_lists_its_games_played_or_not(conn):
    games = P._series_game_list(conn, 1, 3, SERIES)
    first = games[100]
    assert [(g["game_id"], g["game_number"], g["played"]) for g in first] == [(1, 1, True), (2, 2, True)]
    assert (first[1]["home_team_id"], first[1]["home_score"], first[1]["away_score"],
            first[1]["winning_team_id"]) == (20, 6, 1, 20)
    # The rematch from week 51 is the later series' first game, not yet played.
    (rematch,) = games[102]
    assert (rematch["game_id"], rematch["game_number"], rematch["played"],
            rematch["home_score"], rematch["season_subweek"]) == (4, 1, False, None, "c")
    assert [g["game_id"] for g in games[101]] == [3]


def test_the_skeleton_scores_are_unchanged_and_from_team_a(conn):
    scores = P._load_series_games(conn, 1, 3, SERIES)
    assert scores[100] == [{"a": 4, "b": 2, "win_a": True, "win_b": False},
                           {"a": 1, "b": 6, "win_a": False, "win_b": True}]
    # Team a of series 101 is the away side: its 3 runs come first.
    assert scores[101] == [{"a": 3, "b": 0, "win_a": True, "win_b": False}]
    assert 102 not in scores                     # played games only
