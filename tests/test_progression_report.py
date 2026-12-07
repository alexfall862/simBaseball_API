"""
Unit tests for the progression report / roster explorer helpers
(services/progression_report.py). Pure functions, no database.

Run:  python -m pytest tests/test_progression_report.py
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.progression_report import (  # noqa: E402
    BASE_COLS,
    TAG_RULES,
    derive_row,
    filter_rows,
    mean_grade,
    movers,
    org_kind,
    relevant_cols,
    score_cohorts,
    sort_rows,
    summarize,
    tag_row,
    to_csv,
)


def snap(pid, raw, bases, *, age=24, level=9, ptype="Position", dovr=50, pots=None):
    return {"player_id": pid, "age": age, "level": level, "org_id": None, "ptype": ptype,
            "raw_ovr": raw, "displayovr": dovr,
            "attrs": {"bases": bases, "pots": pots or {}}}


def make(pid, pre_raw, post_raw, *, age=24, level=9, ptype="Position", attr_moves=None,
         org=1, cur_org=1, pots=None, dovr=(50, 50), retired=None):
    pre_b = {c: 50.0 for c in BASE_COLS}
    post_b = dict(pre_b)
    for k, d in (attr_moves or {}).items():
        post_b[f"{k}_base"] = 50.0 + d
    meta = {"name": f"P{pid}", "pos": "ss" if ptype == "Position" else "sp",
            "season_org_id": org, "season_org": f"O{org}" if org else None, "season_level": level,
            "cur_org_id": cur_org, "cur_org": f"O{cur_org}" if cur_org else None, "cur_level": level,
            "retired": retired}
    return derive_row(snap(pid, pre_raw, pre_b, age=age - 1, level=level, ptype=ptype, dovr=dovr[0]),
                      snap(pid, post_raw, post_b, age=age, level=level, ptype=ptype, dovr=dovr[1], pots=pots),
                      meta)


def finish(rows):
    score_cohorts(rows)
    for r in rows:
        r["tags"] = tag_row(r)
    return rows


# ── relevance and grades ──────────────────────────────────────────────────

def test_relevant_cols_split_by_ptype():
    pitch = set(relevant_cols("Pitcher"))
    pos = set(relevant_cols("Position"))
    assert "pendurance_base" in pitch and "pitch1_pbrk_base" in pitch and "pthrowpower_base" in pitch
    assert "contact_base" in pos and "catchframe_base" in pos
    assert not pitch & pos
    assert pitch | pos == set(BASE_COLS)


def test_mean_grade():
    assert mean_grade(["A", "A", "A"]) == "A"
    assert mean_grade(["C", "B"]) in ("C+", "B-")
    assert mean_grade([None, "x"]) is None


# ── derive_row ────────────────────────────────────────────────────────────

def test_derive_row_deltas_and_top_attrs():
    r = make(1, 40.0, 43.5, attr_moves={"power": 12, "speed": -3, "pendurance": 20})
    assert r["delta"] == 3.5
    assert r["top_gain_attr"] == "power" and r["top_gain"] == 12
    assert r["top_loss_attr"] == "speed" and r["top_loss"] == -3
    # a pitching attribute does not count for a position player
    assert r["n_up"] == 1 and r["n_down"] == 1
    assert len(r["deltas"]) == len(BASE_COLS)


def test_derive_row_missing_raw():
    r = make(2, None, 40.0)
    assert r["delta"] is None


def test_derive_row_potential_uses_relevant_attrs():
    pots = {c[:-5] + "_pot": ("A" if c in relevant_cols("Pitcher") else "F") for c in BASE_COLS}
    r = make(3, 40, 41, ptype="Pitcher", pots=pots)
    assert r["pot"] == "A"


# ── cohorts and tags ──────────────────────────────────────────────────────

def test_cohort_z_and_breakout():
    rows = [make(i, 40, 40 + d, age=25) for i, d in enumerate([0, 0.5, -0.5, 0.2, -0.2, 0.1, -0.1, 0, 0, 6])]
    finish(rows)
    star = rows[-1]
    assert star["z"] > 2 and "breakout" in star["tags"]
    assert all("breakout" not in r["tags"] for r in rows[:-1])


def test_cohorts_separate_by_age_and_level():
    rows = finish([make(1, 40, 45, age=20), make(2, 40, 41, age=30), make(3, 40, 41, age=30, level=8)])
    # alone in their cohort -> z 0
    assert [r["z"] for r in rows] == [0.0, 0.0, 0.0]


def test_tag_rules():
    r = make(1, 40, 45, age=34, attr_moves={"power": 16, "contact": -11}, dovr=(40, 60))
    r["z"] = 0.0
    tags = tag_row(r)
    assert {"attr_spike", "attr_crater", "late_bloomer", "dovr_jump"} <= set(tags)
    old = make(2, 50, 45, age=35)
    old["z"] = 0.0
    assert "steep_decline" in tag_row(old)
    pots = {c[:-5] + "_pot": "B" for c in BASE_COLS}
    kid = make(3, 30, 30, age=20, pots=pots)
    kid["z"] = -1.5
    assert "prospect_stall" in tag_row(kid)
    assert set(TAG_RULES) >= {"breakout", "collapse", "prospect_stall"}


# ── filters, sort, summary, movers ────────────────────────────────────────

@pytest.fixture
def rows():
    return finish([
        make(1, 40, 44, age=22, org=1, cur_org=2),
        make(2, 50, 49, age=31, org=1, cur_org=None),
        make(3, 30, 33, age=19, level=3, org=100, cur_org=100),
        make(4, 45, 46, age=27, ptype="Pitcher", org=2, cur_org=2, retired="unsigned"),
    ])


def test_filter_basis_org(rows):
    assert {r["player_id"] for r in filter_rows(rows, {"org_id": "1"})} == {1, 2}
    assert {r["player_id"] for r in filter_rows(rows, {"org_id": "2", "basis": "current"})} == {1, 4}


def test_org_kind():
    assert [org_kind(x) for x in (None, 1, 30, 31, 200, 339, 340, 341)] == \
        ["none", "pro", "pro", "college", "college", "amateur", "amateur", "college"]


def test_filter_multi_values(rows):
    ids = lambda p: {r["player_id"] for r in filter_rows(rows, p)}  # noqa: E731
    assert ids({"org_id": "1,100"}) == {1, 2, 3}
    assert ids({"org_kind": "college"}) == {3}
    assert ids({"org_kind": "pro,college"}) == {1, 2, 3, 4}
    assert ids({"org_kind": "none", "basis": "current"}) == {2}
    assert ids({"org_kind": "pro", "level": "3,9"}) == {1, 2, 4}
    assert ids({"ptype": "Pitcher,Position"}) == {1, 2, 3, 4}
    assert ids({"pos": "SP"}) == {4}
    assert ids({"org_id": ["1", "2"]}) == {1, 2, 4}
    with pytest.raises(ValueError):
        filter_rows(rows, {"org_kind": "nfl"})
    with pytest.raises(ValueError):
        filter_rows(rows, {"level": "x"})


def test_filter_tag_any_and_pot_set():
    rs = finish([make(1, 40, 45, age=34, attr_moves={"power": 16}),
                 make(2, 50, 44, age=35),
                 make(3, 40, 40, pots={c[:-5] + "_pot": "B" for c in BASE_COLS})])
    ids = lambda p: {r["player_id"] for r in filter_rows(rs, p)}  # noqa: E731
    assert ids({"tag": "attr_spike"}) == {1}
    assert ids({"tag": "attr_spike,steep_decline"}) == {1, 2}
    assert ids({"pot": "B"}) == {3}
    assert ids({"pot": "A,B"}) == {3}
    assert ids({"pot": "A"}) == set()


def test_filter_misc(rows):
    assert [r["player_id"] for r in filter_rows(rows, {"level": "3"})] == [3]
    assert {r["player_id"] for r in filter_rows(rows, {"level": "3,9"})} == {1, 2, 3, 4}
    assert [r["player_id"] for r in filter_rows(rows, {"ptype": "Pitcher"})] == [4]
    assert [r["player_id"] for r in filter_rows(rows, {"retired": "1"})] == [4]
    assert {r["player_id"] for r in filter_rows(rows, {"age_min": "20", "age_max": "30"})} == {1, 4}
    assert [r["player_id"] for r in filter_rows(rows, {"delta_min": "3.5"})] == [1]
    assert [r["player_id"] for r in filter_rows(rows, {"q": "p3"})] == [3]
    with pytest.raises(ValueError):
        filter_rows(rows, {"age_min": "abc"})


def test_sort_rows(rows):
    assert [r["player_id"] for r in sort_rows(rows, "delta", True)] == [1, 3, 4, 2]
    assert [r["player_id"] for r in sort_rows(rows, "age", False)] == [3, 1, 4, 2]
    with pytest.raises(ValueError):
        sort_rows(rows, "nope", True)


def test_summarize_groups(rows):
    s = summarize(rows, "org")
    assert s["overall"]["n"] == 4
    assert s["overall"]["mean_delta"] == pytest.approx((4 - 1 + 3 + 1) / 4, abs=0.01)
    by = {g["label"]: g for g in s["groups"]}
    assert by["O1"]["n"] == 2 and by["O1"]["best"]["player_id"] == 1 and by["O1"]["worst"]["player_id"] == 2
    s2 = summarize(rows, "org", basis="current")
    assert "No org" in {g["label"] for g in s2["groups"]}
    assert summarize(rows, "age_band")["groups"]
    kinds = {g["label"]: g["n"] for g in summarize(rows, "org_kind")["groups"]}
    assert kinds == {"Pro org": 3, "College program": 1}
    with pytest.raises(ValueError):
        summarize(rows, "bogus")


def test_attribute_profile_counts_relevant_only():
    rs = finish([make(1, 40, 41, attr_moves={"power": 4}),
                 make(2, 40, 41, ptype="Pitcher", attr_moves={"power": 10, "pendurance": 2})])
    prof = {a["attr"]: a for a in summarize(rs)["attributes"]}
    assert prof["power"]["n"] == 1 and prof["power"]["mean"] == 4
    assert prof["pendurance"]["n"] == 1 and prof["pendurance"]["mean"] == 2


def test_movers(rows):
    m = movers(rows, n=2)
    assert [r["player_id"] for r in m["gainers"]] == [1, 3]
    assert [r["player_id"] for r in m["losers"]] == [2, 4]
    assert all("deltas" not in r for r in m["gainers"])
    with pytest.raises(ValueError):
        movers(rows, by="bogus")


def test_movers_single_attribute():
    rs = finish([make(1, 40, 41, attr_moves={"power": 9, "speed": -7}), make(2, 40, 40, attr_moves={"eye": 3})])
    m = movers(rs, n=5)
    assert m["attr_gains"][0]["attr"] == "power" and m["attr_gains"][0]["attr_delta"] == 9
    assert m["attr_losses"][0]["attr"] == "speed"


def test_csv(rows):
    out = to_csv(rows).splitlines()
    assert out[0].startswith("player_id,name")
    assert len(out) == 5
    assert out[0].count(",") == out[1].count(",")
