"""
Market read views added for the interface rewrite (2026-12-06): one club's
free agency offers with its cash position, the free agent pool's signing-path
filter, and the international board's rules and phase clock.

Pure rules always run. Database scenarios run against SIMBB_TEST_DATABASE_URL
(a copy of the league database) inside a transaction that is rolled back;
skipped otherwise.
"""
import os

import pytest

from services.fa_auction import _salary_list


def test_salary_list_unwraps_double_encoded_json():
    assert _salary_list('"[1000.0, 2000.0]"') == [1000.0, 2000.0]
    assert _salary_list("[1000]") == [1000.0]
    assert _salary_list([1, 2]) == [1.0, 2.0]
    assert _salary_list(None) == []


DB_URL = os.getenv("SIMBB_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DB_URL, reason="SIMBB_TEST_DATABASE_URL not set")


@pytest.fixture
def conn():
    from sqlalchemy import create_engine
    eng = create_engine(DB_URL, pool_pre_ping=True)
    with eng.connect() as c:
        tx = c.begin()
        try:
            yield c
        finally:
            tx.rollback()


def _league_year(conn):
    from sqlalchemy import text
    season = conn.execute(text("SELECT season FROM timestamp_state")).scalar()
    return conn.execute(text("SELECT id FROM league_years WHERE league_year = :y"),
                        {"y": season}).scalar()


@needs_db
def test_org_offers_budget_matches_the_offer_rule(conn):
    """held is the sum of each active offer's commitment, and free is what
    submit_offer would let the club still commit."""
    from sqlalchemy import text
    from services.fa_auction import get_org_offers, reserved_commitments, _fa_settings
    ly = _league_year(conn)
    org = conn.execute(text(
        "SELECT org_id FROM fa_auction_offers ORDER BY id DESC LIMIT 1")).scalar()
    if org is None:
        pytest.skip("needs at least one free agency offer")
    view = get_org_offers(conn, int(org), ly)
    settings = _fa_settings(conn)
    held = float(reserved_commitments(conn, int(org), include_salary=settings["include_salary"]))
    assert view["budget"]["held"] == pytest.approx(held)
    assert sum(o["commitment"] for o in view["offers"]) == pytest.approx(held)
    expected_free = view["budget"]["available"] - (held if settings["reserve"] else 0)
    assert view["budget"]["free"] == pytest.approx(expected_free)
    for o in view["offers"]:
        assert len(o["salaries"]) == o["years"]
        if not o["auction"]["is_active"]:
            assert o["commitment"] == 0 and o["auction"]["competing_teams"] == []


@needs_db
def test_pool_path_filter_splits_the_pool(conn):
    """Every free agent is on exactly one path, and the rows say so."""
    from services.fa_auction import get_free_agent_pool
    ly = _league_year(conn)
    everyone = get_free_agent_pool(conn, 1, ly, per_page=1)["total"]
    auction = get_free_agent_pool(conn, 1, ly, per_page=50, filters={"path": "auction"})
    sign = get_free_agent_pool(conn, 1, ly, per_page=50, filters={"path": "sign"})
    assert auction["total"] + sign["total"] == everyone
    assert all(p["fa_type"] == "mlb_fa" for p in auction["players"])
    assert all(p["fa_type"] != "mlb_fa" for p in sign["players"])
    for tier in ("arb", "pre_arb", "milb_fa"):
        rows = get_free_agent_pool(conn, 1, ly, per_page=50, filters={"fa_type": tier})["players"]
        assert all(p["fa_type"] == tier for p in rows)


@needs_db
def test_ifa_board_carries_rules_and_phase_clock(conn):
    from services.ifa_signing import get_ifa_board, get_org_ifa_offers
    ly = _league_year(conn)
    board = get_ifa_board(conn, ly, 1)
    rules = board["rules"]
    assert rules["phase_duration_weeks"] >= 1
    assert set(rules["slot_values"]) == {"1", "2", "3", "4", "5"}
    for a in board["auctions"]:
        assert a["phase_started_week"] >= a["entered_week"]
        # an active own offer is reported both ways
        if a["my_offer"]:
            assert a["my_offer_status"] == "active"
    for o in get_org_ifa_offers(conn, ly, 1):
        assert o["player_name"] and isinstance(o["competitors"], list)

def test_a_signing_time_reads_as_utc():
    from datetime import datetime
    from services import market_pricing
    assert market_pricing._signed_at(datetime(2026, 12, 7, 18, 5)) == "2026-12-07T18:05:00Z"
    assert market_pricing._signed_at(None) is None
