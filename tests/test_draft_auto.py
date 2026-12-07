"""The draft's automation rules (services/draft_auto.py) and what the draft
posts to Discord (services/discord_draft.py): the pure parts."""
from decimal import Decimal

import pytest

from services import draft_auto as A
from services import discord_draft as D
from services.draft import acceptance_probability, compute_bonus_ask


def row(pid, *, pitcher=False, ratings=None, potential=50.0, age=20, source="college",
        rank=None, ready=()):
    return {"player_id": pid, "pitcher": pitcher, "age": age, "source": source,
            "rank": rank if rank is not None else pid, "ratings": dict(ratings or {}),
            "potential": potential, "ready": list(ready)}


def plan(**changes):
    return A.normalize_plan(changes)


# --------------------------------------------------------------------------- #
# Clock and draft days
# --------------------------------------------------------------------------- #

def test_clock_is_five_minutes_then_three_then_ninety_seconds():
    s = A.normalize_settings(None)
    assert [A.clock_seconds(s, r) for r in (1, 2, 3, 4, 20)] == [300, 180, 180, 90, 90]


def test_days_are_rounds_one_two_three_five_six_twenty():
    s = A.normalize_settings(None)
    assert [A.day_of_round(s, r) for r in (1, 2, 3, 5, 6, 20)] == [1, 1, 2, 2, 3, 3]
    assert [r for r in range(1, 21) if A.starts_new_day(s, r)] == [3, 6]


def test_settings_reject_days_with_a_gap():
    with pytest.raises(ValueError):
        A.normalize_settings({"days": [[1, 2], [4, 20]]})


def test_settings_clamp_the_clock():
    s = A.normalize_settings({"clock": {"1": 5}, "clock_default": 99999})
    assert s["clock"]["1"] == A.MIN_CLOCK and s["clock_default"] == A.MAX_CLOCK


# --------------------------------------------------------------------------- #
# Plans
# --------------------------------------------------------------------------- #

def test_plan_rejects_an_unknown_need():
    with pytest.raises(ValueError):
        A.normalize_plan({"targets": [{"group": "QB", "count": 1}]})


def test_plan_drops_needs_of_zero():
    assert plan(targets=[{"group": "SS", "count": 0}])["targets"] == []


def test_score_row_reads_only_what_is_shown():
    shown = {"bio": {"ptype": "Pitcher", "age": 19}, "player_id": 7, "source": "hs", "draft_rank": 12,
             "ratings": {"sp_rating": 55, "rp_rating": "B", "ss_rating": 70},
             "potentials": {"pthrowpower_pot": "A", "pgencontrol_pot": "C", "pitch1_pbrk_pot": "B",
                            "pitch2_pbrk_pot": "?", "contact_pot": "F"}}
    r = A.score_row(shown)
    assert r["pitcher"] and r["ratings"] == {"sp": 55.0, "rp": 60.0}   # no fielding spots for a pitcher
    # His pitching potentials and the pitches he throws; not his bat, not an unknown.
    assert r["potential"] == pytest.approx((75 + 45 + 60) / 3)


def test_a_position_players_potential_ignores_pitching():
    shown = {"bio": {"ptype": "Position", "age": 20}, "player_id": 8, "ratings": {"ss_rating": 60},
             "potentials": {"contact_pot": "A", "power_pot": "B", "pitch1_pbrk_pot": "F", "pgencontrol_pot": "F"}}
    assert A.score_row(shown)["potential"] == pytest.approx((75 + 60) / 2)


def test_reliever_need_ranks_by_relief_rating():
    starter = row(1, pitcher=True, ratings={"sp": 70, "rp": 50})
    reliever = row(2, pitcher=True, ratings={"sp": 45, "rp": 65})
    p = plan(targets=[{"group": "RP", "count": 1}], lean=-2)
    pick = A.choose([starter, reliever], p, [], [], set())
    assert pick == {"player_id": 2, "reason": "plan", "group": "RP"}
    p = plan(targets=[{"group": "SP", "count": 1}], lean=-2)
    assert A.choose([starter, reliever], p, [], [], set())["player_id"] == 1


def test_board_overrides_the_plan_and_skips_taken_players():
    best = row(1, ratings={"ss": 80})
    boarded = row(2, ratings={"lf": 30})
    p = plan(targets=[{"group": "SS", "count": 1}])
    assert A.choose([best, boarded], p, [], [9, 2], {9}) == {"player_id": 2, "reason": "board", "group": None}


def test_filled_needs_fall_through_to_best_available():
    shortstop = row(1, ratings={"ss": 60, "sb": 58})
    catcher = row(2, ratings={"c": 70})
    p = plan(targets=[{"group": "MI", "count": 1}])
    drafted = [row(9, ratings={"sb": 55})]
    assert A.needs_filled(drafted, p["targets"]) == [1]
    assert A.choose([shortstop, catcher], p, drafted, [], {9}) == {"player_id": 2, "reason": "best", "group": None}


def test_a_position_player_fills_only_spots_near_his_best():
    outfielder = row(1, ratings={"cf": 70, "ss": 50})
    assert A.fits(outfielder, {"group": "OF", "ready": False})
    assert not A.fits(outfielder, {"group": "SS", "ready": False})


def test_ready_now_needs_positional_experience():
    raw = row(1, ratings={"ss": 70})
    seasoned = row(2, ratings={"ss": 60}, ready=("ss",))
    p = plan(targets=[{"group": "SS", "count": 1, "ready": True}])
    assert A.choose([raw, seasoned], p, [], [], set())["player_id"] == 2


def test_lean_moves_between_rating_and_potential():
    polished = row(1, ratings={"ss": 65}, potential=50)
    raw = row(2, ratings={"ss": 50}, potential=75)
    need = [{"group": "SS", "count": 1}]
    assert A.choose([polished, raw], plan(targets=need, lean=-2), [], [], set())["player_id"] == 1
    assert A.choose([polished, raw], plan(targets=need, lean=2), [], [], set())["player_id"] == 2


def test_age_lean_and_source_and_avoid():
    young = row(1, ratings={"c": 60}, age=18, source="hs")
    old = row(2, ratings={"c": 62}, age=22)
    assert A.choose([young, old], plan(age="younger"), [], [], set())["player_id"] == 1
    assert A.choose([young, old], plan(source="hs"), [], [], set())["player_id"] == 1
    assert A.choose([young, old], plan(avoid=[2]), [], [], set())["player_id"] == 1
    # A source with nobody left does not stop the pick.
    assert A.choose([old], plan(source="hs"), [], [], set())["player_id"] == 2


def test_best_need_wins_across_open_needs_and_ties_go_to_consensus_rank():
    a = row(1, ratings={"c": 60}, rank=40)
    b = row(2, pitcher=True, ratings={"sp": 60, "rp": 40}, rank=10)
    p = plan(targets=[{"group": "C", "count": 1}, {"group": "SP", "count": 1}])
    assert A.choose([a, b], p, [], [], set())["player_id"] == 2


def test_preview_walks_the_plan_without_repeating_a_player():
    rows = [row(1, ratings={"ss": 70}), row(2, ratings={"ss": 65}),
            row(3, pitcher=True, ratings={"sp": 60, "rp": 55})]
    p = plan(targets=[{"group": "SS", "count": 1}, {"group": "P", "count": 1}])
    picks = A.preview(rows, p, [], [], set(), 3)
    assert [(x["player_id"], x["reason"]) for x in picks] == [(1, "plan"), (3, "plan"), (2, "best")]


def test_nobody_left_is_none():
    assert A.choose([row(1, ratings={"c": 50})], plan(), [], [], {1}) is None


# --------------------------------------------------------------------------- #
# The prospects list
# --------------------------------------------------------------------------- #

def prospect(pid, **extra):
    base = {"player_id": pid, "draft_rank": pid, "first_name": "A", "last_name": f"P{pid}", "age": 20,
            "source": "college", "bio": {"ptype": "Position"}, "ratings": {}, "potentials": {},
            "needs": {}, "best": None, "potential": None, "ready": [],
            "scouted": {"ratings": False, "potentials": False}}
    base.update(extra)
    return base


def test_prospects_sort_by_shown_value_with_unknowns_last():
    players = [prospect(1, best=None), prospect(2, best=55.0), prospect(3, best=70.0)]
    assert [p["player_id"] for p in A.sort_prospects(players, "best")] == [3, 2, 1]
    assert [p["player_id"] for p in A.sort_prospects(players, "best", "asc")] == [2, 3, 1]
    assert [p["player_id"] for p in A.sort_prospects(players, "rank")] == [1, 2, 3]


def test_prospect_sort_keys_are_checked():
    assert A.valid_prospect_sort("need:MI") and A.valid_prospect_sort("contact_display")
    assert not A.valid_prospect_sort("need:QB") and not A.valid_prospect_sort("draft_rank; drop")


def test_prospect_filters():
    players = [prospect(1, ratings={"ss_rating": 60}), prospect(2, bio={"ptype": "Pitcher"},
               ratings={"sp_rating": 60}), prospect(3, source="hs", ratings={"c_rating": 50},
               scouted={"ratings": True, "potentials": False})]
    ids = lambda **kw: [p["player_id"] for p in A.filter_prospects(players, **kw)]  # noqa: E731
    assert ids(taken={1}) == [2, 3]
    assert ids(taken={1}, available_only=False) == [1, 2, 3]
    assert ids(ptype="Pitcher") == [2] and ids(source="hs") == [3]
    assert ids(need="MI") == [1] and ids(need="P") == [2]
    assert ids(status="board", board={3}) == [3] and ids(status="scouted") == [3]


# --------------------------------------------------------------------------- #
# Signing at slot
# --------------------------------------------------------------------------- #

def test_an_offer_of_the_slot_value_is_always_accepted():
    slot = Decimal("1000000")
    ask = min(compute_bonus_ask(slot, "freshman", 1, 1000), slot)   # as the signing rule caps it
    assert ask == slot
    assert acceptance_probability(slot, ask, "freshman") == 1.0
    assert acceptance_probability(slot * Decimal("0.8"), ask, "freshman") < 1.0


# --------------------------------------------------------------------------- #
# Discord
# --------------------------------------------------------------------------- #

def test_origin_and_pick_line():
    pick = {"round": 1, "pick_in_round": 5, "overall_pick": 5, "source": "college",
            "class_year": "junior", "school": "LSU"}
    assert D.origin(pick) == "LSU · JR"
    assert D.origin({"source": "hs", "class_year": "hs_senior"}) == "High school"
    line = D.pick_line(pick, {"name": "Sam Doe", "ptype": "Pitcher", "pitch_hand": "R"},
                       {"city": "New York", "nick": "Mets", "abbrev": "NYM"})
    assert line == ("**Round 1, pick 5** (5 overall): the New York Mets select "
                    "**Sam Doe**, RHP, LSU · JR")


def test_a_round_of_thirty_is_three_cards_and_chips_only_lead():
    rows = [{"n": i} for i in range(30)]
    cards = D.list_cards(rows, kicker="k", title="Round 6", chips=[["Picks", "30"]])
    assert [len(c["rows"]) for c in cards] == [12, 12, 6]
    assert cards[0]["chips"] and not cards[1]["chips"]


def test_only_complete_rounds_are_rounded_up():
    assert D.complete_rounds({1: 30, 2: 29, 3: 0}, {1: 30, 2: 30, 3: 30}) == [1]


def test_class_chips_count_types_and_sources():
    picks = [{"player_id": 1, "source": "college"}, {"player_id": 2, "source": "hs"}]
    people = {1: {"ptype": "Pitcher"}, 2: {"ptype": "Position"}}
    assert D.class_chips(picks, people) == [["Picks", "2"], ["Pitchers", "1"], ["Position players", "1"],
                                            ["College", "1"], ["High school", "1"]]
