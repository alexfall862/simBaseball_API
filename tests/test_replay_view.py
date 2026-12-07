"""
Tests for the game replay view (docs/game_replay_plan.md, phase 2):
services.replay_display, services.replay_plate and services.replay_view.

The fixture tests/fixtures/replay_game.pbz is one real engine game in the
stored form (compressed, internal view, ratings included).

Runs with pytest or standalone (`python tests/test_replay_view.py`).
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import pbp_normalize as N  # noqa: E402
from services import replay_display as D  # noqa: E402
from services import replay_plate as P  # noqa: E402
from services import replay_view as V  # noqa: E402
from services.pbp_codec import decode_blob  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "replay_game.pbz")
OLD_SAMPLE = os.path.join(ROOT, "pbp_sample.json")

GAME = {"game_id": 9631,
        "home": {"id": 6, "abbrev": "HOM", "name": "Home", "colors": ["#111111", None, None], "logo_url": None},
        "away": {"id": 12, "abbrev": "AWY", "name": "Away", "colors": ["#eeeeee", None, None], "logo_url": None},
        "home_score": 0, "away_score": 0}

_ACTIONS = None


def _actions():
    global _ACTIONS
    if _ACTIONS is None:
        with open(FIXTURE, "rb") as f:
            _ACTIONS = decode_blob(f.read())
    return _ACTIONS


def _all_views():
    acts = _actions()
    count = V.build_manifest(acts, GAME)["matchup_count"]
    return [V.build_view(acts, GAME, n) for n in range(1, count + 1)]


# --------------------------------------------------------------------------- #
# Display stats
# --------------------------------------------------------------------------- #

def test_velocity_follows_throw_power_and_pitch_type():
    assert D.fastball_mph(50) == 91.0
    assert D.fastball_mph(80) > D.fastball_mph(50) > D.fastball_mph(20)
    # A tired pitcher (lower effective throw power) throws slower.
    fresh = [D.pitch_velocity_mph("Four-Seam Fastball", 60, D.seeded(1, i, "v")) for i in range(300)]
    tired = [D.pitch_velocity_mph("Four-Seam Fastball", 52, D.seeded(1, i, "v")) for i in range(300)]
    assert sum(fresh) / 300 - sum(tired) / 300 > 1.2
    curve = [D.pitch_velocity_mph("Curveball", 60, D.seeded(1, i, "v")) for i in range(300)]
    assert sum(fresh) / 300 - sum(curve) / 300 > 10
    # Unknown pitch names still give a sensible number.
    assert 60 < D.pitch_velocity_mph("Gyroball", 50, D.seeded(1, 1, "v")) < 100


def test_display_numbers_are_repeatable():
    a = D.batted_ball_display(contact_type="solid", direction="left", depth="deep_of",
                              air_or_ground="air", power=60, speed=55, hang_time=4.0,
                              game_id=7, action_id=33)
    b = D.batted_ball_display(contact_type="solid", direction="left", depth="deep_of",
                              air_or_ground="air", power=60, speed=55, hang_time=4.0,
                              game_id=7, action_id=33)
    assert a == b
    c = D.batted_ball_display(contact_type="solid", direction="left", depth="deep_of",
                              air_or_ground="air", power=60, speed=55, hang_time=4.0,
                              game_id=7, action_id=34)
    assert a != c


def test_distance_agrees_with_depth_zone():
    for i in range(400):
        rng = D.seeded(2, i, "a")
        for direction in D._DIRECTION_DEG:
            angle = D.spray_angle_deg(direction, rng)
            assert -45 < angle < 45
            assert abs(angle - D._DIRECTION_DEG[direction]) <= 5.5 or abs(angle) == 44.0
            fence = D.fence_distance_ft(angle)
            power = (i * 7) % 99 + 1
            hr = D.batted_ball_distance_ft("homerun", angle, power, rng)
            deep = D.batted_ball_distance_ft("deep_of", angle, power, rng)
            mid = D.batted_ball_distance_ft("middle_of", angle, power, rng)
            shallow = D.batted_ball_distance_ft("shallow_of", angle, power, rng)
            infield = D.batted_ball_distance_ft("deep_if", angle, power, rng)
            assert hr > fence                      # a home run always clears the wall
            assert shallow < mid < deep < fence    # and nothing else does
            assert infield < 180
    assert D.batted_ball_distance_ft("nonsense", 0, 50, D.seeded(1, 1, "a")) is None
    assert D.fence_distance_ft(0) == D.FENCE_CENTER_FT
    assert abs(D.fence_distance_ft(45) - D.FENCE_LINE_FT) < 0.01


def test_home_to_first_matches_engine_formula():
    assert D.home_to_first_seconds(50) == 4.3
    assert D.home_to_first_seconds(80) < 4.3 < D.home_to_first_seconds(20)


# --------------------------------------------------------------------------- #
# Plate view
# --------------------------------------------------------------------------- #

def _in_zone(loc):
    return (abs(loc["x"]) <= P.ZONE_HALF_WIDTH and P.ZONE_BOTTOM <= loc["z"] <= P.ZONE_TOP)


def _pitch(i, **kw):
    base = dict(game_id=5, action_id=i, pitch_type="Slider", result="Ball",
                descriptor="Looking", final_location="Outside",
                batter_hand="R", pitcher_hand="R", arm_angle="3/4''s", throw_power=55)
    base.update(kw)
    return P.build_pitch(**base)


def test_pitch_location_agrees_with_the_record():
    for i in range(300):
        strike = _pitch(i, result="Strike", final_location="Inside")
        assert strike["call"] == "called_strike" and _in_zone(strike["location"])
        ball = _pitch(i)
        assert ball["call"] == "ball" and not _in_zone(ball["location"])
        chase = _pitch(i, result="Strike", descriptor="Swinging")
        assert chase["batter"] == {"side": "R", "action": "swing", "contact": "miss"}
        assert not _in_zone(chase["location"])
        hit = _pitch(i, result="solid", descriptor="left", final_location="Inside")
        assert hit["call"] == "in_play" and hit["batter"]["contact"] == "in_play"
        assert _in_zone(hit["location"])


def test_framed_strike_sits_just_off_the_edge():
    for i in range(200):
        p = _pitch(i, result="Strike", final_location="Outside")
        assert p["framed"] and not _in_zone(p["location"])
        x, z = p["location"]["x"], p["location"]["z"]
        gap = max(abs(x) - P.ZONE_HALF_WIDTH, P.ZONE_BOTTOM - z, z - P.ZONE_TOP)
        assert 0 < gap <= 2.01 / 12


def test_hit_by_pitch_is_on_the_batters_side():
    for i in range(100):
        right = _pitch(i, result="HBP", descriptor="Hit By Pitch", is_hbp=True)
        left = _pitch(i, result="HBP", descriptor="Hit By Pitch", is_hbp=True, batter_hand="L")
        assert right["call"] == "hit_by_pitch" and right["location"]["x"] < -1.5
        assert left["location"]["x"] > 1.5
        assert right["batter"]["action"] == "hit_by_pitch"


def test_pitch_path_runs_from_release_to_location():
    p = _pitch(3, result="Strike", final_location="Inside")
    path = p["path"]
    assert path[0]["d"] == P.RELEASE_D and path[-1]["d"] == 0
    assert (path[0]["x"], path[0]["z"]) == (p["release"]["x"], p["release"]["z"])
    assert (path[-1]["x"], path[-1]["z"]) == (p["location"]["x"], p["location"]["z"])
    assert [q["d"] for q in path] == sorted([q["d"] for q in path], reverse=True)
    assert 330 < p["flight_ms"] < 700
    # A right-hander releases from the catcher's left, a left-hander from the right.
    assert p["release"]["x"] < 0
    assert _pitch(3, pitcher_hand="L")["release"]["x"] > 0


def test_pitch_is_repeatable_and_missing_location_falls_back_to_the_call():
    assert _pitch(9) == _pitch(9)
    assert _pitch(9) != _pitch(10)
    for i in range(100):
        assert _in_zone(_pitch(i, result="Strike", final_location=None)["location"])
        assert not _in_zone(_pitch(i, final_location=None)["location"])


def test_switch_hitter_bats_opposite_the_pitcher():
    assert P.batter_side("S", "R") == "L"
    assert P.batter_side("S", "L") == "R"
    assert P.batter_side("L", "L") == "L"
    assert P.batter_side(None, None) == "R"


# --------------------------------------------------------------------------- #
# Manifest and view
# --------------------------------------------------------------------------- #

def test_matchups_match_the_v2_play_by_play():
    acts = _actions()
    manifest = V.build_manifest(acts, GAME)
    v2 = N.normalize_game(acts, 9631, "HOM", "AWY")["at_bats"]
    assert manifest["matchup_count"] == len(v2) > 50
    assert [m["description"] for m in manifest["matchups"]] == [a["description"] for a in v2]
    assert [m["n"] for m in manifest["matchups"]] == list(range(1, len(v2) + 1))
    # Every action belongs to exactly one matchup, in order.
    ids = [a["ID"] for m in V.group_matchups(acts) for a in m["actions"]]
    assert ids == [a["ID"] for a in acts]
    json.dumps(manifest)


_RATING_MARKERS = ("eff_", "Interaction_Data", "At_Bat_Modifiers", "Viz", "batter_speed",
                   "pitcher_energy", "throw_power", "throwpower", "fielder_field",
                   "fielder_speed", "Catch Probability", "Timing_Diagnostics",
                   "pitch_ovr", "swing_prob", "contact_prob")


def test_view_contains_no_ratings():
    for view in _all_views():
        text = json.dumps(view)
        for marker in _RATING_MARKERS:
            assert marker not in text, (view["matchup"]["n"], marker)


def test_view_beats_are_consistent():
    views = _all_views()
    kinds = set()
    for view in views:
        assert view["view_version"] == V.REPLAY_VIEW_VERSION
        beats = view["beats"]
        assert beats and [b["seq"] for b in beats] == list(range(len(beats)))
        assert beats[0]["count_before"] == {"balls": 0, "strikes": 0}
        people = {p["id"] for p in view["people"]}
        for prev, beat in zip([None] + beats[:-1], beats):
            kinds.add(beat["kind"])
            assert beat["scene"] in ("plate", "field")
            assert 0 <= beat["outs_before"] <= beat["outs_after"] <= 3
            if prev is not None:
                assert beat["count_before"] == prev["count_after"]
            for pid in list(beat["bases_before"].values()) + list(beat["bases_after"].values()):
                assert pid is None or pid in people
            if beat["kind"] == "pitch":
                pitch = beat["pitch"]
                assert pitch["velocity_mph"] > 40 and len(pitch["path"]) == 7
                if pitch["call"] == "ball":
                    assert beat["count_after"]["balls"] == beat["count_before"]["balls"] + 1
                if "in_play" in beat:
                    display = beat["in_play"]["display"]
                    assert display["exit_velocity_mph"] and display["distance_ft"]
                    assert beat["in_play"]["events"]            # recorded by the engine
                    assert beat["field_tracks"]["players"]
            if beat["kind"] in ("steal", "pickoff"):
                assert beat["attempt"]["runner_id"] in people
                assert beat["attempt"]["from_base"] in (1, 2, 3)
        # The batter and the pitcher are in the cast, on opposite teams.
        by_id = {p["id"]: p for p in view["people"]}
        batter, pitcher = view["matchup"]["batter"]["id"], view["matchup"]["pitcher"]["id"]
        assert by_id[batter]["team_id"] == view["teams"]["batting"]
        assert by_id[pitcher]["team_id"] == view["teams"]["fielding"]
        assert view["defense"]["pitcher"] == pitcher
    assert {"pitch", "steal", "pickoff"} <= kinds


def test_view_navigation_and_bounds():
    acts = _actions()
    count = V.build_manifest(acts, GAME)["matchup_count"]
    first, last = V.build_view(acts, GAME, 1), V.build_view(acts, GAME, count)
    assert first["prev"] is None and first["next"] == 2
    assert last["next"] is None and last["prev"] == count - 1
    assert V.build_view(acts, GAME, 0) is None
    assert V.build_view(acts, GAME, count + 1) is None
    # Top of the first: the away team bats.
    assert first["teams"]["batting"] == GAME["away"]["id"]


def test_jersey_numbers_are_attached():
    acts = _actions()
    view = V.build_view(acts, GAME, 1)
    pid = view["people"][0]["id"]
    again = V.build_view(acts, GAME, 1, jersey_numbers={pid: "00"})
    assert {p["id"]: p["jersey_number"] for p in again["people"]}[pid] == "00"


def test_intentional_walk_and_same_action_steal_and_pitch():
    ref = lambda i, n: {"player_id": i, "player_name": n}       # noqa: E731
    base = {"Inning": 1, "Inning Half": "Top", "Batter": ref(1, "B One"),
            "Pitcher": ref(2, "P Two"), "Home Score": 0, "Away Score": 0,
            "Pre_Outs": 0, "Outs this Action": 0}
    ibb = dict(base, ID=0, Outcomes="None", Is_Walk=True, AB_Over=True,
               **{"Ball Count": 0, "Strike Count": 0, "On First": ref(1, "B One")})
    both = dict(base, ID=1, Outcomes="['Ball', 'Looking', 'Slider']", Is_StealAttempt=True,
                Batter=ref(3, "B Three"), Pre_R1=ref(1, "B One"),
                Play_Events=[{"seq": 0, "type": "steal", "runner_id": 1, "from_base": 1}],
                **{"Ball Count": 1, "Strike Count": 0, "Defensive Outcome": "None",
                   "On Second": ref(1, "B One")})
    views = [V.build_view([ibb, both], GAME, n) for n in (1, 2)]
    assert [b["kind"] for b in views[0]["beats"]] == ["intentional_walk"]
    assert views[0]["beats"][0]["plate_result"] == "walk"
    assert [b["kind"] for b in views[1]["beats"]] == ["steal", "pitch"]
    assert views[1]["beats"][1]["count_after"] == {"balls": 1, "strikes": 0}


# --------------------------------------------------------------------------- #
# Field view
# --------------------------------------------------------------------------- #

def _field_beats():
    for view in _all_views():
        for beat in view["beats"]:
            if beat.get("field_tracks"):
                yield view, beat


def _last(track):
    return track["keyframes"][-1]


def _near(frame, point, tol=0.2):
    return abs(frame["x"] - point[0]) <= tol and abs(frame["y"] - point[1]) <= tol


def test_every_field_beat_has_sane_tracks():
    count = 0
    for view, beat in _field_beats():
        count += 1
        tracks = beat["field_tracks"]
        assert 1500 < tracks["duration_ms"] < 20000, (beat["text"], tracks["duration_ms"])
        ids = [p["player_id"] for p in tracks["players"] if p["role"] not in ("runner", "batter")]
        assert len(ids) == len(set(ids)) == 9            # the whole defence, once each
        for player in tracks["players"]:
            times = [k["t_ms"] for k in player["keyframes"]]
            assert times == sorted(times) and times[0] == 0
            assert times[-1] <= tracks["duration_ms"]
            for k in player["keyframes"]:
                assert abs(k["x"]) < 520 and -40 < k["y"] < 520
        previous_end = 0
        for seg in tracks["ball"]:
            assert seg["from_ms"] >= previous_end and seg["to_ms"] > seg["from_ms"]
            previous_end = seg["to_ms"]
        anchor_times = [a["t_ms"] for a in tracks["anchors"]]
        assert anchor_times == sorted(anchor_times)
    assert count > 50
    # No field beat failed to build.
    for view in _all_views():
        for beat in view["beats"]:
            if "in_play" in beat or beat["kind"] in ("steal", "pickoff"):
                assert beat["field_tracks"] is not None, (view["matchup"]["n"], beat["text"])


def test_runners_end_where_the_record_says():
    from services.replay_field import BASES
    checked = 0
    for view, beat in _field_beats():
        runners = {p["player_id"]: p for p in beat["field_tracks"]["players"]
                   if p["role"] in ("runner", "batter")}
        for move in beat["runner_moves"]:
            track = runners.get(move["runner_id"])
            assert track is not None, beat["text"]
            end = _last(track)
            if move["out"]:
                assert end["state"] == "out", (beat["text"], move, end)
            elif move["to"] == 4:
                assert end["state"] == "score" and _near(end, BASES[4]), (beat["text"], move, end)
            elif move["to"] in (1, 2, 3):
                assert _near(end, BASES[move["to"]]), (beat["text"], move, end)
                assert end["state"] in ("safe", "ready"), (beat["text"], move, end)
            checked += 1
    assert checked > 80


def test_outs_and_safes_agree_with_ball_timing():
    """A runner thrown out reaches the base after the ball; a runner who beat
    a throw reaches it before."""
    from services.replay_field import BASES
    outs = safes = 0
    for view, beat in _field_beats():
        tracks = beat["field_tracks"]
        runners = {p["player_id"]: p for p in tracks["players"] if p["role"] in ("runner", "batter")}
        for anchor in tracks["anchors"]:
            runner = runners.get(anchor.get("runner_id"))
            if runner is None or anchor["label"] not in ("out", "safe"):
                continue
            arrival = _last(runner)["t_ms"]
            if not _near(_last(runner), BASES[anchor["base"]]):
                # The engine can record a throw at a batter already out on the
                # catch; he is shown out where he was caught, not at that base.
                continue
            if anchor["label"] == "out" and _last(runner)["state"] == "out":
                assert arrival >= anchor["t_ms"], (beat["text"], anchor, _last(runner))
                outs += 1
            elif anchor["label"] == "safe":
                assert arrival <= anchor["t_ms"], (beat["text"], anchor, _last(runner))
                safes += 1
    assert outs > 20


def test_caught_fly_and_home_run_ball_paths():
    from services.replay_display import fence_distance_ft
    import math
    catches = homers = 0
    for view, beat in _field_beats():
        if "in_play" not in beat:
            continue
        tracks, events = beat["field_tracks"], beat["in_play"]["events"]
        first_seg = tracks["ball"][0]
        if events[0]["type"] == "home_run":
            x, y = first_seg["to"][0], first_seg["to"][1]
            angle = math.degrees(math.atan2(x, y))
            assert math.hypot(x, y) > fence_distance_ft(angle)
            homers += 1
        elif events[0]["type"] == "catch" and events[0]["result"] == "out":
            fielder = next(p for p in tracks["players"]
                           if p["player_id"] == events[0]["fielder"]["player_id"]
                           and p["role"] not in ("runner", "batter"))
            caught_at = next(k for k in fielder["keyframes"] if k["state"] == "catch")
            assert _near(caught_at, first_seg["to"][:2]) and caught_at["t_ms"] == first_seg["to_ms"]
            assert first_seg["to"][2] > 0           # caught in the air, not off the grass
            catches += 1
        assert first_seg["from"][:2] == [0.0, 0.0]
        throws = sum(1 for e in events if e["type"] == "throw")
        assert sum(1 for s in tracks["ball"] if s["kind"] in ("throw", "carry")) >= throws
    assert catches > 5 and homers > 0


def test_unbelievable_engine_times_do_not_stretch_the_play():
    from services.replay_field import build_in_play_tracks
    defense = {"pitcher": 1, "catcher": 2, "firstbase": 3, "secondbase": 4, "shortstop": 5,
               "thirdbase": 6, "leftfield": 7, "centerfield": 8, "rightfield": 9}
    tracks = build_in_play_tracks(
        game_id=1, action_id=1, defense=defense, batter_id=20, batter_side="R",
        trajectory="ground", depth="catcher", spray_angle_deg=5.0, distance_ft=12.0,
        home_to_first_s=4.3, fielder_id=2,
        events=[{"seq": 0, "type": "fielded", "t": 3.6, "fielder": {"player_id": 2, "position": "catcher"}},
                {"seq": 1, "type": "throw", "t": 3.6, "fielder": {"player_id": 2, "position": "catcher"},
                 "to_fielder": {"player_id": 3, "position": "firstbase"}, "base": 1, "runner_id": 20,
                 "throw_time": 999.0, "is_force": True, "result": "out"}],
        timing={"ball_travel": 1.5, "field_time": 3.6, "retrieval_time": 0.8},
        runner_moves=[{"runner_id": 20, "from": 0, "to": None, "out": True, "scored": False}])
    assert tracks["duration_ms"] < 8000
    # Nothing to build from: no tracks, no error.
    assert build_in_play_tracks(
        game_id=1, action_id=1, defense=defense, batter_id=20, batter_side="R",
        trajectory="ground", depth="catcher", spray_angle_deg=5.0, distance_ft=12.0,
        home_to_first_s=4.3, fielder_id=2, events=None, timing=None, runner_moves=None) is None


def test_steal_and_pickoff_tracks():
    from services.replay_field import BASES, build_attempt_tracks
    defense = {"pitcher": 1, "catcher": 2, "firstbase": 3, "secondbase": 4, "shortstop": 5,
               "thirdbase": 6, "leftfield": 7, "centerfield": 8, "rightfield": 9}

    def build(kind, result, move, from_base=1):
        return build_attempt_tracks(
            game_id=1, action_id=7, defense=defense, batter_id=20, batter_side="L",
            attempt={"type": kind, "runner_id": 30, "from_base": from_base, "result": result,
                     "receiver": {"player_id": 3, "position": "firstbase"}},
            runner_moves=[move])

    def runner(tracks):
        return next(p for p in tracks["players"] if p["player_id"] == 30)

    def anchor(tracks, label):
        return next(a for a in tracks["anchors"] if a["label"] == label)

    stolen = build("steal", "stolen_base", {"runner_id": 30, "from": 1, "to": 2, "out": False})
    end = _last(runner(stolen))
    assert end["state"] == "safe" and _near(end, BASES[2])
    assert end["t_ms"] < anchor(stolen, "safe")["t_ms"]
    assert [s["kind"] for s in stolen["ball"]] == ["pitch", "throw"]

    caught = build("steal", "caught_stealing", {"runner_id": 30, "from": 1, "to": None, "out": True})
    end = _last(runner(caught))
    assert end["state"] == "out" and _near(end, BASES[2])
    assert end["t_ms"] > anchor(caught, "out")["t_ms"]

    home = build("steal", "stolen_base", {"runner_id": 30, "from": 3, "to": 4, "out": False, "scored": True}, 3)
    assert _last(runner(home))["state"] == "score"

    back = build("pickoff", "unsuccessful_pickoff", {"runner_id": 30, "from": 1, "to": 1, "out": False})
    end = _last(runner(back))
    assert end["state"] == "safe" and _near(end, BASES[1])

    picked = build("pickoff", "successful_pickoff", {"runner_id": 30, "from": 1, "to": None, "out": True})
    assert _last(runner(picked))["state"] == "out"

    wild = build("pickoff", "error_on_pickoff", {"runner_id": 30, "from": 1, "to": 2, "out": False})
    assert _near(_last(runner(wild)), BASES[2])

    # No runner recorded (games stored before the engine emitted it).
    assert build_attempt_tracks(game_id=1, action_id=7, defense=defense, batter_id=20,
                                batter_side="L", attempt={"type": "steal"}, runner_moves=None) is None


def test_games_stored_before_the_replay_fields_still_build():
    """Old rows have no Viz, Play_Events, Runner_Moves or Pre_R*."""
    if not os.path.exists(OLD_SAMPLE):
        return
    raw = json.load(open(OLD_SAMPLE, encoding="utf-8"))
    old_strip = {"At_Bat_Modifiers", "Interaction_Data", "Timing_Diagnostics",
                 "Catch Probability", "Pre_R1", "Pre_R2", "Pre_R3"}
    old = [{k: v for k, v in a.items() if k not in old_strip} for a in raw]
    manifest = V.build_manifest(old, GAME)
    assert manifest["matchup_count"] > 50
    for n in range(1, manifest["matchup_count"] + 1):
        view = V.build_view(old, GAME, n)
        for beat in view["beats"]:
            if beat["kind"] == "pitch":
                assert beat["pitch"]["location"] and beat["pitch"]["velocity_mph"]
            assert beat["runner_moves"] is None
            assert beat.get("field_tracks") is None          # nothing to build them from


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
