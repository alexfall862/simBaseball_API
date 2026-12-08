"""
Transfer portal rules (2026-12-07, docs/transfer_portal.md).

Pure rules always run. Database scenarios run against SIMBB_TEST_DATABASE_URL
(a copy of the league database with migrations/season2_transfer_portal.sql
applied) inside a transaction that is rolled back; skipped otherwise.
"""
import os
import random

import pytest

from services import transfer_portal as portal

SETTINGS = portal.portal_settings({})


def test_defaults_mirror_recruiting():
    assert SETTINGS["weeks"] == 5 and SETTINGS["recruiting_weeks"] == 20
    assert SETTINGS["points_per_week"] == 100 and SETTINGS["max_per_player"] == 20
    assert SETTINGS["enabled"] is True
    # A portal key wins over the recruiting one it falls back to.
    custom = portal.portal_settings({"points_per_week": "80", "portal_points_per_week": "60",
                                     "portal_enabled": "0", "portal_weeks": "3"})
    assert custom["points_per_week"] == 60 and custom["weeks"] == 3 and custom["enabled"] is False
    assert portal.portal_settings({"points_per_week": "80"})["points_per_week"] == 80


def test_threshold_is_the_recruiting_one_with_weeks_scaled():
    # Recruiting: base 20 * star, minus week * star, over 20 weeks.
    # Portal week w of 5 stands where recruiting week 4w of 20 does.
    for star in range(1, 6):
        for week in range(1, 6):
            assert portal.commit_threshold(star, week, SETTINGS) == max(20 * star - 4 * week * star, 0)
    # The last week is as open as recruiting's last: nothing left to cross.
    assert portal.commit_threshold(5, 5, SETTINGS) == 0
    assert portal.commit_threshold(3, 1, SETTINGS, "Signs Very Late") > portal.commit_threshold(3, 1, SETTINGS)


def test_no_commitment_below_the_threshold():
    assert portal.decide_commitment([(31, 20.0, 1), (32, 10.0, 1)], 48.0, 1, SETTINGS) is None
    assert portal.decide_commitment([], 0.0, 1, SETTINGS) is None


def test_lottery_only_among_programs_near_the_leader():
    rng = random.Random(7)
    totals = [(31, 60.0, 1), (32, 40.0, 1), (33, 20.0, 1)]   # 33 is under half the leader
    winners = {portal.decide_commitment(totals, 48.0, 2, SETTINGS, rng) for _ in range(300)}
    assert winners == {31, 32}
    # More points is better odds, not a guarantee.
    rng = random.Random(7)
    picks = [portal.decide_commitment(totals, 48.0, 2, SETTINGS, rng) for _ in range(600)]
    assert picks.count(31) > picks.count(32) > 0


def test_a_late_challenger_delays_the_commitment():
    # 32 reached 80% of the leader and only started this week: threshold x 1.3.
    totals = [(31, 20.0, 1), (32, 16.0, 2)]
    assert portal.decide_commitment(totals, 30.0, 2, SETTINGS) is None        # 36 < 39
    # The same points from a program that was there from week 1 commit him.
    assert portal.decide_commitment([(31, 20.0, 1), (32, 16.0, 1)], 30.0, 2, SETTINGS) in (31, 32)


def test_interest_stage_and_class_labels():
    assert portal.interest_stage(0, 40) == "Open"
    assert portal.interest_stage(15, 40) == "Listening"
    assert portal.interest_stage(30, 40) == "Narrowing"
    assert portal.interest_stage(40, 40) == "Ready to commit"
    assert portal.interest_stage(0, 0) == "Open"
    assert [portal.class_label(n) for n in (5, 4, 3, 2, 1)] == [
        "Freshman", "Sophomore", "Junior", "Senior", "Graduate"]
    assert portal.class_label(2, True) == "Senior"          # no redshirt names any more


# ── database scenarios ────────────────────────────────────────────────

DB_URL = os.getenv("SIMBB_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="SIMBB_TEST_DATABASE_URL not set")


@pytest.fixture
def ctx():
    from sqlalchemy import create_engine, text
    eng = create_engine(DB_URL, pool_pre_ping=True)
    with eng.connect() as conn:
        tx = conn.begin()
        try:
            if not portal.is_installed(conn):
                pytest.skip("apply migrations/season2_transfer_portal.sql first")
            season = conn.execute(text("SELECT season FROM timestamp_state")).scalar()
            ly = conn.execute(text("SELECT id FROM league_years WHERE league_year = :y"), {"y": season}).scalar()
            if portal.get_state(conn, ly)["status"] != "pending":
                pytest.skip("needs a pending transfer portal for the current league year")
            if not conn.execute(text("SELECT is_offseason FROM timestamp_state")).scalar():
                pytest.skip("needs the offseason")
            # Two rostered college players from different programs.
            rows = conn.execute(text("""
                SELECT c.playerID, cts.orgID FROM contracts c
                JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
                JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
                WHERE c.isFinished = 0 AND c.current_level = 3 AND c.current_year < c.years
                ORDER BY c.id LIMIT 400""")).all()
            orgs = {}
            for pid, org in rows:
                orgs.setdefault(int(org), int(pid))
            if len(orgs) < 3:
                pytest.skip("needs college players on three programs")
            # Treat the draft as complete so the window may open.
            conn.execute(text("UPDATE draft_state SET phase = 'COMPLETE' WHERE league_year_id = :ly"), {"ly": ly})
            yield conn, ly, list(orgs.items())[:3]
        finally:
            tx.rollback()


@needs_db
def test_cut_recruit_and_sign(ctx):
    from sqlalchemy import text
    conn, ly, programs = ctx
    (org_a, player), (org_b, _), (org_c, _) = programs
    cut = portal.cut_player(conn, org_a, player, ly)
    assert cut["status"] == "available" and 1 <= cut["eligibility_years"] <= 4
    with pytest.raises(ValueError):
        portal.cut_player(conn, org_a, player, ly)          # no longer on the roster

    opened = portal.advance_portal_week(conn, ly)
    assert opened["status"] == "active" and opened["new_week"] == 1

    # The program that cut him cannot recruit him back; others can.
    back = portal.submit_investments(conn, org_a, ly, 1, [{"player_id": player, "points": 20}])
    assert back["accepted"] == [] and "cut this player" in back["errors"][0]["error"]
    ok = portal.submit_investments(conn, org_b, ly, 1, [{"player_id": player, "points": 20}])
    assert ok["accepted"] == [{"player_id": player, "points": 20}] and ok["budget_remaining"] == 80
    over = portal.submit_investments(conn, org_b, ly, 1, [{"player_id": player, "points": 21}])
    assert over["errors"] and "Max" in over["errors"][0]["error"]

    # Fog of war: org C sees one interested program, never org B's points.
    seen = next(p for p in portal.get_pool(conn, ly, org_c)["players"] if p["player_id"] == player)
    assert seen["programs_interested"] >= 1 and seen["my_points_total"] == 0
    mine = next(p for p in portal.get_pool(conn, ly, org_b)["players"] if p["player_id"] == player)
    assert mine["my_points_this_week"] == 20 and mine["i_lead"] is True

    # Run the window out: by the final week he has signed somewhere.
    last = None
    for _ in range(portal.get_state(conn, ly)["total_weeks"]):
        last = portal.advance_portal_week(conn, ly)
    assert last["status"] == "complete"
    holder = conn.execute(text("""
        SELECT cts.orgID, c.years FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.playerID = :pid AND c.isFinished = 0"""), {"pid": player}).first()
    assert holder is not None and int(holder[0]) != org_a
    assert int(holder[1]) == cut["eligibility_years"]
    # Nobody is left in the portal once it has closed.
    left = conn.execute(text("""SELECT COUNT(*) FROM transfer_portal_entries
                                WHERE league_year_id = :ly AND status = 'available'"""), {"ly": ly}).scalar()
    assert left == 0
    assert portal.advance_portal_week(conn, ly)["status"] == "complete"


def test_calendar_projects_the_window_week_by_week():
    from services.league_events import STEPPERS
    step = STEPPERS["transfer_portal_advance_week"]
    st = {"transfer_portal": {"week": 0, "total": 5, "status": "pending"}}
    titles = [e["title"] for _ in range(8) for e in step(st, None, {})]
    assert titles == ["Transfer portal opens"] + [
        f"Transfer portal week {n} of 5 processes" for n in range(1, 5)
    ] + ["Transfer portal week 5 of 5 processes (final week)"]
    # Nothing is projected when the portal is off or not installed.
    assert step({}, None, {}) == []
