"""
Trade rules tightened for the interface rewrite (2026-12-07): a proposal is
checked when it is made, when it is accepted and when it is executed.

These checks need no database: the shape of a trade, and who holds its
players (given the holders).
"""
from services.transactions import trade_roster_problems, trade_shape_problems


def shape(**over):
    trade = {"org_a": 1, "org_b": 2, "players_to_b": [10], "players_to_a": [20],
             "retention": None, "cash_a_to_b": 0}
    trade.update(over)
    return trade_shape_problems(trade["org_a"], trade["org_b"], trade["players_to_b"],
                                trade["players_to_a"], trade["retention"], trade["cash_a_to_b"])


def test_a_plain_swap_is_fine():
    assert shape() == []
    assert shape(players_to_a=[]) == []          # a player for nothing but cash
    assert shape(cash_a_to_b=-250000.5) == []


def test_a_trade_needs_two_clubs_and_a_player():
    assert "A club cannot trade with itself" in shape(org_b=1)
    assert "Trade must include at least one player" in shape(players_to_b=[], players_to_a=[])


def test_a_player_appears_once():
    assert "A player is listed twice" in shape(players_to_b=[10, 10])
    assert "A player cannot be on both sides of a trade" in shape(players_to_a=[10])


def test_only_the_club_trading_a_player_retains_his_salary():
    ok = {"10": {"retaining_org_id": 1, "retention_pct": 0.5}}
    assert shape(retention=ok) == []
    assert shape(retention={"10": {"retention_pct": 0.25}}) == []
    wrong_club = {"10": {"retaining_org_id": 2, "retention_pct": 0.5}}
    assert any("Only the club trading player 10" in p for p in shape(retention=wrong_club))


def test_retention_is_a_share_of_a_traded_player():
    assert any("between 0 and 100%" in p for p in shape(retention={"10": {"retention_pct": 1.5}}))
    assert any("between 0 and 100%" in p for p in shape(retention={"10": {"retention_pct": -0.1}}))
    assert any("not in the trade" in p for p in shape(retention={"99": {"retention_pct": 0.5}}))
    assert any("not a number" in p for p in shape(retention={"10": {"retention_pct": "half"}}))
    assert any("not a player" in p for p in shape(retention={"abc": {"retention_pct": 0.5}}))


def test_cash_must_be_a_number():
    assert "Cash must be a number" in shape(cash_a_to_b="lots")


def test_a_club_can_only_trade_players_it_holds():
    holders = {10: 1, 20: 2}
    assert trade_roster_problems(holders, 1, 2, [10], [20]) == []
    # 10 was traded to club 3 since the proposal was made
    moved = trade_roster_problems({10: 3, 20: 2}, 1, 2, [10], [20], {10: "Sam Lee"})
    assert moved == ["Sam Lee is no longer with the club trading him"]
    # 20 was released
    assert trade_roster_problems({10: 1}, 1, 2, [10], [20]) == ["Player 20 has no active contract"]


def test_a_club_cannot_send_the_other_clubs_player():
    assert trade_roster_problems({10: 2}, 1, 2, [10], []) != []


# ---------------------------------------------------------------------------
# Salary shares across several trades
# ---------------------------------------------------------------------------
from decimal import Decimal

import pytest

from services.transactions import (
    plan_share_transfer, split_holder_share, trade_cash_problems, trade_payroll_relief,
)


class Year:
    """One contract year's share rows, moved the way a trade moves them."""

    def __init__(self, holder_org):
        self.rows = [{"id": 1, "orgID": holder_org, "salary_share": Decimal("1.00"), "isHolder": 1}]
        self.next_id = 2

    def trade(self, from_org, to_org, retention=0, released=False):
        plan = plan_share_transfer(self.rows, from_org, to_org, retention, released=released)
        by_id = {r["id"]: r for r in self.rows}
        by_id[plan["holder"]["id"]].update(isHolder=0, salary_share=plan["holder"]["share"])
        receiver = plan["receiver"]
        if receiver["id"] is None:
            self.rows.append({"id": self.next_id, "orgID": to_org,
                              "salary_share": receiver["share"], "isHolder": 1})
            self.next_id += 1
        else:
            by_id[receiver["id"]].update(isHolder=1, salary_share=receiver["share"])
        return plan

    def share(self, org):
        return sum((r["salary_share"] for r in self.rows if r["orgID"] == org), Decimal("0"))

    def total(self):
        return sum((r["salary_share"] for r in self.rows), Decimal("0"))

    def holders(self):
        return [r["orgID"] for r in self.rows if r["isHolder"] == 1]


def test_a_split_always_adds_back_to_what_was_held():
    for held in ("1.00", "0.50", "0.37", "0.13", "0.01", "0.00"):
        for pct in (0, 0.05, 0.25, 0.33, 0.5, 0.75, 1):
            kept, passed = split_holder_share(held, pct)
            assert kept + passed == Decimal(held)
            assert kept >= 0 and passed >= 0


def test_retention_outside_zero_to_one_is_refused():
    with pytest.raises(ValueError):
        split_holder_share("1.00", 1.5)
    with pytest.raises(ValueError):
        split_holder_share("1.00", -0.1)


def test_one_trade_with_retention():
    year = Year(holder_org=1)
    year.trade(1, 2, retention=0.25)
    assert (year.share(1), year.share(2)) == (Decimal("0.25"), Decimal("0.75"))
    assert year.holders() == [2] and year.total() == 1


def test_a_second_trade_leaves_the_first_clubs_share_alone():
    year = Year(holder_org=1)
    year.trade(1, 2, retention=0.5)        # 1 keeps half
    year.trade(2, 3, retention=0.5)        # 2 keeps half of ITS half
    assert year.share(1) == Decimal("0.50")
    assert year.share(2) == Decimal("0.25")
    assert year.share(3) == Decimal("0.25")
    assert year.holders() == [3] and year.total() == 1


def test_a_long_chain_still_adds_up():
    year = Year(holder_org=1)
    for sender, receiver, pct in ((1, 2, 0.25), (2, 3, 0.5), (3, 4, 0.33), (4, 5, 0.1), (5, 6, 1)):
        year.trade(sender, receiver, pct)
        assert year.total() == 1
        assert year.holders() == [receiver]
    # The last club kept everything it held, so the new holder pays nothing.
    assert year.share(6) == 0
    assert all(r["salary_share"] >= 0 for r in year.rows)


def test_a_player_traded_back_to_a_club_still_paying_part_of_him():
    year = Year(holder_org=1)
    year.trade(1, 2, retention=0.25)       # 1: .25 retained, 2: .75 holder
    year.trade(2, 1, retention=0)          # back to 1: its two parts become one row
    assert year.share(1) == 1 and year.share(2) == 0
    assert year.holders() == [1] and year.total() == 1
    assert len([r for r in year.rows if r["orgID"] == 1]) == 1


def test_traded_back_with_new_retention():
    year = Year(holder_org=1)
    year.trade(1, 2, retention=0.4)        # 1: .40, 2: .60
    year.trade(2, 1, retention=0.5)        # 2 keeps .30, 1 gets .30 on top of its .40
    assert (year.share(1), year.share(2)) == (Decimal("0.70"), Decimal("0.30"))
    assert year.holders() == [1] and year.total() == 1


def test_only_the_holder_can_trade_the_year():
    year = Year(holder_org=1)
    year.trade(1, 2, retention=0.5)
    with pytest.raises(ValueError):
        year.trade(1, 3)                   # 1 retains a share but no longer holds him
    with pytest.raises(ValueError):
        year.trade(9, 3)                   # 9 has nothing to do with him


def test_a_waiver_claim_takes_only_what_the_releasing_club_was_paying():
    year = Year(holder_org=1)
    year.trade(1, 2, retention=0.25)       # 1 retains a quarter
    year.rows[1]["isHolder"] = 0           # 2 releases him: still pays, holds nobody
    year.trade(2, 3, released=True)        # 3 claims him
    assert year.share(1) == Decimal("0.25")     # the old retention is untouched
    assert year.share(2) == 0
    assert year.share(3) == Decimal("0.75")
    assert year.holders() == [3] and year.total() == 1


# ---------------------------------------------------------------------------
# Cash
# ---------------------------------------------------------------------------

def piece(paying, retention=0):
    return {"paying": paying, "retention": retention}


def test_relief_is_what_comes_off_less_what_goes_on():
    assert trade_payroll_relief([piece(10_000_000)], [piece(4_000_000)]) == 6_000_000
    assert trade_payroll_relief([piece(10_000_000, 0.5)], []) == 5_000_000
    assert trade_payroll_relief([], [piece(10_000_000, 0.25)]) == -7_500_000


def test_a_club_in_debt_can_pay_cash_to_move_a_bigger_contract():
    # In debt, sends a $10M player and $5M: still $5M better off this season.
    assert trade_cash_problems(5_000_000, 10_000_000, cash_on_hand=-30_000_000) == []
    assert trade_cash_problems(10_000_000, 10_000_000, cash_on_hand=-1) == []


def test_a_club_in_debt_cannot_pay_more_cash_than_the_trade_saves_it():
    problems = trade_cash_problems(10_000_001, 10_000_000, cash_on_hand=-1, who="CLE")
    assert len(problems) == 1 and problems[0].startswith("CLE cannot pay $10,000,001")


def test_a_club_in_debt_cannot_buy_a_player_with_cash():
    # Takes on salary (relief negative) and pays cash on top.
    assert trade_cash_problems(1_000_000, -4_000_000, cash_on_hand=0) != []


def test_a_club_with_the_money_may_pay_it():
    assert trade_cash_problems(3_000_000, -4_000_000, cash_on_hand=3_000_000) == []
    assert trade_cash_problems(3_000_001, -4_000_000, cash_on_hand=3_000_000) != []


def test_no_cash_no_problem():
    assert trade_cash_problems(0, -4_000_000, cash_on_hand=-5) == []
