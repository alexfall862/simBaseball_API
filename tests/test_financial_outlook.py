"""
Financial outlook (2026-12-07): the projection rules, checked without a
database. docs/financial_outlook.md.
"""
import pytest

from services import financial_outlook as fo


def player(pid, level, service, schedule, name=None):
    return {"player_id": pid, "player_name": name or f"P{pid}", "ptype": "Position", "age": 27,
            "level": level, "service_years": service, "schedule": schedule,
            "phase": "minor" if level < 9 else "pre_arb"}


def no_arb(_pid, _year):
    return None


def test_renewal_follows_the_end_season_rules():
    assert fo.renewal_kind(8, 7) == "minor_renewal"      # a veteran in the minors renews there
    assert fo.renewal_kind(9, 2) == "pre_arb"
    assert fo.renewal_kind(9, 3) == "arbitration"
    assert fo.renewal_kind(9, 5) == "arbitration"
    assert fo.renewal_kind(9, 6) == "free_agent"


def test_a_player_is_carried_from_pre_arb_through_arbitration_to_free_agency():
    # Two service years now (2027), contract ends after 2027.
    seasons = [2027, 2028, 2029, 2030, 2031, 2032]
    out = fo.project_player(player(1, 9, 2, {2027: 800000}), seasons, 2027, 40000, 800000,
                            lambda pid, arb_year: 1_000_000.0 * arb_year)
    kinds = [(r["league_year"], r["kind"], r["amount"]) for r in out["seasons"]]
    assert kinds == [
        (2027, "committed", 800000.0),
        (2028, "arbitration", 1_000_000.0),   # 3 service years after 2027: arbitration year 1
        (2029, "arbitration", 2_000_000.0),
        (2030, "arbitration", 3_000_000.0),
    ]
    # Six service years after 2030: he leaves, and costs nothing from 2031.
    assert out["free_agent_after"] == 2030
    assert [r.get("arb_year") for r in out["seasons"]] == [None, 1, 2, 3]


def test_a_minor_leaguer_renews_at_the_minor_salary_every_year():
    out = fo.project_player(player(2, 6, 0, {2027: 40000}), [2027, 2028, 2029], 2027, 40000, 800000, no_arb)
    assert [(r["kind"], r["amount"]) for r in out["seasons"]] == [
        ("committed", 40000.0), ("minor_renewal", 40000), ("minor_renewal", 40000)]
    assert out["free_agent_after"] is None


def test_a_veteran_on_a_long_deal_is_committed_then_leaves():
    out = fo.project_player(player(3, 9, 7, {2027: 10e6, 2028: 12e6}), [2027, 2028, 2029, 2030],
                            2027, 40000, 800000, no_arb)
    assert [r["kind"] for r in out["seasons"]] == ["committed", "committed"]
    assert out["free_agent_after"] == 2028


def test_budgets_are_exact_for_created_years_and_a_range_after():
    known = {2027: {"media_total": 100.0, "performance_budget": 200.0}}
    out = fo.project_budgets(known, [2027, 2028, 2029], {"min": 0.02, "mean": 0.035, "max": 0.05})
    assert out[2027]["exact"] and out[2027]["media_total"] == {"low": 100.0, "expected": 100.0, "high": 100.0}
    assert not out[2028]["exact"]
    assert out[2028]["media_total"]["low"] == pytest.approx(102.0)
    assert out[2029]["performance_budget"]["high"] == pytest.approx(200 * 1.05 ** 2)
    assert out[2029]["media_total"]["low"] < out[2029]["media_total"]["expected"] < out[2029]["media_total"]["high"]


def base_inputs(**over):
    inputs = {
        "current_year": 2027, "seasons": [2027, 2028],
        "cash_now": 100e6, "held": 10e6,
        "progress": {"weeks_total": 52, "weeks_posted": 0, "media_posted": False, "interest_posted": False},
        "budgets": {2027: {"media_total": 1000e6, "performance_budget": 1000e6}},
        "inflation": {"min": 0.0, "mean": 0.0, "max": 0.0},
        "media_share": 0.10, "win_share": 0.05, "interest_rate": 0.05,
        "minor_salary": 40000.0, "pre_arb_salary": 800000.0, "arb_salary": no_arb,
        "players": [player(1, 9, 7, {2027: 60e6, 2028: 60e6}), player(2, 7, 0, {2027: 40000})],
        "retained": {2027: 5e6},
    }
    inputs.update(over)
    return inputs


def test_a_season_chains_cash_through_revenue_payroll_and_interest():
    out = fo.build_outlook(base_inputs())
    first, second = out["seasons"]
    assert out["cash"] == {"now": 100e6, "held_by_offers": 10e6, "free": 90e6}
    # 2027: +100M media, +50M performance, -(60M + 40K + 5M retained).
    assert first["revenue"]["expected"] == 150e6
    assert first["payroll"]["committed"] == pytest.approx(65_040_000)
    assert first["payroll"]["retained"] == 5e6
    before_interest = 100e6 + 150e6 - 65_040_000
    assert first["interest"] == pytest.approx(before_interest * 0.05)
    assert first["projected_year_end_cash"] == pytest.approx(before_interest * 1.05)
    # 2028 starts where 2027 ended, and the minor leaguer's renewal is an estimate.
    assert second["starting_cash"] == first["projected_year_end_cash"]
    assert second["payroll"]["minor_renewals"] == 40000
    assert second["payroll"]["estimated"] == 40000
    assert second["budgets_exact"] is False
    assert second["becoming_free_agents"] == [{"player_id": 1, "player_name": "P1"}]
    assert second["open_mlb_spots"] == 25


def test_midseason_counts_only_what_is_still_to_come():
    progress = {"weeks_total": 52, "weeks_posted": 26, "media_posted": True, "interest_posted": False}
    out = fo.build_outlook(base_inputs(progress=progress))
    first = out["seasons"][0]
    # Media is already in the bank; half the performance money and half the payroll remain.
    assert first["revenue"]["ahead"] == pytest.approx(25e6)
    assert first["payroll"]["ahead"] == pytest.approx(65_040_000 / 2)
    assert out["season_progress"]["weeks_remaining"] == 26
    # Interest already posted for the year is not projected again.
    progress = {**progress, "weeks_posted": 52, "interest_posted": True}
    done = fo.build_outlook(base_inputs(progress=progress))["seasons"][0]
    assert done["interest"] == 0 and done["projected_year_end_cash"] == pytest.approx(100e6)


def test_an_arbitration_case_with_no_estimate_is_counted_not_guessed():
    inputs = base_inputs(players=[player(4, 9, 2, {2027: 800000})])
    second = fo.build_outlook(inputs)["seasons"][1]
    assert second["payroll"]["arbitration"] == 0
    assert second["payroll"]["unpriced_players"] == 1
    assert second["mlb_players_accounted_for"] == 1


def test_a_pending_extension_is_one_player_not_two():
    # The loader merges a player's contracts into one schedule; a schedule
    # that runs past the present deal must not also trigger a renewal.
    out = fo.project_player(player(5, 9, 6, {2027: 5e6, 2028: 9e6, 2029: 9e6}), [2027, 2028, 2029, 2030],
                            2027, 40000, 800000, no_arb)
    assert [r["kind"] for r in out["seasons"]] == ["committed"] * 3
    assert out["free_agent_after"] == 2029
