"""
Attribute scouting unlocks expire at the league-year rollover (End Season
progresses every player and moves the calendar forward in the same step);
potential unlocks are permanent. Fake connection, no database.

Run:  python -m pytest tests/test_scouting_season_scope.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import services.scouting_service as svc  # noqa: E402
from services.attribute_visibility import (  # noqa: E402
    SEASON_SCOPED_ACTIONS,
    _load_scouting_actions_batch,
    _load_scouting_actions_single,
    action_in_force,
)

OLD, NEW = 1, 2  # league_years.id


class _Res:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return list(self.rows)

    def first(self):
        return self.rows[0] if self.rows else None


class FakeConn:
    """Answers the handful of queries the loaders and purchase path make."""

    def __init__(self, actions, current=NEW):
        # actions: list of dicts {org, pid, type, ly}
        self.actions = actions
        self.current = current
        self.spent = 0

    def execute(self, sql, params=None):
        s = " ".join(str(sql).split())
        p = params or {}
        if "FROM league_state" in s:
            return _Res([(self.current,)])
        if s.startswith("SELECT player_id, action_type, league_year_id FROM scouting_actions"):
            pids = {v for k, v in p.items() if k.startswith("pid")}
            return _Res([(a["pid"], a["type"], a["ly"]) for a in self.actions
                         if a["org"] == p["org_id"] and a["pid"] in pids])
        if s.startswith("SELECT action_type, league_year_id FROM scouting_actions"):
            return _Res([(a["type"], a["ly"]) for a in self.actions
                         if a["org"] == p["org_id"] and a["pid"] == p["pid"]])
        if s.startswith("UPDATE scouting_budgets"):
            self.spent += p["cost"]
            return _Res([])
        if s.startswith("INSERT INTO scouting_actions"):
            for a in self.actions:  # unique key (org, player, type)
                if (a["org"], a["pid"], a["type"]) == (p["org_id"], p["pid"], p["atype"]):
                    a["ly"] = p["ly_id"]
                    break
            else:
                self.actions.append({"org": p["org_id"], "pid": p["pid"], "type": p["atype"], "ly": p["ly_id"]})
            return _Res([])
        raise AssertionError(f"unexpected SQL: {s}")


def act(pid, atype, ly, org=5):
    return {"org": org, "pid": pid, "type": atype, "ly": ly}


def test_scope_covers_attribute_unlocks_only():
    assert SEASON_SCOPED_ACTIONS == {"draft_attrs_fuzzed", "draft_attrs_precise", "pro_attrs_precise"}
    assert action_in_force("pro_attrs_precise", NEW, NEW)
    assert not action_in_force("pro_attrs_precise", OLD, NEW)
    assert action_in_force("pro_potential_precise", OLD, NEW)
    assert action_in_force("hs_report", OLD, NEW)
    # current year unknown: keep the old behaviour rather than hide everything
    assert action_in_force("pro_attrs_precise", OLD, None)


def test_loaders_drop_last_years_attribute_unlocks():
    conn = FakeConn([
        act(10, "pro_attrs_precise", OLD), act(10, "pro_potential_precise", OLD),
        act(11, "pro_attrs_precise", NEW),
        act(12, "draft_attrs_fuzzed", OLD), act(12, "draft_attrs_precise", OLD),
        act(12, "draft_potential_precise", OLD), act(12, "college_potential_precise", OLD),
        act(10, "pro_attrs_precise", NEW, org=6),
    ])
    got = _load_scouting_actions_batch(conn, 5, [10, 11, 12])
    assert got[10] == {"pro_potential_precise"}
    assert got[11] == {"pro_attrs_precise"}
    assert got[12] == {"draft_potential_precise", "college_potential_precise"}
    assert _load_scouting_actions_single(conn, 5, 10) == {"pro_potential_precise"}
    assert _load_scouting_actions_single(conn, 6, 10) == {"pro_attrs_precise"}
    # same rows, viewed during the old year: everything still counts
    assert _load_scouting_actions_single(conn, 5, 10, league_year_id=OLD) == \
        {"pro_attrs_precise", "pro_potential_precise"}


def _patched(fn):
    """Run fn with the purchase path's other DB helpers stubbed out."""
    saved = (svc.get_scouting_config, svc.get_or_create_budget, svc._validate_scouting_permission)
    svc.get_scouting_config = lambda conn: {}
    svc.get_or_create_budget = lambda conn, o, ly: {"total_points": 100, "spent_points": conn.spent}
    svc._validate_scouting_permission = lambda *a: None
    try:
        fn()
    finally:
        svc.get_scouting_config, svc.get_or_create_budget, svc._validate_scouting_permission = saved


def test_expired_attribute_unlock_can_be_bought_again():
    def run():
        conn = FakeConn([act(10, "pro_attrs_precise", OLD), act(10, "pro_potential_precise", OLD)])
        r = svc.perform_scouting_action(conn, 5, NEW, 10, "pro_attrs_precise")
        assert r["status"] == "unlocked" and r["points_spent"] > 0
        assert [a["ly"] for a in conn.actions if a["type"] == "pro_attrs_precise"] == [NEW]
        # now in force, so a second buy is free
        assert svc.perform_scouting_action(conn, 5, NEW, 10, "pro_attrs_precise")["status"] == "already_unlocked"
        # potentials never expire
        assert svc.perform_scouting_action(conn, 5, NEW, 10, "pro_potential_precise")["status"] == "already_unlocked"
    _patched(run)


def test_draft_precise_needs_this_years_fuzzed_read():
    def run():
        conn = FakeConn([act(12, "draft_attrs_fuzzed", OLD)])
        try:
            svc.perform_scouting_action(conn, 5, NEW, 12, "draft_attrs_precise")
        except ValueError as e:
            assert "draft_attrs_fuzzed" in str(e)
        else:
            raise AssertionError("expected the prerequisite check to fail")
        assert svc.perform_scouting_action(conn, 5, NEW, 12, "draft_attrs_fuzzed")["status"] == "unlocked"
        assert svc.perform_scouting_action(conn, 5, NEW, 12, "draft_attrs_precise")["status"] == "unlocked"
    _patched(run)
