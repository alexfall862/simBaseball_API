"""
Game context for the game page (2026-12-08): each club's record and place
in its division as of one game, the series it belongs to, and the games
either side of it. Worked out from results; no database needed here.
"""
from services.game_context import build_context, games_back

TEAMS = {
    1: {"abbrev": "NYM", "conference": "NL", "division": "East"},
    2: {"abbrev": "ATL", "conference": "NL", "division": "East"},
    3: {"abbrev": "PHI", "conference": "NL", "division": "East"},
    4: {"abbrev": "BOS", "conference": "AL", "division": "East"},
}


def result(game_id, week, sub, home, away, home_score, away_score, game_type="regular"):
    home_won = home_score > away_score
    return {
        "game_id": game_id, "season": 1, "league_level": 9,
        "season_week": week, "season_subweek": sub,
        "home_team_id": home, "away_team_id": away,
        "home_score": home_score, "away_score": away_score,
        "winning_team_id": home if home_won else away,
        "game_outcome": "HOME_WIN" if home_won else "AWAY_WIN",
        "game_type": game_type,
    }


# NYM host ATL for three (NYM win 2), then visit PHI, then host BOS.
SEASON = [
    result(1, 1, "a", 1, 2, 5, 3),
    result(2, 1, "b", 1, 2, 2, 4),
    result(3, 1, "c", 1, 2, 6, 1),
    result(4, 1, "a", 3, 4, 3, 2),      # PHI beat BOS the same day
    result(5, 2, "a", 3, 1, 1, 7),      # NYM win at PHI
    result(6, 3, "a", 1, 4, 0, 2),      # NYM lose to BOS
]


def context(game_id):
    return build_context(next(g for g in SEASON if g["game_id"] == game_id), SEASON, TEAMS)


def test_games_back():
    assert games_back({"wins": 10, "losses": 5}, {"wins": 8, "losses": 7}) == 2.0
    assert games_back({"wins": 10, "losses": 5}, {"wins": 9, "losses": 5}) == 0.5
    assert games_back({"wins": 10, "losses": 5}, {"wins": 10, "losses": 5}) == 0.0


def test_records_are_as_of_the_game_not_the_end_of_the_season():
    after_two = context(2)
    assert after_two["home"]["record"] == {"wins": 1, "losses": 1}
    assert after_two["home"]["record_before"] == {"wins": 1, "losses": 0}
    assert after_two["away"]["record"] == {"wins": 1, "losses": 1}
    final = context(6)
    assert final["home"]["record"] == {"wins": 3, "losses": 2}


def test_streak_and_home_away_split():
    ctx = context(5)                     # NYM are the away club here
    nym = ctx["away"]
    assert nym["record"] == {"wins": 3, "losses": 1}
    assert nym["streak"] == "W2"
    assert nym["home_record"] == {"wins": 2, "losses": 1}
    assert nym["away_record"] == {"wins": 1, "losses": 0}
    assert nym["last"] == {"wins": 3, "losses": 1, "games": 4}
    assert context(6)["home"]["streak"] == "L1"


def test_division_place_as_of_the_game():
    ctx = context(3)                     # after the series: NYM 2-1, ATL 1-2, PHI 1-0
    nym, atl = ctx["home"]["standing"], ctx["away"]["standing"]
    assert (nym["conference"], nym["division"], nym["teams"]) == ("NL", "East", 3)
    assert nym["rank"] == 2 and nym["leader_abbrev"] == "PHI"
    assert nym["games_back"] == 0.0      # PHI 1-0 and NYM 2-1 are level
    assert atl["rank"] == 3 and atl["games_back"] == 1.0
    assert ctx["same_division"] is True
    later = context(5)["away"]["standing"]
    assert later["rank"] == 1 and later["games_back"] == 0.0


def test_clubs_in_different_divisions():
    ctx = context(6)
    assert ctx["same_division"] is False and ctx["same_conference"] is False
    assert ctx["away"]["standing"]["division"] == "East"
    assert ctx["away"]["standing"]["conference"] == "AL"


def test_the_series_and_where_this_game_falls_in_it():
    second = context(2)["series"]
    assert (second["game_number"], second["games"]) == (2, 3)
    assert (second["home_wins"], second["away_wins"]) == (1, 1)   # as it stood after game 2
    assert second["game_ids"] == [1, 2, 3]
    last = context(3)["series"]
    assert (last["game_number"], last["home_wins"], last["away_wins"]) == (3, 2, 1)
    single = context(5)["series"]
    assert (single["game_number"], single["games"]) == (1, 1)


def test_season_series_between_the_two_clubs():
    assert context(3)["season_series"] == {"games": 3, "home_wins": 2, "away_wins": 1}
    assert context(1)["season_series"] == {"games": 1, "home_wins": 1, "away_wins": 0}


def test_previous_and_next_game_for_each_club():
    ctx = context(5)                     # PHI v NYM
    nym = ctx["away"]
    assert nym["previous_game"]["game_id"] == 3
    assert nym["previous_game"]["opponent_abbrev"] == "ATL" and nym["previous_game"]["won"] is True
    assert (nym["previous_game"]["score"], nym["previous_game"]["opponent_score"]) == (6, 1)
    assert nym["next_game"]["game_id"] == 6 and nym["next_game"]["home"] is True
    phi = ctx["home"]
    assert phi["previous_game"]["game_id"] == 4 and phi["next_game"] is None
    assert context(1)["home"]["previous_game"] is None


def test_a_playoff_game_does_not_count_in_the_record():
    season = SEASON + [result(7, 30, "a", 1, 2, 9, 0, game_type="playoff")]
    ctx = build_context(season[-1], season, TEAMS)
    assert ctx["game_type"] == "playoff"
    assert ctx["home"]["record"] == {"wins": 3, "losses": 2}
    assert ctx["home"]["record_before"] == {"wins": 3, "losses": 2}
    assert ctx["home"]["previous_game"]["game_id"] == 6
