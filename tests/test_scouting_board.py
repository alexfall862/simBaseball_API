"""
The pro scouting board (2026-12-07): every pro player as one club's scouts
see him, sorted by what that club is shown and never by the true value.

These checks cover ordering, filtering, stat lines and the league context,
none of which need a database.
"""
import pytest

from services.scouting_board import (
    batting_line, default_descending, filter_board, pitching_line, shown_number,
    sort_board, sort_value, summarize_context, valid_sort,
)


def player(pid, last, **over):
    base = {
        "player_id": pid, "level": 9, "org_abbrev": "NYM", "displayovr": 50,
        "bio": {"firstname": "A", "lastname": last, "age": 25, "ptype": "Position"},
        "ratings": {}, "potentials": {}, "listed_position": "SS",
        "scouted": {"ratings": False, "potentials": False},
        "contract": {"salary": 1_000_000, "years_remaining": 2},
        "batting": None, "pitching": None,
    }
    base.update(over)
    return base


def names(players):
    return [p["bio"]["lastname"] for p in players]


def test_a_number_and_a_letter_grade_order_on_one_scale():
    assert shown_number(60) == 60
    assert shown_number("A+") == 80 and shown_number("F") == 20
    assert shown_number("C") < shown_number("C+") < shown_number("B-")
    assert shown_number("?") is None and shown_number(None) is None


def test_sorting_uses_what_the_club_is_shown():
    # Estimates as shown: the board never sees anything else.
    board = [player(1, "Low", ratings={"contact_display": 40}),
             player(2, "High", ratings={"contact_display": 70}),
             player(3, "Mid", ratings={"contact_display": "B-"})]   # 55 on the same span
    assert names(sort_board(board, "contact_display")) == ["High", "Mid", "Low"]
    assert names(sort_board(board, "contact_display", "asc")) == ["Low", "Mid", "High"]


def test_a_player_with_no_value_goes_last_either_way():
    board = [player(1, "Hidden", ratings={"sp_rating": None}),
             player(2, "Ace", ratings={"sp_rating": 70}),
             player(3, "Swingman", ratings={"sp_rating": 45})]
    assert names(sort_board(board, "sp_rating")) == ["Ace", "Swingman", "Hidden"]
    assert names(sort_board(board, "sp_rating", "asc")) == ["Swingman", "Ace", "Hidden"]


def test_unknown_potential_sinks():
    board = [player(1, "Unknown", potentials={"power_pot": "?"}),
             player(2, "Star", potentials={"power_pot": "A"}),
             player(3, "Fringe", potentials={"power_pot": "D"})]
    assert names(sort_board(board, "power_pot")) == ["Star", "Fringe", "Unknown"]


def test_ties_fall_back_to_name():
    board = [player(1, "Zed", displayovr=60), player(2, "Abel", displayovr=60)]
    assert names(sort_board(board, "ovr")) == ["Abel", "Zed"]


def test_default_direction_is_best_first():
    assert default_descending("ovr") and default_descending("bat:avg")
    assert not default_descending("name") and not default_descending("age")
    assert not default_descending("pit:era") and default_descending("pit:k9")
    board = [player(1, "Bad", pitching={"era": 5.5}), player(2, "Good", pitching={"era": 2.1})]
    assert names(sort_board(board, "pit:era")) == ["Good", "Bad"]


def test_only_known_sort_keys_are_accepted():
    for good in ("name", "ovr", "salary", "contact_display", "sp_rating", "power_pot",
                 "pitch1_ovr", "bat:ops", "pit:whip"):
        assert valid_sort(good), good
    for bad in ("contact_base", "bat:nonsense", "pit:avg", "p.id; DROP TABLE", "", "ovr desc"):
        assert not valid_sort(bad), bad


def test_stats_sort_reads_the_season_line():
    board = [player(1, "Slugger", batting={"hr": 40}), player(2, "Slap", batting={"hr": 3}),
             player(3, "Pitcher", batting=None)]
    assert names(sort_board(board, "bat:hr")) == ["Slugger", "Slap", "Pitcher"]
    assert sort_value(board[2], "bat:hr") is None


def test_filters():
    board = [
        player(1, "Smith", listed_position="SS"),
        player(2, "Jones", listed_position="CF",
               bio={"firstname": "Bo", "lastname": "Jones", "age": 31, "ptype": "Position"}),
        player(3, "Lee", scouted={"ratings": True, "potentials": False}),
    ]
    assert names(filter_board(board, search="bo jo")) == ["Jones"]
    assert names(filter_board(board, position="CF")) == ["Jones"]
    assert names(filter_board(board, max_age=30)) == ["Smith", "Lee"]
    assert names(filter_board(board, min_age=30)) == ["Jones"]
    assert names(filter_board(board, status="scouted")) == ["Lee"]
    assert names(filter_board(board, status="unscouted")) == ["Smith", "Jones"]
    assert names(filter_board(board, status="watchlist", watchlist={1, 3})) == ["Smith", "Lee"]
    assert filter_board(board, status="watchlist") == []


def test_batting_line():
    line = batting_line({"games": 150, "plate_appearances": 600, "at_bats": 500, "hits": 150,
                         "doubles_hit": 30, "triples": 5, "home_runs": 25, "rbi": 90,
                         "walks": 80, "strikeouts": 100, "stolen_bases": 12, "hbp": 10,
                         "sacrifice_flies": 10})
    assert line["avg"] == 0.300
    assert line["obp"] == 0.400            # (150 + 80 + 10) / (500 + 80 + 10 + 10)
    assert line["slg"] == 0.530            # (150 + 30 + 10 + 75) / 500
    assert line["ops"] == 0.930
    assert (line["hr"], line["sb"], line["pa"]) == (25, 12, 600)


def test_a_batter_with_no_at_bats_has_no_rates():
    line = batting_line({"games": 2, "plate_appearances": 0, "at_bats": 0})
    assert line["avg"] is None and line["ops"] is None


def test_pitching_line():
    line = pitching_line({"games": 30, "games_started": 30, "wins": 12, "saves": 0,
                          "innings_pitched_outs": 542, "hits_allowed": 150, "earned_runs": 60,
                          "walks": 50, "strikeouts": 200, "home_runs_allowed": 20})
    assert line["ip"] == 180.2             # 542 outs: 180 innings and two outs
    assert line["era"] == pytest.approx(2.99, abs=0.01)
    assert line["whip"] == pytest.approx(1.11, abs=0.01)
    assert line["k9"] == pytest.approx(9.96, abs=0.01)
    assert pitching_line({"innings_pitched_outs": 0})["era"] is None


def test_league_context_averages_what_is_shown_by_position():
    board = [
        player(1, "A", listed_position="SS", displayovr=60, ratings={"contact_display": 60},
               batting_raw={"at_bats": 100, "hits": 30, "plate_appearances": 110}),
        player(2, "B", listed_position="SS", displayovr=40, ratings={"contact_display": 40},
               bio={"firstname": "B", "lastname": "B", "age": 29, "ptype": "Position"},
               batting_raw={"at_bats": 100, "hits": 20, "plate_appearances": 105}),
        player(3, "C", listed_position="SP", displayovr=55,
               bio={"firstname": "C", "lastname": "C", "age": 27, "ptype": "Pitcher"},
               ratings={"pthrowpower_display": 65},
               pitching_raw={"innings_pitched_outs": 300, "earned_runs": 40}),
    ]
    rows = {r["position"]: r for r in summarize_context(board)}
    assert [r["position"] for r in summarize_context(board)] == ["SS", "SP"]
    ss = rows["SS"]
    assert (ss["players"], ss["avg_age"], ss["avg_ovr"]) == (2, 27.0, 50.0)
    assert ss["ratings"]["contact_display"] == 50.0
    assert ss["batting"]["avg"] == 0.250 and ss["batting"]["players"] == 2
    assert ss["pitching"] is None
    sp = rows["SP"]
    assert sp["ptype"] == "Pitcher" and sp["ratings"]["pthrowpower_display"] == 65.0
    assert sp["pitching"]["era"] == 3.6 and sp["batting"] is None
