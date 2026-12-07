"""
The international prospects list added for the interface rewrite
(2026-12-07): the eligible pool a page at a time, with filters, and each
club's shortlist.

These checks cover the filter and ordering rules, which need no database.
"""
import pytest

from services.ifa_signing import prospect_query


def test_no_filters_orders_best_stars_first():
    q = prospect_query(has_shortlist=True)
    assert q["params"] == {}
    assert q["order"].startswith("COALESCE(p.recruit_stars, 0) DESC")
    assert "cts.orgID = :intam" in q["where"]


def test_filters_bind_their_values_and_never_inline_them():
    q = prospect_query(has_shortlist=True, ptype="Pitcher", stars=4, area="Cuba",
                       search="  de la Cruz ", min_age=16, max_age=18)
    assert q["params"] == {"ptype": "Pitcher", "stars": 4, "area": "Cuba",
                           "search": "%de la Cruz%", "min_age": 16, "max_age": 18}
    assert "Cuba" not in q["where"] and "de la Cruz" not in q["where"]


def test_name_sorts_ascending_unless_asked():
    assert prospect_query(has_shortlist=True, sort="name")["order"].startswith("p.lastName ASC")
    assert prospect_query(has_shortlist=True, sort="age", direction="desc")["order"].startswith("p.age DESC")
    assert prospect_query(has_shortlist=True, sort="stars", direction="asc")["order"].startswith(
        "COALESCE(p.recruit_stars, 0) ASC")


def test_status_filters():
    auction = prospect_query(has_shortlist=True, status="auction")["where"]
    available = prospect_query(has_shortlist=True, status="available")["where"]
    assert "NOT p.id IN" in available and "NOT p.id IN" not in auction
    assert "ifa_shortlist" in prospect_query(has_shortlist=True, status="shortlist")["where"]


def test_shortlist_filter_matches_nobody_before_the_table_exists():
    where = prospect_query(has_shortlist=False, status="shortlist")["where"]
    assert "ifa_shortlist" not in where and "1 = 0" in where


@pytest.mark.parametrize("bad", [
    {"sort": "contact_pot"},      # a rating would leak what fog of war hides
    {"sort": "p.id; DROP TABLE"},
    {"status": "signed"},
    {"direction": "sideways"},
    {"ptype": "Catcher"},
])
def test_unknown_values_are_refused(bad):
    with pytest.raises(ValueError):
        prospect_query(has_shortlist=True, **bad)
