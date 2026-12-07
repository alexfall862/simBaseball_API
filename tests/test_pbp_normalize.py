"""
Unit tests for services.pbp_normalize.

Runs with pytest *or* standalone (`python tests/test_pbp_normalize.py`).
Validates against the real engine sample at repo-root pbp_sample.json when
present, plus hand-built fixtures for the tricky cases (malformed Error List,
"None" sentinels, baserunning actions, dangling at-bats, the read allowlist).
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import pbp_normalize as N  # noqa: E402

SAMPLE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pbp_sample.json"
)


# --------------------------------------------------------------------------- #
# Low-level cleaners
# --------------------------------------------------------------------------- #

def test_none_to_null_sentinels():
    assert N.none_to_null("None") is None
    assert N.none_to_null("none") is None
    assert N.none_to_null("NONE") is None
    assert N.none_to_null("") is None
    assert N.none_to_null("single") == "single"
    assert N.none_to_null(0) == 0


def test_player_object_and_sentinel():
    assert N._player({"player_id": 5, "player_name": "Ed Foo"}) == {"id": 5, "name": "Ed Foo"}
    assert N._player("None") is None
    assert N._player(None) is None
    assert N._player({"player_name": "no id"}) is None
    assert N._player({"player_id": "12", "player_name": "Str Id"}) == {"id": 12, "name": "Str Id"}


def test_parse_outcomes():
    assert N.parse_outcomes("['Ball', 'Looking', 'Fastball']") == {
        "result": "Ball", "swing": "Looking", "pitch": "Fastball"}
    assert N.parse_outcomes("None") is None
    assert N.parse_outcomes("") is None
    # malformed -> None, never raises
    assert N.parse_outcomes("['x', unquoted]") is None


def test_parse_string_list_valid():
    assert N.parse_string_list("['home run']") == ["home run"]
    assert N.parse_string_list("[]") == []
    assert N.parse_string_list(["already", "list"]) == ["already", "list"]


def test_parse_string_list_malformed_never_raises():
    # Real engine value: unquoted tokens -> not valid Python, must degrade.
    val = "['starter Max Knox catching error!', starter Max Knox]"
    out = N.parse_string_list(val)
    assert isinstance(out, list)
    assert any("catching error" in x for x in out)


# --------------------------------------------------------------------------- #
# Read allowlist (the security boundary)
# --------------------------------------------------------------------------- #

def test_allowlist_blocks_engine_internals():
    for blocked in ("Interaction_Data", "At_Bat_Modifiers", "Timing_Diagnostics",
                    "Pre_R1", "Pre_R2", "Pre_R3", "Catch Probability"):
        assert not N._is_allowed_key(blocked), blocked
    for ok in ("Inning", "Batter", "Defensive Outcome", "On First",
               "AB_Over", "Is_Homerun"):
        assert N._is_allowed_key(ok), ok


def test_normalize_action_never_copies_internals():
    raw = {
        "ID": 1, "Inning": 1, "Inning Half": "Top", "Batter": {"player_id": 1, "player_name": "X"},
        "Interaction_Data": {"secret": 1}, "At_Bat_Modifiers": {"rng": 0.5},
        "Pre_R1": {"player_id": 9, "player_name": "Leak"},
    }
    out = N.normalize_action(raw)
    blob = json.dumps(out)
    assert "secret" not in blob and "rng" not in blob and "Leak" not in blob


# --------------------------------------------------------------------------- #
# Classification & result enum
# --------------------------------------------------------------------------- #

def test_classify_action():
    assert N.classify_action({"Is_Pickoff": True}) == "pickoff"
    assert N.classify_action({"Is_StealAttempt": True}) == "steal"
    assert N.classify_action({}) == "pitch"


def test_result_enum_pitch_variants():
    base = {"AB_Over": True, "Defensive Outcome": "out"}
    assert N._result_enum({**base, "Air or Ground": "ground"}, "pitch") == "groundout"
    assert N._result_enum({**base, "Air or Ground": "air"}, "pitch") == "flyout"
    assert N._result_enum({"AB_Over": True, "Is_Walk": True}, "pitch") == "walk"
    assert N._result_enum({"AB_Over": True, "Is_HBP": True}, "pitch") == "hbp"
    assert N._result_enum({"AB_Over": True, "Is_Strikeout": True}, "pitch") == "strikeout"
    assert N._result_enum({"AB_Over": True, "Defensive Outcome": "homerun"}, "pitch") == "home_run"
    # Non-terminal pitch has no plate result
    assert N._result_enum({"AB_Over": False, "Defensive Outcome": "None"}, "pitch") is None


def test_result_enum_baserunning():
    assert N._result_enum({"Defensive Outcome": "stolen base"}, "steal") == "stolen_base"
    assert N._result_enum({"Defensive Outcome": "caught stealing"}, "steal") == "caught_stealing"
    assert N._result_enum({"Defensive Outcome": "unsuccessful pickoff"}, "pickoff") == "unsuccessful_pickoff"


# --------------------------------------------------------------------------- #
# Descriptions
# --------------------------------------------------------------------------- #

def test_describe_home_run_with_runs():
    ab = {
        "batter": {"id": 1, "name": "Drew Hale"}, "result": "home_run",
        "rbi": 2, "result_detail": {"hit_direction": "center", "batted_ball": "solid"},
        "events": [],
    }
    desc = N.describe(ab)
    assert "Drew Hale homers" in desc
    assert "center" in desc
    assert "2 runs score" in desc


def test_describe_groundout_with_fielder():
    ab = {
        "batter": {"id": 1, "name": "Sam Vance"}, "result": "groundout",
        "rbi": 0, "result_detail": {"fielder": {"id": 9, "name": "Riley Cole"}},
        "events": [],
    }
    assert N.describe(ab) == "Sam Vance grounds out to Riley Cole."


def test_describe_with_error():
    ab = {
        "batter": {"id": 1, "name": "Jordan Park"}, "result": "single",
        "rbi": 0,
        "result_detail": {"hit_direction": "right", "batted_ball": "flare",
                          "errors": ["catching error by Max Knox"]},
        "events": [],
    }
    desc = N.describe(ab)
    assert "Jordan Park singles" in desc
    assert "catching error by Max Knox" in desc


def test_describe_dangling_caught_stealing():
    ab = {
        "batter": {"id": 1, "name": "X"}, "result": None, "rbi": 0,
        "events": [{"kind": "steal", "result": "caught_stealing",
                    "runner": {"id": 3, "name": "Casey Reed"}}],
    }
    assert N.describe(ab) == "Casey Reed is caught stealing."


# --------------------------------------------------------------------------- #
# End-to-end against the real sample
# --------------------------------------------------------------------------- #

def test_real_sample_normalizes():
    if not os.path.exists(SAMPLE_PATH):
        print("SKIP real-sample test (pbp_sample.json not found)")
        return
    raw = json.load(open(SAMPLE_PATH))
    game = N.normalize_game(raw, 999, "HOM", "AWY",
                            granularity="at_bat", include_events=True)

    assert game["schema_version"] == 2
    assert game["game_id"] == 999
    assert game["teams"] == {"home": "HOM", "away": "AWY"}
    at_bats = game["at_bats"]
    assert len(at_bats) > 0

    # Every at-bat has a non-empty description and no "None"-string leakage.
    for ab in at_bats:
        assert ab["description"] and isinstance(ab["description"], str)
        for fld in ("batted_ball", "hit_depth", "hit_direction"):
            d = ab.get("result_detail") or {}
            assert d.get(fld) != "None"

    # Events attached (guards the cur-aliasing bug); every raw action lands in
    # exactly one at-bat's event stream.
    total_events = sum(len(ab["events"]) for ab in at_bats)
    assert total_events == len(raw), f"{total_events} events != {len(raw)} raw actions"

    # Embedded events are the lean, FLAT shape (docs/EXPORT_API.md S4), not the
    # rich nested action. A pitch event must expose flat balls/strikes/pitch and
    # never the nested `count`/object `pitch` or context fields.
    pitch_ev = next(e for ab in at_bats for e in ab["events"] if e["kind"] == "pitch")
    assert set(pitch_ev.keys()) == {"kind", "balls", "strikes", "pitch", "swing", "result"}
    assert not isinstance(pitch_ev["pitch"], dict)
    base_ev = next((e for ab in at_bats for e in ab["events"]
                    if e["kind"] in ("steal", "pickoff")), None)
    if base_ev is not None:
        assert set(base_ev.keys()) == {"kind", "result", "runner"}

    # The known home run in the sample is captured.
    assert any(ab["result"] == "home_run" for ab in at_bats)

    # All three action kinds survive in the flat view.
    flat = N.normalize_game(raw, 999, "HOM", "AWY", granularity="action")["actions"]
    kinds = {a["kind"] for a in flat}
    assert {"pitch", "pickoff", "steal"} <= kinds

    # include_events=False (the module default) drops the stream.
    light = N.normalize_game(raw, 999, "HOM", "AWY", granularity="at_bat")
    assert all("events" not in ab for ab in light["at_bats"])

    print(f"OK: {len(raw)} actions -> {len(at_bats)} at-bats")
    print("   sample lines:")
    for ab in at_bats[:6]:
        print("    -", ab["description"])


# --------------------------------------------------------------------------- #
# Plays named from the engine's events (stored full record, internal view)
# --------------------------------------------------------------------------- #

FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures", "replay_game.pbz"
)


def test_v2_names_plays_from_events_and_leaks_nothing():
    """The v2 feed is built from the full stored record (ratings included).
    It must name plays from the events and copy none of the internals out."""
    if not os.path.exists(FIXTURE_PATH):
        return
    from services.pbp_codec import decode_blob

    with open(FIXTURE_PATH, "rb") as f:
        raw = decode_blob(f.read())
    assert any("Interaction_Data" in a for a in raw)        # the input does hold internals

    out = N.normalize_game(raw, 1, "HOM", "AWY", include_events=True)
    text = json.dumps(out)
    for marker in ("Interaction_Data", "At_Bat_Modifiers", "Viz", "eff_", "Play_Events",
                   "Runner_Moves", "Play_Timing", "Timing_Diagnostics", "Catch Probability",
                   "batter_speed", "fielder_field", "swing_prob", "pitch_ovr", "throw_time"):
        assert marker not in text, marker

    in_play = [ab for ab in out["at_bats"] if ab["result_detail"]]
    assert in_play and all(ab["play"] for ab in in_play)
    for ab in in_play:
        assert ab["description"] == f"{ab['batter']['name']}: {ab['play']}." or " score" in ab["description"]
    plays = {ab["play"] for ab in in_play}
    assert any(p.startswith("Grounds out, ") for p in plays)
    assert any(p.startswith(("Flies out to ", "Pops out to ")) for p in plays)
    # "flyout" now means caught. An out made on the bases after the ball dropped is "out".
    for ab in in_play:
        caught = ab["play"].startswith(("Flies out", "Pops out", "Sacrifice fly"))
        assert (ab["result"] == "flyout") == caught, (ab["result"], ab["play"])
    # At-bats with no ball in play keep the old wording.
    others = [ab for ab in out["at_bats"] if not ab["result_detail"]]
    assert others and all(ab["play"] is None for ab in others)


def test_v2_without_events_keeps_the_old_wording():
    """Games stored before the engine emitted events: no play name, old description."""
    if not os.path.exists(SAMPLE_PATH):
        return
    with open(SAMPLE_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    out = N.normalize_game(raw, 1, "HOM", "AWY")
    assert all(ab["play"] is None for ab in out["at_bats"])
    assert any(" grounds out" in ab["description"] or " flies out" in ab["description"]
               for ab in out["at_bats"])


def test_play_keys_are_readable_but_internals_still_are_not():
    assert N._is_allowed_key("Play_Events") and N._is_allowed_key("Runner_Moves")
    for blocked in ("Viz", "Play_Timing", "Interaction_Data"):
        assert not N._is_allowed_key(blocked), blocked


def _run_standalone():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for fn in fns:
        fn()
        passed += 1
        print(f"PASS {fn.__name__}")
    print(f"\n{passed}/{len(fns)} tests passed")


if __name__ == "__main__":
    _run_standalone()
