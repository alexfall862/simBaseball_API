"""
Positional familiarity and in-season practice (services/familiarity.py,
docs/position_familiarity.md).

Pure rules always run. Database scenarios run against SIMBB_TEST_DATABASE_URL
(a copy of the league database with migrations/season2_position_familiarity.sql
applied) inside one transaction that is rolled back; skipped otherwise.
"""
import os

import pytest

from player_engine.constants import ALL_ABILITIES, PITCH_SLOTS, PITCH_SUB_ABILITIES
from player_engine.player_progression import GRADE_LADDER, _progress_row, shifted_delta, attr_uniform
from services import familiarity as fam
from services.training_camp import replay_delta


def _settings(intensity=1.0, **cfg):
    return fam.settings_from_config({"familiarity_intensity": str(intensity), **cfg})


# ── pure rules ─────────────────────────────────────────────────────────

def test_level_table_is_ordered():
    s = _settings()
    lines = [s.levels[l].line for l in (3, 5, 6, 7, 8, 9)]
    caps = [s.levels[l].cap for l in (1, 3, 5, 6, 7, 8, 9)]
    assert lines == sorted(lines) and caps == sorted(caps)
    assert all(s.levels[l].line <= s.levels[l].cap for l in s.levels)
    # a college career cannot max a player out for the pros
    assert s.levels[3].cap < s.levels[9].line


def test_transfer_never_exceeds_the_source_and_never_reaches_catcher_cheaply():
    for src, row in fam.TRANSFER.items():
        assert src not in row
        assert all(0 < v < 1 for v in row.values())
        if src != "c":
            assert row["c"] <= 0.10
    eff = fam.effective({"ss": 80.0})
    assert eff["ss"] == 80.0
    assert eff["sb"] == pytest.approx(68.0) and eff["tb"] == pytest.approx(60.0)
    assert eff["c"] == pytest.approx(8.0)
    # own score wins when it is higher than anything transferred
    assert fam.effective({"ss": 80.0, "cf": 70.0})["cf"] == 70.0


def test_transfer_override_from_config_changes_effective_and_penalty():
    s = _settings(1.0, familiarity_transfer_ss_sb="0.5", familiarity_transfer_cf_lf="1.7",
                  familiarity_transfer_lf_cf="junk")
    assert s.transfer["ss"]["sb"] == 0.5
    assert s.transfer["cf"]["lf"] == 1.0                      # clamped to 0..1
    assert s.transfer["lf"]["cf"] == fam.TRANSFER["lf"]["cf"]  # unreadable: default kept
    assert fam.TRANSFER["ss"]["sb"] == 0.85                   # defaults are not mutated
    assert fam.effective({"ss": 80.0}, s.transfer)["sb"] == pytest.approx(40.0)
    assert fam.effective({"ss": 80.0})["sb"] == pytest.approx(68.0)
    assert fam.penalties({"ss": 80.0}, 9, s)["sb"] > fam.penalties({"ss": 80.0}, 9, _settings(1.0))["sb"]
    assert _settings().transfer is not _settings().transfer   # each Settings owns its copy


def test_penalty_is_never_a_bonus_and_scales_with_intensity():
    full = _settings(1.0)
    master = {p: 100.0 for p in fam.POSITIONS}
    assert all(v == 0.0 for v in fam.penalties(master, 9, full).values())
    pen = fam.penalties({"ss": 100.0}, 9, full)
    assert all(0.0 <= v <= 1.0 for v in pen.values())
    assert pen["ss"] == 0.0 and pen["dh"] == 0.0
    assert pen["c"] == pytest.approx((75 - 10) / 75 * fam.SEVERITY["c"], abs=1e-3)
    quarter = fam.penalties({"ss": 100.0}, 9, _settings(0.25))
    assert quarter["c"] == pytest.approx(pen["c"] * 0.25, abs=1e-3)
    assert all(v == 0.0 for v in fam.penalties({"ss": 100.0}, 9, _settings(0.0)).values())
    # the lineup offset is the same information, never positive
    assert all(v <= 0 for v in fam.xp_mod_from_penalty(pen, 0.25).values())


def test_penalty_is_relative_to_the_level():
    s = _settings(1.0)
    college_senior = {"ss": 55.0}
    assert fam.penalties(college_senior, 3, s)["ss"] == 0.0     # ready for college
    assert fam.penalties(college_senior, 5, s)["ss"] == 0.0     # and for A-ball
    assert fam.penalties(college_senior, 9, s)["ss"] > 0.0      # not for MLB
    assert all(v == 0.0 for v in fam.penalties({}, 1, s).values())  # HS: no line


def test_per_level_intensity_override():
    s = _settings(0.25, familiarity_intensity_9="1")
    assert s.intensity_for(9) == 1.0 and s.intensity_for(8) == 0.25
    assert s.any_penalty
    assert not _settings(0.0).any_penalty


def test_gain_has_diminishing_returns_and_respects_the_cap():
    cap, games = 65.0, 120.0
    season = fam.gain(45.0, cap, games, games, 24)
    assert season == pytest.approx(cap - (cap - 45.0) * (1 - fam.SEASON_CLOSURE))
    assert 45.0 < fam.gain(45.0, cap, 10, games, 24) < season < cap
    assert fam.gain(70.0, cap, games, games, 24) == 70.0        # above the cap: untouched
    assert fam.gain(45.0, cap, 0, games, 24) == 45.0
    # younger players learn faster, older slower
    young, prime, old = (fam.gain(45.0, cap, 30, games, a) for a in (20, 25, 34))
    assert young > prime > old


def test_decay_grows_with_idle_seasons():
    assert fam.decay_value(80.0, 0) == 80.0 and fam.decay_value(80.0, 1) == 80.0
    v = 80.0
    for idle in range(2, 7):                                      # six idle seasons: five decays
        nxt = fam.decay_value(v, idle)
        assert nxt < v
        v = nxt
    assert 0.50 * 80 < v < 0.60 * 80                              # a bit over half is left
    # dabbling fades proportionally faster than mastery
    assert fam.decay_value(10.0, 6) / 10.0 < fam.decay_value(90.0, 6) / 90.0
    assert fam.decay_value(0.5, 6) == 0.0


def test_tiers():
    s = _settings()
    assert fam.tier(80.0, 9, s) == "Proficient"
    assert fam.tier(60.0, 9, s) == "Capable"
    assert fam.tier(35.0, 9, s) == "Learning"
    assert fam.tier(10.0, 9, s) == "Unfamiliar"
    assert fam.tier(26.0, 1, s) == "Proficient"                  # HS is judged on the college line


def test_synthetic_amateur_experience():
    assert fam.synth_amateur(123, "Position") == fam.synth_amateur(123, "Position")   # reproducible
    primaries = {}
    for pid in range(4000):
        exp = fam.synth_amateur(pid, "Position")
        assert all(0 < v <= 30 for v in exp.values())
        top = max((p for p in exp if p != "p"), key=exp.get)
        primaries[top] = primaries.get(top, 0) + 1
    assert set(primaries) == set(fam.FIELD_POSITIONS)             # not exclusive
    premium = primaries["ss"] + primaries["cf"] + primaries["c"]
    assert 0.55 < premium / 4000 < 0.80                            # but tends to SS / CF / C
    pitchers = [fam.synth_amateur(pid, "Pitcher") for pid in range(2000)]
    assert all("p" in e and e["p"] >= 20 for e in pitchers)
    assert 0.5 < sum(1 for e in pitchers if len(e) > 1) / 2000 < 0.7
    # a known best position pulls the primary toward it
    hits = sum(1 for pid in range(2000) if max(fam.synth_amateur(pid, "Position", "fb"), key=fam.synth_amateur(pid, "Position", "fb").get) == "fb")
    assert hits > 2000 * 0.10


def test_backfill_seed_by_usage_share():
    seeded = fam.seed_from_usage({"ss": 60.0, "sb": 25.0, "tb": 15.0, "dh": 40.0}, 100.0)
    assert seeded["ss"] == 100.0
    assert seeded["sb"] == pytest.approx(64.55, abs=0.01)
    assert seeded["tb"] == pytest.approx(50.0, abs=0.01)
    assert "dh" not in seeded
    assert fam.seed_from_usage({}, 100.0) == {}


def test_listed_position_mapping_and_default_attr():
    assert fam.listed_to_position("sp", "Pitcher") == "p"
    assert fam.listed_to_position("rp", "Pitcher") == "p"
    assert fam.listed_to_position("ss", "Position") == "ss"
    assert fam.listed_to_position("dh", "Position") is None
    assert fam.listed_to_position(None, "Pitcher") == "p"
    pots = {f"{a}_pot": "C" for a in ALL_ABILITIES}
    pots["eye_pot"] = "A"
    assert fam.default_practice_attr("Position", pots, 7) == "eye"
    assert fam.default_practice_attr("Pitcher", pots, 7) in fam._PITCHER_ABILITIES
    assert fam.default_practice_attr("Pitcher", pots, 7) == fam.default_practice_attr("Pitcher", pots, 7)


def test_game_credits_from_engine_results():
    lv = fam.LevelCfg(75.0, 100.0, 162.0)
    results = [
        {"game_id": 1, "stats": {"fielders": {
            "10_ss": {"innings": 9}, "11_cf": {"innings": 2}, "12_p": {"innings": 6},
            "13_p": {"innings": 0}, "14_bench": {"innings": 3}, "15_dh": {"innings": 9}}}},
        {"game_id": 2, "result": {"stats": {"fielders": {"10_ss": {"innings": 9}}}}},
        {"game_id": 3, "stats": {"fielders": {"10_ss": {"innings": 9}}}},      # all-star: ignored
    ]
    credits, active = fam.credits_from_results(results, lv, {3: "allstar"})
    assert credits[10] == {"ss": 2.0}
    assert credits[11]["cf"] == pytest.approx(2 / 9)
    assert (10, "ss") in active and (11, "cf") not in active       # two innings is not "played"
    unit = 162.0 / fam.PITCHER_UNITS_PER_SEASON
    assert credits[12]["p"] == pytest.approx((1 + 6 / 9) * unit)
    assert credits[13]["p"] == pytest.approx(unit)                 # a reliever's out still counts
    assert (13, "p") in active
    assert 14 not in credits and 15 not in credits
    # newer engine builds send outs: two outs is 2/3 of an inning, not 0
    credits2, _ = fam.credits_from_results(
        [{"game_id": 4, "stats": {"fielders": {"16_cf": {"innings": 0, "outs": 2},
                                               "17_p": {"innings": 0, "outs": 2}}}}], lv)
    assert credits2[16]["cf"] == pytest.approx(2 / 27)
    assert credits2[17]["p"] == pytest.approx((1 + 2 / 27) * unit)
    # a season of starting and a season of relieving are worth about the same
    starter = 30 * (1 + 6 / 9) * unit
    reliever = 60 * (1 + 1 / 9) * unit
    assert 0.6 < starter / reliever < 1.4 and 0.8 * 162 < starter < 1.6 * 162


# ── in-season attribute practice on the progression die ────────────────

def _fake_cache():
    cache = {}
    for i, g in enumerate(GRADE_LADDER):
        for age in range(16, 51):
            cache[(g, age)] = ((-2.0 + 0.1 * i, 1.0 + 0.3 * i, 4.0 + 0.5 * i) if age < 29
                               else (-3.0, -0.5, 1.0))
    return cache


def _fake_player(pid, age, grade="C"):
    p = {"id": pid, "age": age}
    for a in ALL_ABILITIES:
        p[f"{a}_base"], p[f"{a}_pot"] = 40.0, grade
    for s in PITCH_SLOTS:
        for sub in PITCH_SUB_ABILITIES:
            p[f"{s}_{sub}_base"], p[f"{s}_{sub}_pot"] = 40.0, grade
    return p


def test_shifted_delta_interpolates_and_clamps():
    cache = _fake_cache()
    u = 0.37
    d0, d1 = shifted_delta(cache, "C", 22, u, 0.0), shifted_delta(cache, "C", 22, u, 1.0)
    assert d1 == shifted_delta(cache, "C+", 22, u, 0.0)             # one full step is the next grade
    assert shifted_delta(cache, "C", 22, u, 0.25) == pytest.approx(d0 + 0.25 * (d1 - d0))
    assert shifted_delta(cache, "A+", 22, u, 1.0) == shifted_delta(cache, "A+", 22, u, 0.0)   # top of ladder
    assert shifted_delta(cache, "C", 99, u, 0.5) is None and shifted_delta(cache, None, 22, u) is None


def test_practice_moves_only_its_own_attribute_and_never_down():
    cache = _fake_cache()
    ly, age = 4, 21
    for pid in range(300):
        base = _progress_row(_fake_player(pid, age), age + 1, cache, ly)
        half = _progress_row(_fake_player(pid, age), age + 1, cache, ly, practice={"eye": 0.5})
        full = _progress_row(_fake_player(pid, age), age + 1, cache, ly, practice={"eye": 1.0})
        assert base["eye_base"] <= half["eye_base"] <= full["eye_base"]
        assert {k: v for k, v in base.items() if k != "eye_base"} == {k: v for k, v in full.items() if k != "eye_base"}
    # a full season on one attribute equals progressing it one grade higher
    pid = 42
    full = _progress_row(_fake_player(pid, age), age + 1, cache, ly, practice={"eye": 1.0})
    higher = _fake_player(pid, age)
    higher["eye_pot"] = "C+"
    assert full["eye_base"] == pytest.approx(_progress_row(higher, age + 1, cache, ly)["eye_base"])
    # a pitch slot moves all four of its components
    pitch = _progress_row(_fake_player(pid, age), age + 1, cache, ly, practice={"pitch1": 1.0})
    base = _progress_row(_fake_player(pid, age), age + 1, cache, ly)
    assert all(pitch[f"pitch1_{s}_base"] >= base[f"pitch1_{s}_base"] for s in PITCH_SUB_ABILITIES)
    assert pitch["pitch2_pacc_base"] == base["pitch2_pacc_base"]


def test_camp_stacks_on_top_of_practice():
    cache = _fake_cache()
    ly, pid, age = 4, 777, 21
    practised = _progress_row(_fake_player(pid, age), age + 1, cache, ly, practice={"power": 0.5})
    d = replay_delta(ly, pid, "power_base", age + 1, "C", "B-", cache, practice_steps=0.5)   # +2 steps
    u = attr_uniform(ly, pid, "power_base")
    assert practised["power_base"] + d == pytest.approx(40.0 + shifted_delta(cache, "C", age + 1, u, 2.5))
    assert d >= 0
    # with no practice the replay is unchanged from before
    plain = replay_delta(ly, pid, "power_base", age + 1, "C", "B-", cache)
    assert plain == pytest.approx(shifted_delta(cache, "B-", age + 1, u) - shifted_delta(cache, "C", age + 1, u))


# ── database scenarios ────────────────────────────────────────────────

DB_URL = os.getenv("SIMBB_TEST_DATABASE_URL")
db_only = pytest.mark.skipif(not DB_URL, reason="SIMBB_TEST_DATABASE_URL not set")


@pytest.fixture
def ctx():
    from sqlalchemy import create_engine, text
    eng = create_engine(DB_URL, pool_pre_ping=True)
    with eng.connect() as conn:
        tx = conn.begin()
        try:
            if not fam.is_installed(conn):
                pytest.skip("migrations/season2_position_familiarity.sql is not applied")
            season = conn.execute(text("SELECT season FROM timestamp_state")).scalar()
            ly = conn.execute(text("SELECT id FROM league_years WHERE league_year = :y"), {"y": season}).scalar()
            # start from a clean slate inside the transaction
            for t in ("player_position_experience", "player_practice",
                      "player_practice_attr_weeks", "familiarity_runs"):
                conn.execute(text(f"DELETE FROM {t}"))
            yield conn, int(ly), int(season)
        finally:
            tx.rollback()


def _set_cfg(conn, key, value):
    from sqlalchemy import text
    conn.execute(text("""INSERT INTO league_config (config_key, config_value) VALUES (:k, :v)
                         ON DUPLICATE KEY UPDATE config_value = VALUES(config_value)"""),
                 {"k": key, "v": str(value)})


def _mlb_position_player(conn):
    from sqlalchemy import text
    row = conn.execute(text("""
        SELECT c.playerID, cts.orgID, p.age FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        JOIN simbbPlayers p ON p.id = c.playerID
        LEFT JOIN player_injury_state pis ON pis.player_id = p.id
        WHERE c.isFinished = 0 AND c.current_level = 9 AND p.ptype = 'Position'
          AND COALESCE(pis.status, 'healthy') = 'healthy'
        ORDER BY c.playerID LIMIT 1""")).first()
    if not row:
        pytest.skip("needs an MLB position player")
    return int(row[0]), int(row[1]), int(row[2])


@db_only
def test_backfill_seeds_everyone_once(ctx):
    from sqlalchemy import text
    conn, ly, season = ctx
    out = fam.backfill(conn)
    total = conn.execute(text("SELECT COUNT(*) FROM simbbPlayers")).scalar()
    seeded = conn.execute(text(
        "SELECT COUNT(DISTINCT player_id) FROM player_position_experience WHERE familiarity > 0")).scalar()
    assert seeded == total
    assert out["players_from_stats"] + out["players_from_listed_position"] + out["players_synthetic"] == total
    hi, lo = conn.execute(text(
        "SELECT MAX(familiarity), MIN(familiarity) FROM player_position_experience")).first()
    assert float(hi) == 100.0 and float(lo) > 0.0
    assert fam.backfill(conn) == {"already_ran": True, "run_key": "backfill"}
    again = fam.backfill(conn, force=True)                # catch-up only fills players without rows
    assert again["rows_written"] == 0 and again["players_already_seeded"] == total


@db_only
def test_missing_rows_are_neutral_and_intensity_gates_the_penalty(ctx):
    conn, ly, season = ctx
    pid, org, _age = _mlb_position_player(conn)
    _set_cfg(conn, "familiarity_intensity", 1)
    pen, xp = fam.payload_mods(conn, [pid], 9)
    assert all(v == 0.0 for v in pen[pid].values())       # never seeded: no silent full penalty
    fam._write_rows(conn, [{"pid": pid, "pos": "ss", "fam": 100.0, "year": season}])
    pen, xp = fam.payload_mods(conn, [pid], 9)
    assert pen[pid]["ss"] == 0.0 and pen[pid]["c"] > 0.8 and xp[pid]["c"] < 0
    _set_cfg(conn, "familiarity_intensity", 0)
    pen, _ = fam.payload_mods(conn, [pid], 9)
    assert all(v == 0.0 for v in pen[pid].values())


@db_only
def test_game_accrual_starts_from_transfer_and_stops_at_the_cap(ctx):
    conn, ly, season = ctx
    pid, org, _age = _mlb_position_player(conn)
    fam._write_rows(conn, [{"pid": pid, "pos": "ss", "fam": 90.0, "year": season - 3}])
    results = [{"game_id": 1, "stats": {"fielders": {f"{pid}_tb": {"innings": 9}}}}]
    out = fam.accrue_from_results(conn, results, ly, 9)
    assert out["players"] == 1
    own, last = fam._load_detail(conn, [pid])
    assert 90 * 0.75 < own[pid]["tb"] < 100               # started from the SS transfer, not from zero
    assert last[pid]["tb"] == season and last[pid]["ss"] == season - 3
    # all-star games earn nothing; a level with no games earns nothing
    before = own[pid]["tb"]
    fam.accrue_from_results(conn, results, ly, 9, {1: "allstar"})
    assert fam._load_detail(conn, [pid])[0][pid]["tb"] == before
    assert "skipped" in fam.accrue_from_results(conn, results, ly, 1)


@db_only
def test_weekly_practice_runs_once_and_follows_the_player(ctx):
    from sqlalchemy import text
    conn, ly, season = ctx
    pid, org, _age = _mlb_position_player(conn)
    fam._write_rows(conn, [{"pid": pid, "pos": "ss", "fam": 80.0, "year": season}])
    fam.set_practice(conn, org, ly, pid, position_code="cf", attr="eye")
    out = fam.run_weekly_practice(conn, ly, 1)
    assert out["players"] > 0 and out["attr_credits"] > 0
    assert fam.run_weekly_practice(conn, ly, 1)["already_ran"] is True
    assert "skipped" in fam.run_weekly_practice(conn, ly, 99)
    own, last = fam._load_detail(conn, [pid])
    assert own[pid]["cf"] > 80 * 0.5 and last[pid]["cf"] == season
    assert fam.practice_fractions(conn, ly)[pid]["eye"] == pytest.approx(1 / fam.league_year_info(conn, ly)[1])
    # switching attribute: next week's credit goes to the new one, the old credit stays
    fam.set_practice(conn, org, ly, pid, attr="power")
    fam.run_weekly_practice(conn, ly, 2)
    fr = fam.practice_fractions(conn, ly)[pid]
    assert fr["eye"] == fr["power"] > 0
    row = conn.execute(text("SELECT position_code, source FROM player_practice WHERE player_id = :p AND league_year_id = :ly"),
                       {"p": pid, "ly": ly}).first()
    assert tuple(row) == ("cf", "user")
    # a new org: the old org's picks no longer apply; an automatic pick takes over
    conn.execute(text("UPDATE player_practice SET org_id = -1 WHERE player_id = :p AND league_year_id = :ly"),
                 {"p": pid, "ly": ly})
    fam.run_weekly_practice(conn, ly, 3)
    row = conn.execute(text("SELECT org_id, source FROM player_practice WHERE player_id = :p AND league_year_id = :ly"),
                       {"p": pid, "ly": ly}).first()
    assert tuple(row) == (org, "auto")
    assert sum(fam.practice_fractions(conn, ly)[pid].values()) == pytest.approx(3 / fam.league_year_info(conn, ly)[1])


@db_only
def test_set_practice_validation(ctx):
    conn, ly, season = ctx
    pid, org, _age = _mlb_position_player(conn)
    with pytest.raises(ValueError):
        fam.set_practice(conn, org, ly, pid, position_code="dh")
    with pytest.raises(ValueError):
        fam.set_practice(conn, org, ly, pid, attr="telekinesis")
    with pytest.raises(ValueError):
        fam.set_practice(conn, org + 100000, ly, pid, position_code="ss")
    out = fam.set_practice(conn, org, ly, pid, position_code="ss")
    assert out["position_code"] == "ss" and out["attr"] is None
    out = fam.set_practice(conn, org, ly, pid, attr="eye")          # absent keys are left alone
    assert out["position_code"] == "ss" and out["attr"] == "eye"
    view = fam.org_practice(conn, org, ly)
    me = next(p for p in view["players"] if p["player_id"] == pid)
    assert me["practice_position"] == "ss" and me["practice_attr"] == "eye"


@db_only
def test_camp_drill_is_flat_capped_and_one_shot(ctx):
    from sqlalchemy import text
    conn, ly, season = ctx
    pid, org, age = _mlb_position_player(conn)
    conn.execute(text("DELETE FROM training_camp_runs WHERE league_year_id = :ly"), {"ly": ly})
    fam._write_rows(conn, [{"pid": pid, "pos": "ss", "fam": 80.0, "year": season - 1}])
    fam.set_practice(conn, org, ly, pid, camp_position="cf")
    out = fam.apply_camp_drills(conn, ly)
    assert out["applied"] == 1
    own, last = fam._load_detail(conn, [pid])
    assert own[pid]["cf"] == pytest.approx(80 * 0.5 + 12 * fam.age_mult(age), abs=0.01)
    assert last[pid]["cf"] == season
    assert fam.apply_camp_drills(conn, ly)["already_ran"] is True


@db_only
def test_decay_by_last_active_season(ctx):
    conn, ly, season = ctx
    pid, org, _age = _mlb_position_player(conn)
    fam._write_rows(conn, [
        {"pid": pid, "pos": "ss", "fam": 90.0, "year": season},        # played this season
        {"pid": pid, "pos": "sb", "fam": 60.0, "year": season - 1},    # one idle season: untouched
        {"pid": pid, "pos": "tb", "fam": 60.0, "year": season - 2},    # two: 5% + 1
        {"pid": pid, "pos": "fb", "fam": 60.0, "year": season - 6},    # six: 15% + 1
        {"pid": pid, "pos": "lf", "fam": 40.0, "year": None},          # no clock yet: starts now
    ])
    out = fam.apply_decay(conn, ly)
    assert out["rows_decayed"] == 2 and out["clocks_started"] == 1
    own, last = fam._load_detail(conn, [pid])
    assert own[pid]["ss"] == 90.0 and own[pid]["sb"] == 60.0 and own[pid]["lf"] == 40.0
    assert own[pid]["tb"] == pytest.approx(fam.decay_value(60.0, 2))
    assert own[pid]["fb"] == pytest.approx(fam.decay_value(60.0, 6))
    assert last[pid]["lf"] == season and last[pid]["fb"] == season - 6
    assert fam.apply_decay(conn, ly)["already_ran"] is True


@db_only
def test_fog_of_war_view(ctx):
    conn, ly, season = ctx
    pid, org, _age = _mlb_position_player(conn)
    fam._write_rows(conn, [{"pid": pid, "pos": "ss", "fam": 88.0, "year": season}])
    mine = fam.player_view(conn, pid, org)
    theirs = fam.player_view(conn, pid, org + 100000)
    anon = fam.player_view(conn, pid)
    assert mine["exact"] and mine["positions"][0]["familiarity"] == 88.0
    for v in (theirs, anon):
        assert not v["exact"] and v["ready_line"] is None
        assert all(set(r) == {"position_code", "label", "tier", "played"} for r in v["positions"])
    assert [r["tier"] for r in theirs["positions"]] == [r["tier"] for r in mine["positions"]]


@db_only
def test_admin_config_round_trip(ctx):
    conn, ly, season = ctx
    out = fam.set_admin_config(conn, {"intensity": 0.5, "levels": [
        {"level": 9, "ready_line": 70, "intensity_override": 1}]})
    s = fam.load_settings(conn)
    assert s.intensity == 0.5 and s.levels[9].line == 70 and s.intensity_for(9) == 1.0
    fam.set_admin_config(conn, {"levels": [{"level": 9, "intensity_override": None}]})
    assert fam.load_settings(conn).intensity_for(9) == 0.5
    with pytest.raises(ValueError):
        fam.set_admin_config(conn, {"intensity": 1.5})
    assert fam.admin_status(conn, ly)["installed"] is True


@db_only
def test_admin_transfer_round_trip(ctx):
    conn, ly, season = ctx
    out = fam.set_admin_config(conn, {"transfer": {"ss": {"sb": 0.6, "tb": 0.75}, "c": {"fb": 0.4}}})
    assert out["transfer"]["ss"]["sb"] == 0.6 and out["transfer"]["c"]["fb"] == 0.4
    assert out["transfer_overrides"] == ["c>fb", "ss>sb"]      # ss>tb equals the default: not stored
    assert out["transfer_default"]["ss"]["sb"] == 0.85
    fam.set_admin_config(conn, {"transfer": {"ss": {"sb": None}}})
    assert fam.load_settings(conn).transfer["ss"]["sb"] == 0.85
    assert fam.admin_config(conn)["transfer_overrides"] == ["c>fb"]
    for bad in ({"ss": {"ss": 0.5}}, {"xx": {"sb": 0.5}}, {"ss": {"sb": 1.5}}, {"ss": {"dh": 0.5}}):
        with pytest.raises(ValueError):
            fam.set_admin_config(conn, {"transfer": bad})
    assert fam.set_admin_config(conn, {"transfer_reset": True})["transfer_overrides"] == []
