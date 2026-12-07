"""The schedule's per-team weekly summary (services/schedule_generator.py),
run against an in-memory database: the SQL is plain enough for SQLite."""
import pytest
from sqlalchemy import MetaData, create_engine, text

from services.schedule_generator import schedule_summary, seasons_with_games, summary_row


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE seasons (id INTEGER PRIMARY KEY, year INTEGER)"))
        conn.execute(text("CREATE TABLE teams (id INTEGER PRIMARY KEY, conference TEXT)"))
        conn.execute(text(
            "CREATE TABLE gamelist (id INTEGER PRIMARY KEY, away_team INTEGER, home_team INTEGER, "
            "season_week INTEGER, season_subweek TEXT, league_level INTEGER, season INTEGER, "
            "game_type TEXT DEFAULT 'regular')"))
        conn.execute(text(
            "CREATE TABLE game_results (game_id INTEGER PRIMARY KEY, home_score INTEGER, "
            "away_score INTEGER, winning_team_id INTEGER, game_outcome TEXT)"))
        conn.execute(text("INSERT INTO seasons VALUES (1, 2026), (2, 2027)"))
        conn.execute(text("INSERT INTO teams VALUES (1, 'AL'), (2, 'AL'), (3, 'NL')"))
        games = [
            # id, away, home, week, day, level, season, type
            (1, 2, 1, 1, "a", 9, 1, "regular"),   # 1 beats 2 at home, 5-3
            (2, 2, 1, 1, "b", 9, 1, "regular"),   # 2 wins at 1, 4-0
            (3, 1, 3, 1, "c", 9, 1, "regular"),   # cancelled
            (4, 1, 3, 2, "a", 9, 1, "regular"),   # tie 2-2
            (5, 3, 1, 2, "b", 9, 1, "regular"),   # not played
            (6, 3, 1, 53, "a", 9, 1, "playoff"),  # 1 beats 3, 1-0
            (7, 2, 1, 1, "a", 8, 1, "regular"),   # another level
            (8, 2, 1, 1, "a", 9, 2, "regular"),   # another season
        ]
        for g in games:
            conn.execute(text("INSERT INTO gamelist VALUES (:a,:b,:c,:d,:e,:f,:g,:h)"),
                         dict(zip("abcdefgh", g)))
        results = [(1, 5, 3, 1, "HOME_WIN"), (2, 0, 4, 2, "AWAY_WIN"), (3, 0, 0, None, "CANCELLED"),
                   (4, 2, 2, None, "TIE"), (6, 1, 0, 1, "HOME_WIN")]
        for r in results:
            conn.execute(text("INSERT INTO game_results VALUES (:a,:b,:c,:d,:e)"),
                         dict(zip("abcde", r)))
    meta = MetaData()
    meta.reflect(engine)
    with engine.connect() as conn:
        yield conn, {"seasons": meta.tables["seasons"]}


def by_key(result):
    return {(r["team_id"], r["week"], r["game_type"]): r for r in result["rows"]}


def test_a_week_counts_wins_losses_home_and_runs(db):
    conn, tables = db
    rows = by_key(schedule_summary(conn, tables, 2026, 9))
    one = rows[(1, 1, "regular")]
    assert (one["games"], one["wins"], one["losses"], one["ties"]) == (3, 1, 1, 0)
    assert (one["home_wins"], one["home_losses"]) == (1, 1)
    assert (one["runs_for"], one["runs_against"]) == (5, 7)   # the cancelled game adds nothing
    two = rows[(2, 1, "regular")]
    assert (two["wins"], two["losses"], two["home_wins"], two["home_losses"]) == (1, 1, 0, 0)
    assert (two["runs_for"], two["runs_against"]) == (7, 5)


def test_ties_unplayed_games_and_the_postseason_stay_apart(db):
    conn, tables = db
    rows = by_key(schedule_summary(conn, tables, 2026, 9))
    week_two = rows[(1, 2, "regular")]
    assert (week_two["games"], week_two["wins"], week_two["losses"], week_two["ties"]) == (2, 0, 0, 1)
    assert rows[(1, 53, "playoff")]["wins"] == 1
    assert rows[(3, 1, "regular")]["games"] == 1 and rows[(3, 1, "regular")]["losses"] == 0


def test_weeks_seasons_and_filters(db):
    conn, tables = db
    result = schedule_summary(conn, tables, 2026, 9, week_start=2, week_end=2, conference="NL")
    assert result["weeks"] == [1, 2, 53]
    assert seasons_with_games(conn, 9) == [2026, 2027] and seasons_with_games(conn, 8) == [2026]
    assert seasons_with_games(conn) == [2026, 2027]
    assert {(r["team_id"], r["week"]) for r in result["rows"]} == {(3, 2)}
    only = schedule_summary(conn, tables, 2026, 9, team_id=2)
    assert {r["team_id"] for r in only["rows"]} == {2}


def test_an_unknown_season_is_refused(db):
    conn, tables = db
    with pytest.raises(ValueError):
        schedule_summary(conn, tables, 1999, 9)


def test_summary_row_fills_missing_numbers():
    assert summary_row({"team_id": 4, "season_week": 7, "game_type": None, "wins": None}) == {
        "team_id": 4, "week": 7, "game_type": "regular", "games": 0, "wins": 0, "losses": 0,
        "ties": 0, "home_wins": 0, "home_losses": 0, "runs_for": 0, "runs_against": 0}
