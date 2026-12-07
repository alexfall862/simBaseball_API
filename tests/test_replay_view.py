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
    assert [m["result"] for m in manifest["matchups"]] == [a["result"] for a in v2]
    assert [m["batter"] for m in manifest["matchups"]] == [a["batter"] for a in v2]
    # Plays with no ball in play keep the v2 description.
    assert all(m["description"] == a["description"]
               for m, a in zip(manifest["matchups"], v2) if not m["in_play"])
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
    assert "pitch" in kinds and kinds & {"steal", "pickoff"}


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


def test_plays_are_named_from_what_happened():
    fielder = lambda pid, pos: {"player_id": pid, "position": pos}      # noqa: E731
    batter = [{"runner_id": 1, "from": 0, "to": None, "out": True}]
    catch = [{"type": "catch", "result": "out", "fielder": fielder(9, "rightfield"), "runner_id": 1}]
    assert V.play_text("flyout", "right", "deep_of", "air", catch, batter) == "Flies out to right field"
    assert V.play_text("flyout", "left", "shallow_if", "air",
                       [dict(catch[0], fielder=fielder(6, "shortstop"))], batter) == "Pops out to short"

    # The ball dropped and the batter was thrown out: not a fly out.
    dropped = [{"type": "fielded", "fielder": fielder(8, "centerfield")},
               {"type": "throw", "fielder": fielder(8, "centerfield"), "to_fielder": fielder(6, "shortstop"),
                "base": 2, "runner_id": 1, "result": "out"}]
    assert V.play_text("flyout", "dead center", "middle_of", "air", dropped, batter) == \
        "Out at second, center field to short"

    ground = [{"type": "fielded", "fielder": fielder(6, "shortstop")},
              {"type": "throw", "fielder": fielder(6, "shortstop"), "to_fielder": fielder(3, "firstbase"),
               "base": 1, "runner_id": 1, "result": "out", "is_force": True}]
    assert V.play_text("groundout", "left", "middle_if", "ground", ground, batter) == "Grounds out, short to first"
    unassisted = [ground[0], dict(ground[1], fielder=fielder(3, "firstbase"))]
    assert V.play_text("groundout", "right", "middle_if", "ground", unassisted, batter) == \
        "Grounds out to first, unassisted"

    double_play = [ground[0],
                   {"type": "throw", "fielder": fielder(6, "shortstop"), "to_fielder": fielder(4, "secondbase"),
                    "base": 2, "runner_id": 2, "result": "out"},
                   {"type": "throw", "fielder": fielder(4, "secondbase"), "to_fielder": fielder(3, "firstbase"),
                    "base": 1, "runner_id": 1, "result": "out"}]
    assert V.play_text("groundout", "left", "middle_if", "ground", double_play, batter) == \
        "Double play, short to second to first"

    safe = [{"runner_id": 1, "from": 0, "to": 1, "out": False}]
    choice = [ground[0], dict(double_play[1])]
    assert V.play_text("groundout", "left", "middle_if", "ground", choice, safe) == \
        "Fielder's choice, out at second, short to second"

    assert V.play_text("home_run", "far left", "homerun", "air", [{"type": "home_run"}], safe) == "Home run to left"
    assert V.play_text("double", "center right", "deep_of", "air",
                       [{"type": "fielded", "fielder": fielder(9, "rightfield")}], safe) == "Double to right-center"
    assert V.play_text("single", "left", "middle_if", "ground", [], safe) is None     # nothing recorded


def test_fixture_plays_named_and_only_catches_are_fly_outs():
    manifest = V.build_manifest(_actions(), GAME)
    named = [m for m in manifest["matchups"] if m["in_play"]]
    assert named and all(m["play"] for m in named)
    for m in named:
        assert m["description"].endswith(".") and m["play"] in m["description"]
    views = _all_views()
    for view in views:
        beat = view["beats"][-1]
        if "in_play" not in beat:
            continue
        caught = beat["in_play"]["events"][0]["type"] == "catch" and beat["in_play"]["events"][0]["result"] == "out"
        says_fly = beat["text"].startswith(("Flies out", "Pops out", "Sacrifice fly"))
        assert caught == says_fly, beat["text"]


def test_view_carries_league_umpire_faces_and_pitch_count():
    acts = _actions()
    view = V.build_view(acts, dict(GAME, league_level=9), 1)
    assert view["league"]["kind"] == "pro" and view["league"]["logo_url"].endswith("simplb.png")
    assert V.league_for_level(3)["logo_url"].endswith("simcbl.png")
    assert view["umpire"]["id"] >= V.UMPIRE_ID_BASE
    assert view["matchup"]["pitcher_pitches_before"] == 0
    V.attach_faces(view)
    assert all(p["face"]["Head"] for p in view["people"]) and view["umpire"]["face"]["Head"]
    json.dumps(view)
    # Later in the game the starter has thrown pitches.
    later = next(V.build_view(acts, GAME, n) for n in range(12, 30)
                 if V.build_view(acts, GAME, n)["matchup"]["pitcher"]["id"] == view["matchup"]["pitcher"]["id"])
    assert later["matchup"]["pitcher_pitches_before"] > 10
    # Face data is appearance only: no ratings.
    text = json.dumps(view)
    for marker_text in _RATING_MARKERS:
        assert marker_text not in text


# --------------------------------------------------------------------------- #
# Win expectancy and highlights
# --------------------------------------------------------------------------- #

def test_win_expectancy_behaves_sensibly():
    from services import replay_highlights as H
    empty = (False, False, False)
    loaded = (True, True, True)
    start = H.home_win_probability(1, "top", 0, empty, 0, 0)
    assert 0.48 < start < 0.56
    # A lead helps, and helps more the later it is.
    early = H.home_win_probability(2, "top", 0, empty, 2, 0)
    late = H.home_win_probability(8, "top", 0, empty, 2, 0)
    assert start < early < late < 1
    assert H.home_win_probability(8, "top", 0, empty, 0, 2) < H.home_win_probability(2, "top", 0, empty, 0, 2) < start
    # Runners on for the side at bat move it their way; outs move it back.
    assert H.home_win_probability(5, "bottom", 0, loaded, 3, 3) > H.home_win_probability(5, "bottom", 0, empty, 3, 3)
    assert H.home_win_probability(5, "top", 0, loaded, 3, 3) < H.home_win_probability(5, "top", 0, empty, 3, 3)
    assert H.home_win_probability(5, "bottom", 2, loaded, 3, 3) < H.home_win_probability(5, "bottom", 0, loaded, 3, 3)
    # Decided games.
    assert H.home_win_probability(9, "bottom", 1, empty, 5, 4) == 1.0          # walk-off
    assert H.home_win_probability(9, "bottom", 3, empty, 4, 5) == 0.0
    assert H.home_win_probability(9, "top", 3, empty, 5, 4) > 0.8              # home leads, bottom nine to come
    assert 0 <= H.home_win_probability(12, "top", 1, loaded, 1, 9) <= 1
    assert H.run_expectancy(loaded, 0) > H.run_expectancy(empty, 0) > H.run_expectancy(empty, 2) > H.run_expectancy(empty, 3)


def test_manifest_carries_win_expectancy_and_highlight_scores():
    game = dict(GAME, home_score=7, away_score=5)
    manifest = V.build_manifest(_actions(), game)
    entries = manifest["matchups"]
    for i, e in enumerate(entries):
        assert not any(k.startswith("_") for k in e)
        wp = e["win_probability_home"]
        assert 0 <= wp["before"] <= 1 and 0 <= wp["after"] <= 1
        assert abs(e["win_probability_swing"] - (wp["after"] - wp["before"])) < 0.002
        assert e["highlight_score"] >= 0
        if i + 1 < len(entries):
            assert wp["after"] == entries[i + 1]["win_probability_home"]["before"]     # one continuous line
        # The matchup's own before and after scores bracket its runs.
        total = lambda s: s["home"] + s["away"]                                         # noqa: E731
        assert total(e["score_after"]) - total(e["score_before"]) == e["runs"]
    # Pitch counts survive (a strikeout takes at least three).
    assert all(e["pitches"] >= 3 for e in entries if e["result"] == "strikeout")
    assert sum(e["pitches"] for e in entries) > 150
    assert entries[-1]["win_probability_home"]["after"] == 1.0                          # the home side won
    assert entries[0]["score_before"] == {"home": 0, "away": 0}
    text = json.dumps(manifest)
    assert "Catch Probability" not in text and "catch_probability" not in text


def test_highlight_reel_has_every_scoring_play_in_game_order():
    game = dict(GAME, home_score=7, away_score=5)
    acts = _actions()
    manifest = V.build_manifest(acts, game)
    reel = V.build_highlights(acts, game, limit=60)
    ns = [h["n"] for h in reel["highlights"]]
    assert ns == sorted(ns) and reel["count"] == len(ns)
    scoring = {e["n"] for e in manifest["matchups"] if e["runs"]}
    assert scoring <= set(ns)
    assert sorted(h["rank"] for h in reel["highlights"]) == list(range(1, len(ns) + 1))
    best = min(reel["highlights"], key=lambda h: h["rank"])
    assert best["highlight_score"] == max(h["highlight_score"] for h in reel["highlights"])
    # A shorter reel keeps the best ones.
    short = V.build_highlights(acts, game, limit=3)
    assert short["count"] == 3
    assert {h["n"] for h in short["highlights"]} == {h["n"] for h in reel["highlights"] if h["rank"] <= 3}
    assert reel["final"] == {"home": 7, "away": 5} and reel["league"]["kind"] == "pro"


def test_highlight_tags():
    from services import replay_highlights as H
    base = {"inning": 9, "half": "bottom", "outs_before": 1, "outs_after": 1,
            "bases_before": {"1B": 5, "2B": None, "3B": None}, "tags": ["scoring", "home_run"],
            "result": "home_run", "_catch_probability": None, "_outfield_assist": False}
    walk_off = dict(base, n=2, runs=2, score_before={"home": 3, "away": 4}, score_after={"home": 5, "away": 4})
    catch = dict(base, n=1, half="top", runs=0, result="flyout", tags=[], outs_after=2,
                 score_before={"home": 3, "away": 4}, score_after={"home": 3, "away": 4},
                 _catch_probability=0.08, _outfield_assist=True)
    entries = [catch, walk_off]
    H.annotate(entries, 5, 4)
    assert {"great_catch", "outfield_assist"} <= set(entries[0]["tags"])
    assert {"walk_off", "go_ahead", "high_leverage"} <= set(entries[1]["tags"])
    assert entries[1]["highlight_score"] > entries[0]["highlight_score"] > H.HIGHLIGHT_THRESHOLD
    assert [h["n"] for h in H.pick_highlights(entries)] == [1, 2]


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
