"""
Tests for the game replay groundwork (docs/game_replay_plan.md, phase 0):
play-by-play compression (services.pbp_codec), what ingestion keeps
(services.game_payload._trim_play_by_play) and jersey number rules
(services.jersey_numbers, pure functions only).

Runs with pytest or standalone (`python tests/test_game_replay_phase0.py`).
"""

import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import pbp_codec as C  # noqa: E402
from services import jersey_numbers as J  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE_PATH = os.path.join(ROOT, "pbp_sample.json")


def _actions():
    return [
        {"ID": 0, "Inning": 1, "Inning Half": "Top", "Outcomes": "['Ball', 'Looking', 'Fastball']",
         "Pre_R1": {"player_id": 7, "player_name": "A B"}, "Catch Probability": None,
         "Viz": {"final_location": "Outside", "eff_pthrowpower": 61.2}},
        {"ID": 1, "Inning": 1, "Inning Half": "Top", "Is_InPlay": True,
         "Timing_Diagnostics": {"field_time": 5.1}, "Play_Events": [{"seq": 0, "type": "fielded"}],
         "Runner_Moves": [], "Play_Timing": {"ball_travel": 3.0}},
    ]


# --------------------------------------------------------------------------- #
# Codec
# --------------------------------------------------------------------------- #

def test_round_trip_and_header():
    blob = C.encode_pbp(_actions())
    assert blob[:4] == C.MAGIC
    assert C.decode_blob(blob) == _actions()


def test_empty_encodes_to_none():
    assert C.encode_pbp(None) is None
    assert C.encode_pbp([]) is None


def test_internal_view_keeps_everything():
    blob = C.encode_pbp(_actions())
    assert C.decode_pbp(None, blob, internal=True) == _actions()


def test_public_view_hides_replay_only_keys():
    blob = C.encode_pbp(_actions())
    public = C.decode_pbp(None, blob)
    for action in public:
        assert not (set(action) & C.REPLAY_ONLY_KEYS)
    assert public[0]["Outcomes"] == "['Ball', 'Looking', 'Fastball']"
    assert public[1]["Is_InPlay"] is True


def test_legacy_text_row_still_reads():
    text = json.dumps(_actions())
    assert C.decode_pbp(text, None, internal=True) == _actions()
    assert C.decode_pbp(text.encode("utf-8"), None, internal=True) == _actions()


def test_blob_wins_over_text_and_none_when_empty():
    blob = C.encode_pbp([{"ID": 9}])
    assert C.decode_pbp(json.dumps([{"ID": 1}]), blob) == [{"ID": 9}]
    assert C.decode_pbp(None, None) is None
    assert C.decode_pbp("", b"") is None


def test_load_pbp_reads_row_mappings():
    blob = C.encode_pbp([{"ID": 3}])
    assert C.load_pbp({"play_by_play_json": None, "play_by_play_z": blob}) == [{"ID": 3}]
    assert C.load_pbp({"play_by_play_json": '[{"ID": 4}]'}) == [{"ID": 4}]
    assert C.load_pbp({"play_by_play_json": None, "play_by_play_z": None}) is None


def test_corrupt_blob_raises_value_error():
    for bad in (b"nope", C.MAGIC + b"not zlib"):
        try:
            C.decode_blob(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("corrupt blob did not raise")


def test_sql_fragments():
    assert C.select_cols("gr") == "gr.play_by_play_json, gr.play_by_play_z"
    assert "gr.play_by_play_z IS NOT NULL" in C.present_sql("gr")
    assert C.select_cols("") == "play_by_play_json, play_by_play_z"


def test_real_sample_compresses_and_matches_old_public_shape():
    """The public view of a newly stored game equals what was stored before."""
    if not os.path.exists(SAMPLE_PATH):
        return
    from services.game_payload import _trim_play_by_play

    raw = json.load(open(SAMPLE_PATH, encoding="utf-8"))
    old_strip = {"At_Bat_Modifiers", "Interaction_Data", "Timing_Diagnostics",
                 "Catch Probability", "Pre_R1", "Pre_R2", "Pre_R3"}
    old_stored = [{k: v for k, v in a.items() if k not in old_strip} for a in raw]

    blob = C.encode_pbp(_trim_play_by_play(raw))
    assert C.decode_pbp(None, blob) == old_stored
    assert len(blob) < len(json.dumps(old_stored)) / 10


# --------------------------------------------------------------------------- #
# Ingestion trim
# --------------------------------------------------------------------------- #

def test_trim_keeps_replay_fields_and_lifts_viz():
    from services.game_payload import _trim_play_by_play

    raw = [{
        "ID": 0, "Pre_R1": None, "Timing_Diagnostics": {"field_time": 4.0},
        "Catch Probability": 0.4, "At_Bat_Modifiers": {"x": 1},
        "Interaction_Data": {"final_location": "Inside", "batter_hand": "L",
                             "pitcher_hand": "R", "eff_pthrowpower": 55.5,
                             "eff_power": 44.0, "swing_prob": 0.7},
    }]
    out = _trim_play_by_play(raw)[0]
    assert "Interaction_Data" in out and "At_Bat_Modifiers" in out   # nothing is dropped
    assert out["Timing_Diagnostics"] == {"field_time": 4.0}
    assert out["Catch Probability"] == 0.4 and "Pre_R1" in out
    assert out["Viz"] == {"final_location": "Inside", "batter_hand": "L",
                          "pitcher_hand": "R", "eff_pthrowpower": 55.5,
                          "eff_power": 44.0}


def test_trim_prefers_engine_viz():
    from services.game_payload import _trim_play_by_play

    raw = [{"ID": 0, "Viz": {"final_location": "Outside", "batter_speed": 60},
            "Interaction_Data": {"final_location": "Inside"}}]
    assert _trim_play_by_play(raw)[0]["Viz"] == {"final_location": "Outside", "batter_speed": 60}


# --------------------------------------------------------------------------- #
# Jersey numbers
# --------------------------------------------------------------------------- #

def test_normalize_number():
    assert J.normalize_number("00") == "00"
    assert J.normalize_number("0") == "0"
    assert J.normalize_number(0) == "0"
    assert J.normalize_number(7) == "7"
    assert J.normalize_number("07") == "7"
    assert J.normalize_number(" 42 ") == "42"
    for bad in (None, "", "100", "-1", "abc", "1.5", 100):
        assert J.normalize_number(bad) is None


def test_preferred_share_and_shape():
    prefs = [J.generate_preferred_number(pid) for pid in range(1, 20001)]
    have = [p for p in prefs if p is not None]
    share = len(have) / len(prefs)
    assert 0.73 < share < 0.77, share
    assert all(p in J.ALL_NUMBERS for p in have)

    counts = Counter(have)
    favoured = {"0", "00"} | {str(n) for n in range(1, 6)} \
        | {str(n) for n in range(10, 100, 10)} | {str(n) for n in range(11, 100, 11)}
    favoured_share = sum(counts[n] for n in favoured) / len(have)
    assert favoured_share > 0.45, favoured_share      # 25 of 101 numbers
    assert counts["3"] > counts["37"] * 3
    assert counts["22"] > counts["23"] * 2
    assert counts["0"] > 0 and counts["00"] > 0


def test_preferred_is_stable_per_player():
    assert [J.generate_preferred_number(p) for p in range(50)] == \
           [J.generate_preferred_number(p) for p in range(50)]


def test_pick_number_prefers_then_randomises():
    assert J.pick_number(1, 10, 9, "7", set()) == "7"
    taken = {"7"}
    n = J.pick_number(1, 10, 9, "7", taken)
    assert n != "7" and n in J.ALL_NUMBERS
    assert J.pick_number(1, 10, 9, "7", taken) == n        # repeatable
    assert J.pick_number(2, 10, 9, None, set()) in J.ALL_NUMBERS


def test_pick_number_keeps_current_when_free():
    # No preference: keep the number he wears if the new roster has it free.
    assert J.pick_number(3, 10, 9, None, set(), current="41") == "41"
    assert J.pick_number(3, 10, 9, None, {"41"}, current="41") != "41"
    # Preference beats a number he merely ended up with ...
    assert J.pick_number(3, 10, 9, "7", set(), current="41") == "7"
    assert J.pick_number(3, 10, 9, "7", {"7"}, current="41") == "41"
    # ... but a number a user chose for him beats the preference.
    assert J.pick_number(3, 10, 9, "7", set(), current="41", user_chosen=True) == "41"
    assert J.pick_number(3, 10, 9, "7", {"41"}, current="41", user_chosen=True) == "7"


def test_boxscore_duplicate_is_dropped_and_nothing_is_lost():
    from services.game_payload import _prepare_result_json

    actions = [{"ID": 0, "Interaction_Data": {"final_location": "Inside", "swing_prob": 0.5},
                "At_Bat_Modifiers": {"x": 1}}]
    box = {"result": {"id": 1}, "stats": {"batting": [{"hits": 2}], "fielding": [],
                                          "pitching": [], "playbyplay": actions}}
    result = {"boxscore": box, "play_by_play": actions}

    box_str, blob = _prepare_result_json(result, {}, 9)
    stored_box = json.loads(box_str)
    assert "playbyplay" not in stored_box["stats"]
    assert stored_box["stats"]["batting"] == [{"hits": 2}] and stored_box["result"] == {"id": 1}
    assert "playbyplay" in box["stats"]                      # caller's dict untouched

    internal = C.decode_pbp(None, blob, internal=True)
    assert internal[0]["Interaction_Data"] == actions[0]["Interaction_Data"]
    assert internal[0]["At_Bat_Modifiers"] == {"x": 1}
    assert C.decode_pbp(None, blob) == [{"ID": 0}]           # hidden from public readers

    # No top-level play_by_play: the boxscore's copy becomes the source.
    _, blob2 = _prepare_result_json({"boxscore": box}, {}, 9)
    assert C.decode_pbp(None, blob2, internal=True)[0]["ID"] == 0
    # Other levels store nothing.
    assert _prepare_result_json(result, {}, 8) == (None, None)


def test_college_stores_lean_play_by_play_and_no_boxscore():
    from services.game_payload import PBP_STORAGE_BY_LEVEL, _prepare_result_json

    assert PBP_STORAGE_BY_LEVEL == {9: "full", 3: "lean"}
    actions = [{"ID": 0, "Play_Events": [{"type": "home_run"}], "Runner_Moves": [],
                "Interaction_Data": {"final_location": "Inside", "eff_pthrowpower": 60.0, "swing_prob": 0.5},
                "At_Bat_Modifiers": {"x": 1}}]
    box = {"result": {"id": 1}, "stats": {"batting": [{"hits": 2}], "playbyplay": actions}}
    result = {"boxscore": box, "play_by_play": actions}

    box_str, blob = _prepare_result_json(result, {}, 3)
    assert box_str is None                                   # the box score comes from the line tables
    stored = C.decode_pbp(None, blob, internal=True)[0]
    assert "Interaction_Data" not in stored and "At_Bat_Modifiers" not in stored
    # What the replay needs is kept, lifted out before the diagnostics are dropped.
    assert stored["Viz"] == {"final_location": "Inside", "eff_pthrowpower": 60.0}
    assert stored["Play_Events"] == [{"type": "home_run"}] and stored["Runner_Moves"] == []
    assert C.decode_pbp(None, blob) == [{"ID": 0}]

    # MLB is unchanged: everything kept, with a slim boxscore.
    box9, blob9 = _prepare_result_json(result, {}, 9)
    assert "playbyplay" not in json.loads(box9)["stats"]
    assert "Interaction_Data" in C.decode_pbp(None, blob9, internal=True)[0]
    # The minors store nothing.
    for level in (4, 5, 6, 7, 8):
        assert _prepare_result_json(result, {}, level) == (None, None)


def test_real_game_lean_size():
    """A lean college-style record of a real game is well under the full one."""
    fixture = os.path.join(ROOT, "tests", "fixtures", "replay_game.pbz")
    if not os.path.exists(fixture):
        return
    from services.game_payload import _PBP_LEAN_STRIP_KEYS, _trim_play_by_play

    full = C.decode_blob(open(fixture, "rb").read())
    lean = C.encode_pbp(_trim_play_by_play(full, _PBP_LEAN_STRIP_KEYS))
    assert len(lean) < 0.6 * len(C.encode_pbp(full))
    assert len(lean) < 32 * 1024
    # And it still builds a replay with field tracks.
    from services import replay_view as V
    game = {"game_id": 1, "home": {"id": 6}, "away": {"id": 12}, "league_level": 3}
    actions = C.decode_blob(lean)
    view = V.build_view(actions, game, 1)
    assert view["league"]["kind"] == "college"
    assert any(b.get("field_tracks") for n in range(1, 12) for b in V.build_view(actions, game, n)["beats"])


def test_pick_number_never_collides_while_numbers_remain():
    taken = set()
    for pid in range(1, 102):
        n = J.pick_number(pid, 5, 9, None, taken)
        assert n not in taken
        taken.add(n)
    assert taken == set(J.ALL_NUMBERS)
    # Roster larger than the number space: a duplicate is the only option.
    assert J.pick_number(999, 5, 9, None, taken) in J.ALL_NUMBERS


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {e!r}")
    sys.exit(1 if failed else 0)
