# services/replay_field.py
"""
Field-view choreography for the game replay (docs/game_replay_plan.md §6).

The engine resolves a ball in play in zones and seconds: who fielded it, who
threw to whom, who was out, and how long each step took. It has no positions.
This module turns that record into tracks the renderer can interpolate:
where each fielder and runner is over time, and where the ball is.

It is a dramatization that never contradicts the record:

- The fielder the engine named fields the ball, at the engine's time.
- Each throw goes from and to the fielders the engine named, takes the
  engine's throw time, and has the engine's result.
- Every runner ends where the engine's Runner_Moves says: on that base,
  scored, or out. A runner who is out reaches the base after the ball; a
  runner who is safe reaches it before.

Where the engine decided something by probability and its times do not
support the picture (most outs), the runner's timing is fitted to the result.

Deterministic, pure, no database, no global ``random``.

Coordinates are feet with home plate at the origin: +y runs to centre field,
+x to the first-base / right-field side. Times are milliseconds from contact
(or from the start of a steal / pickoff).
"""

import math
from typing import Any, Dict, List, Optional, Tuple

from services.replay_display import (
    FENCE_CENTER_FT, FENCE_LINE_FT, FOUL_LINE_DEG, fence_distance_ft, seeded,
)

GRAVITY = 32.17                      # ft/s^2
_D = 90.0 / math.sqrt(2.0)           # 63.64: a base's x and y offset

BASES: Dict[int, Tuple[float, float]] = {
    0: (0.0, 0.0), 1: (_D, _D), 2: (0.0, 2 * _D), 3: (-_D, _D), 4: (0.0, 0.0),
}
MOUND = (0.0, 60.5)

# Where each fielder stands before the pitch.
FIELDER_HOME: Dict[str, Tuple[float, float]] = {
    "pitcher": MOUND,
    "catcher": (0.0, -4.0),
    "firstbase": (58.0, 84.0),
    "secondbase": (33.0, 142.0),
    "shortstop": (-33.0, 142.0),
    "thirdbase": (-58.0, 84.0),
    "leftfield": (-140.0, 250.0),
    "centerfield": (0.0, 305.0),
    "rightfield": (140.0, 250.0),
}
# Engine position names for pitchers.
_PITCHER_NAMES = ("pitcher", "starter", "relief", "closer", "reliever")

# Who covers a base when the record does not say.
_COVER = {1: "firstbase", 2: "shortstop", 3: "thirdbase", 4: "catcher"}

FIELD = {
    "bases": {str(k): [round(v[0], 2), round(v[1], 2)] for k, v in BASES.items() if k in (1, 2, 3)},
    "home": [0.0, 0.0],
    "mound": [MOUND[0], MOUND[1]],
    "fence": {"line_ft": FENCE_LINE_FT, "center_ft": FENCE_CENTER_FT,
              "foul_line_deg": FOUL_LINE_DEG, "curve_exponent": 1.6},
    "fielders": {k: [v[0], v[1]] for k, v in FIELDER_HOME.items()},
}

_PER_BASE_S = 3.9            # an ordinary runner, base to base
_TROT_PER_BASE_S = 2.6       # home-run trot (shown quicker than life)
_END_PAD_MS = 700


# --------------------------------------------------------------------------- #
# Small geometry and track helpers
# --------------------------------------------------------------------------- #

def _ms(seconds: float) -> int:
    return int(round(max(seconds, 0.0) * 1000))


def _pt(p: Tuple[float, float]) -> Tuple[float, float]:
    return (round(p[0], 1), round(p[1], 1))


def _dist(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _lerp(a: Tuple[float, float], b: Tuple[float, float], f: float) -> Tuple[float, float]:
    return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)


def _position_key(position: Optional[str]) -> str:
    p = (position or "").lower()
    return "pitcher" if p in _PITCHER_NAMES else p


def landing_point(angle_deg: float, distance_ft: float) -> Tuple[float, float]:
    """Field coordinates of a spray angle (0 = centre, negative = left) and distance."""
    a = math.radians(angle_deg)
    return (distance_ft * math.sin(a), distance_ft * math.cos(a))


class _Track:
    """One player's keyframes. Times are seconds while building."""

    def __init__(self, player_id: Any, role: str, start: Tuple[float, float]):
        self.player_id = player_id
        self.role = role
        self.frames: List[Tuple[float, Tuple[float, float], str]] = [(0.0, start, "ready")]

    @property
    def pos(self) -> Tuple[float, float]:
        return self.frames[-1][1]

    @property
    def time(self) -> float:
        return self.frames[-1][0]

    def at(self, t: float, pos: Tuple[float, float], state: str) -> None:
        """Add a keyframe, never earlier than the last one."""
        self.frames.append((max(t, self.time), pos, state))

    def hold(self, t: float, state: Optional[str] = None) -> None:
        if t > self.time:
            self.frames.append((t, self.pos, state or self.frames[-1][2]))

    def move(self, t_start: float, t_end: float, pos: Tuple[float, float],
             state: str = "run", arrive: Optional[str] = None) -> None:
        t_start = max(t_start, self.time)
        self.hold(t_start, self.frames[-1][2])
        self.frames.append((max(t_end, t_start), pos, state))
        if arrive:
            self.frames.append((max(t_end, t_start), pos, arrive))

    def run_path(self, waypoints: List[Tuple[float, float]], t_start: float,
                 t_end: float, arrive: str) -> None:
        """Run through waypoints at constant speed, finishing at ``t_end``."""
        t_start = max(t_start, self.time)
        t_end = max(t_end, t_start)
        self.hold(t_start, self.frames[-1][2])
        points = [self.pos] + waypoints
        lengths = [_dist(points[i], points[i + 1]) for i in range(len(points) - 1)]
        total = sum(lengths) or 1.0
        covered = 0.0
        for i, point in enumerate(waypoints):
            covered += lengths[i]
            self.frames.append((t_start + (t_end - t_start) * covered / total, point, "run"))
        self.frames.append((t_end, waypoints[-1], arrive))

    def export(self) -> Dict[str, Any]:
        frames = []
        for t, pos, state in self.frames:
            frame = {"t_ms": _ms(t), "x": round(pos[0], 1), "y": round(pos[1], 1), "state": state}
            if frames and frames[-1] == frame:
                continue
            frames.append(frame)
        return {"player_id": self.player_id, "role": self.role, "keyframes": frames}


class _Ball:
    """Ball flight segments. Between segments the ball rests where the last one ended."""

    def __init__(self):
        self.segments: List[Dict[str, Any]] = []
        self.pos: Tuple[float, float] = (0.0, 0.0)
        self.time = 0.0

    def fly(self, kind: str, t_start: float, duration: float,
            start: Tuple[float, float], end: Tuple[float, float],
            z0: float, z1: float, flat: bool = False) -> float:
        """Add a segment and return its arrival time. ``flat`` rolls or skips
        along the ground; otherwise the ball follows a parabola from z0 to z1."""
        t_start = max(t_start, self.time)
        duration = max(duration, 0.05)
        if flat:
            vz0, gravity = (z1 - z0) / duration, 0.0
        else:
            vz0, gravity = (z1 - z0 + 0.5 * GRAVITY * duration * duration) / duration, GRAVITY
        self.segments.append({
            "kind": kind,
            "from_ms": _ms(t_start), "to_ms": _ms(t_start + duration),
            "from": [round(start[0], 1), round(start[1], 1), round(z0, 1)],
            "to": [round(end[0], 1), round(end[1], 1), round(z1, 1)],
            "vz0": round(vz0, 2), "gravity": gravity,
        })
        self.pos, self.time = end, t_start + duration
        return self.time


class _Scene:
    def __init__(self, defense: Dict[str, Any]):
        self.tracks: Dict[Any, _Track] = {}
        self.by_position: Dict[str, Any] = {}
        self.ball = _Ball()
        self.anchors: List[Dict[str, Any]] = []
        for position, player_id in (defense or {}).items():
            key = _position_key(position)
            if player_id is None or key not in FIELDER_HOME:
                continue
            self.tracks[player_id] = _Track(player_id, key, FIELDER_HOME[key])
            self.by_position[key] = player_id

    def fielder(self, ref: Any) -> Optional[_Track]:
        """The track for an engine fielder ref ({player_id, position})."""
        if not isinstance(ref, dict):
            return None
        track = self.tracks.get(ref.get("player_id"))
        if track is None:
            track = self.tracks.get(self.by_position.get(_position_key(ref.get("position"))))
        return track

    def cover(self, base: int) -> Optional[_Track]:
        return self.tracks.get(self.by_position.get(_COVER.get(base, "")))

    def runner(self, player_id: Any, start: Tuple[float, float], role: str = "runner") -> _Track:
        track = _Track(player_id, role, start)
        self.tracks[("r", player_id)] = track
        return track

    def anchor(self, t: float, label: str, **extra: Any) -> None:
        self.anchors.append(dict({"t_ms": _ms(t), "label": label}, **extra))

    def export(self) -> Dict[str, Any]:
        end = max([t.time for t in self.tracks.values()] + [self.ball.time] + [0.0])
        return {
            "duration_ms": _ms(end) + _END_PAD_MS,
            "players": [t.export() for t in self.tracks.values()],
            "ball": self.ball.segments,
            "anchors": sorted(self.anchors, key=lambda a: a["t_ms"]),
        }


def _seconds(value: Any, default: float, low: float, high: float) -> float:
    """A recorded time, or ``default`` when it is missing or not believable.
    (The engine reports 999 s for a throw by a fielder with no arm strength.)"""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if low <= value <= high else default


def _throw_seconds(event: Dict[str, Any], origin: Tuple[float, float],
                   target: Tuple[float, float]) -> float:
    return _seconds(event.get("throw_time"), max(_dist(origin, target) / 115.0, 0.3), 0.1, 6.0)


def _base_spot(base: int) -> Tuple[float, float]:
    """Where a fielder stands to take a throw at a base (just off the bag)."""
    x, y = BASES[base]
    if base == 4:
        return (-1.5, 2.5)
    centre = (0.0, _D)                      # middle of the diamond
    d = _dist((x, y), centre) or 1.0
    return (x + (centre[0] - x) / d * 2.5, y + (centre[1] - y) / d * 2.5)


def _route(start_base: int, end_base: int) -> List[Tuple[float, float]]:
    return [BASES[b] for b in range(start_base + 1, end_base + 1)]


# --------------------------------------------------------------------------- #
# Balls in play
# --------------------------------------------------------------------------- #

def build_in_play_tracks(*, game_id: Any, action_id: Any, defense: Dict[str, Any],
                         batter_id: Any, batter_side: str, trajectory: Optional[str],
                         depth: Optional[str], spray_angle_deg: Optional[float],
                         distance_ft: Optional[float], home_to_first_s: Optional[float],
                         fielder_id: Any, events: Optional[List[Dict[str, Any]]],
                         timing: Optional[Dict[str, Any]],
                         runner_moves: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """
    Tracks for one ball in play, or None when the record lacks what is needed
    (games stored before the engine emitted Play_Events / Runner_Moves).
    """
    if not events or runner_moves is None or spray_angle_deg is None or distance_ft is None:
        return None

    rng = seeded(game_id, action_id, "field")
    scene = _Scene(defense)
    timing = timing or {}
    spot = landing_point(spray_angle_deg, distance_ft)
    is_air = trajectory == "air"
    h2f = _seconds(home_to_first_s, 4.3, 3.3, 5.6)

    first = events[0]
    home_run = first.get("type") == "home_run"
    catch = next((e for e in events if e.get("type") == "catch"), None)
    caught = bool(catch and catch.get("result") == "out")
    fielded = next((e for e in events if e.get("type") == "fielded"), None)
    throws = [e for e in events if e.get("type") == "throw"]
    tag_ups = [e for e in events if e.get("type") == "tag_up"]

    # -- The batted ball -----------------------------------------------------
    scene.anchor(0.0, "contact")
    if home_run:
        flight = 3.9 + max(distance_ft - 330.0, 0.0) / 55.0
        scene.ball.fly("hit_air", 0.0, flight, (0.0, 0.0), spot, 3.0, 8.0)
        scene.anchor(flight, "home_run")
        ball_arrival = flight
    else:
        travel = _seconds(timing.get("ball_travel") or (catch or {}).get("t"), 2.5, 0.3, 8.0)
        if is_air:
            ball_arrival = scene.ball.fly("hit_air", 0.0, travel, (0.0, 0.0), spot,
                                          3.0, 5.0 if caught else 0.0)
        else:
            ball_arrival = scene.ball.fly("hit_ground", 0.0, travel, (0.0, 0.0), spot,
                                          1.0, 0.3, flat=True)

    # -- The fielder who plays it ---------------------------------------------
    primary = scene.fielder((catch or fielded or {}).get("fielder"))
    if primary is None and fielder_id is not None:
        primary = scene.tracks.get(fielder_id)
    t_ready = ball_arrival
    if home_run:
        # The nearest outfielder goes back to the wall and watches it leave.
        chaser = min((scene.tracks[scene.by_position[p]] for p in
                      ("leftfield", "centerfield", "rightfield") if p in scene.by_position),
                     key=lambda t: _dist(t.pos, spot), default=None)
        if chaser is not None:
            wall = landing_point(spray_angle_deg, fence_distance_ft(spray_angle_deg) - 6.0)
            chaser.move(0.35, ball_arrival - 0.3, wall, "run", "ready")
    elif primary is not None:
        if catch is not None:
            t_catch = _seconds(catch.get("t"), ball_arrival, 0.3, 8.0)
            primary.move(0.3, t_catch, spot, "run", "catch" if caught else "error")
            scene.anchor(t_catch, "catch" if caught else "error",
                         player_id=primary.player_id)
            if not caught:
                # Dropped: the ball falls and he picks it up.
                scene.ball.fly("loose", t_catch, 0.5, spot, _lerp(spot, (0.0, 0.0), -0.04), 4.0, 0.0)
                primary.move(t_catch + 0.2, t_catch + 1.1, scene.ball.pos, "run", "field")
            t_ready = max(scene.ball.time, t_catch)
        else:
            t_ready = _seconds((fielded or {}).get("t") or timing.get("field_time"),
                               ball_arrival + 1.0, 0.3, 14.0)
            retrieval = _seconds(timing.get("retrieval_time"), 0.8, 0.0, 4.0)
            t_reach = min(max(ball_arrival, t_ready - retrieval), t_ready)
            primary.move(0.3, t_reach, spot, "run", "field")
            primary.hold(t_ready, "field")
            scene.anchor(t_reach, "fielded", player_id=primary.player_id)
    holder = primary

    # -- Throws ---------------------------------------------------------------
    # ball_at[(runner_id, base)] = when the ball got there, to fit runner timing.
    ball_at: Dict[Tuple[Any, int], Tuple[float, str]] = {}
    for event in throws:
        base = int(event.get("base") or 0)
        if base not in (1, 2, 3, 4):
            continue
        thrower = scene.fielder(event.get("fielder")) or holder
        receiver = scene.fielder(event.get("to_fielder")) or scene.cover(base)
        t_start = max(_seconds(event.get("t"), 0.0, 0.0, 30.0), t_ready, scene.ball.time)
        target = _base_spot(base)
        origin = thrower.pos if thrower is not None else scene.ball.pos
        duration = _throw_seconds(event, origin, target)
        result = event.get("result")
        kind = event.get("error_kind")

        if thrower is not None and thrower is receiver:
            # Unassisted: he takes it to the bag himself.
            t_arrive = scene.ball.fly("carry", t_start, duration, origin, target, 3.5, 3.5, flat=True)
            thrower.move(t_start, t_arrive, target, "run", "catch")
            scene.anchor(t_arrive, {"out": "out", "safe": "safe"}.get(result, "error"),
                         base=base, runner_id=event.get("runner_id"))
            ball_at[(event.get("runner_id"), base)] = (t_arrive, result or "")
            t_ready = max(t_ready, t_arrive)
            continue

        if thrower is not None:
            thrower.hold(t_start, "throw")
        if receiver is not None:
            receiver.move(0.4, max(t_start, 0.9), target, "run", "ready")

        if result == "error" and kind == "throw":
            # Wide of the bag and past it.
            beyond = _lerp(origin, target, 1.0 + 28.0 / max(_dist(origin, target), 1.0))
            wide = (beyond[0] + rng.uniform(-9, 9), beyond[1] + rng.uniform(-9, 9))
            t_arrive = scene.ball.fly("throw", t_start, duration * 1.2, origin, wide, 5.5, 0.0)
        else:
            t_arrive = scene.ball.fly("throw", t_start, duration, origin, target, 5.5, 4.5)
            if result == "error":
                # In the glove and out again.
                scene.ball.fly("loose", t_arrive, 0.6, target,
                               (target[0] + rng.uniform(-7, 7), target[1] + rng.uniform(-7, 7)),
                               4.0, 0.0)
        if receiver is not None:
            receiver.hold(t_arrive, "catch" if result != "error" else "error")
        scene.anchor(t_start, "throw", base=base)
        scene.anchor(t_arrive, {"out": "out", "safe": "safe"}.get(result, "error"), base=base,
                     runner_id=event.get("runner_id"))
        ball_at[(event.get("runner_id"), base)] = (t_arrive, result or "")
        if result != "error":
            holder = receiver
        t_ready = max(t_ready, t_arrive + _seconds(event.get("catch_time"), 0.0, 0.0, 2.0))

    # One throw in for a tag-up (the lead runner's), arriving after him.
    tag_by_runner = {e.get("runner_id"): e for e in tag_ups}
    if caught and tag_ups and not throws and primary is not None:
        lead = max(tag_ups, key=lambda e: int(e.get("base") or 0))
        base = int(lead.get("base") or 4)
        receiver = scene.fielder(lead.get("to_fielder")) or scene.cover(base)
        t_catch = _seconds(catch.get("t"), ball_arrival, 0.3, 8.0)
        t_start = t_catch + 0.45
        if receiver is not None:
            receiver.move(0.4, t_start, _base_spot(base), "run", "ready")
        primary.hold(t_start, "throw")
        runner_arrives = t_catch + _seconds(lead.get("runner_time"), 4.0, 1.0, 9.0)
        duration = max(_throw_seconds(lead, primary.pos, _base_spot(base)),
                       runner_arrives - t_start + 0.2)
        t_arrive = scene.ball.fly("throw", t_start, duration, primary.pos, _base_spot(base), 5.5, 4.5)
        if receiver is not None:
            receiver.hold(t_arrive, "catch")
        scene.anchor(t_start, "throw", base=base)

    t_defense = max(t_ready, scene.ball.time)

    # -- Runners --------------------------------------------------------------
    box = (-3.2 if batter_side == "R" else 3.2, 0.0)
    for move in runner_moves:
        runner_id = move.get("runner_id")
        start_base = int(move.get("from") or 0)
        end_base = move.get("to")
        is_batter = start_base == 0
        track = scene.runner(runner_id, box if is_batter else BASES[start_base],
                             "batter" if is_batter else "runner")
        leg = h2f if is_batter else _PER_BASE_S
        t_go = 0.25 if is_batter else 0.15

        if home_run:
            route = _route(start_base, 4)
            track.run_path(route, 0.6, 0.6 + _TROT_PER_BASE_S * len(route), "score")
            continue

        # Out, and the record says where the ball beat him.
        out_at = next(((base, t) for (rid, base), (t, res) in ball_at.items()
                       if rid == runner_id and res == "out"), None)
        if move.get("out"):
            if is_batter and caught:
                # Out in the air: he runs it out until the catch.
                t_catch = _seconds(catch.get("t"), ball_arrival, 0.3, 8.0)
                frac = min((t_catch - t_go) / max(leg, 0.1), 0.95)
                track.move(t_go, t_catch, _lerp(box, BASES[1], max(frac, 0.1)), "run", "out")
            elif out_at is not None:
                base, t_ball = out_at
                route = _route(start_base, base) or [BASES[base]]
                track.run_path(route, t_go, max(t_ball + 0.12, t_go + 0.8), "out")
            else:
                # Out with no throw recorded for him (rare): stopped between bases.
                target = BASES[min(start_base + 1, 4)]
                track.move(t_go, max(t_defense, t_go + 1.0),
                           _lerp(track.pos, target, 0.5), "run", "out")
            continue

        if end_base is None:
            # Neither out nor on a base: leave him where he started.
            track.hold(t_defense, "ready")
            continue
        end_base = int(end_base)
        arrive_state = "score" if end_base == 4 else "safe"
        bases_run = end_base - start_base

        tag = tag_by_runner.get(runner_id)
        if caught and not is_batter:
            t_catch = _seconds(catch.get("t"), ball_arrival, 0.3, 8.0)
            # Lead off, come back, and go on the catch if he tagged.
            lead_pt = _lerp(BASES[start_base], BASES[min(start_base + 1, 4)], 0.14)
            track.move(0.2, t_catch * 0.55, lead_pt, "run")
            track.move(t_catch * 0.55, t_catch, BASES[start_base], "run", "ready")
            if bases_run > 0:
                t_arrive = t_catch + _seconds((tag or {}).get("runner_time"),
                                              _PER_BASE_S * bases_run + 0.3, 1.0, 14.0)
                track.run_path(_route(start_base, end_base), t_catch + 0.25, t_arrive, arrive_state)
            continue

        if bases_run <= 0:
            # Held his base: a short lead and back.
            lead_pt = _lerp(BASES[start_base], BASES[min(start_base + 1, 4)], 0.1)
            track.move(0.2, 1.1, lead_pt, "run")
            track.move(1.1, 2.0, BASES[start_base], "run", "ready")
            continue

        # Safe. His own pace, but home by the time the defence has the ball
        # under control, and never slower than the play allows.
        natural = t_go + leg + _PER_BASE_S * (bases_run - 1) if is_batter else t_go + _PER_BASE_S * bases_run
        t_arrive = max(min(natural, t_defense + 0.9), natural * 0.7)
        beaten = next((t for (rid, base), (t, res) in ball_at.items()
                       if rid == runner_id and base == end_base and res == "safe"), None)
        if beaten is not None:
            t_arrive = min(t_arrive, beaten - 0.12)
        track.run_path(_route(start_base, end_base), t_go, max(t_arrive, t_go + 0.6), arrive_state)

    return scene.export()


# --------------------------------------------------------------------------- #
# Steals and pickoffs
# --------------------------------------------------------------------------- #

def build_attempt_tracks(*, game_id: Any, action_id: Any, defense: Dict[str, Any],
                         batter_id: Any, batter_side: str, attempt: Dict[str, Any],
                         runner_moves: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """
    Tracks for a steal or pickoff attempt, or None when the record lacks the
    runner (games stored before the engine emitted it).

    For a steal the throw goes to whoever normally covers the base being
    stolen. The engine records the fielder at the base the runner left, which
    is not where a throw on a steal goes.
    """
    kind = attempt.get("type")
    runner_id = attempt.get("runner_id")
    from_base = attempt.get("from_base")
    if runner_moves is None or runner_id is None or from_base not in (1, 2, 3):
        return None

    rng = seeded(game_id, action_id, "attempt")
    scene = _Scene(defense)
    result = (attempt.get("result") or "").replace("_", " ")
    moves = {m.get("runner_id"): m for m in runner_moves}
    pitcher = scene.tracks.get(scene.by_position.get("pitcher"))
    catcher = scene.tracks.get(scene.by_position.get("catcher"))
    box = (-3.2 if batter_side == "R" else 3.2, 0.0)
    if batter_id is not None:
        scene.runner(batter_id, box, "batter")

    error = "error" in result
    runners: Dict[Any, _Track] = {}
    for move in runner_moves:
        start = int(move.get("from") or 0)
        if start in (1, 2, 3):
            runners[move.get("runner_id")] = scene.runner(move.get("runner_id"), BASES[start])

    def finish(track: _Track, move: Dict[str, Any], t_from: float) -> None:
        """Send a runner on to where the record leaves him."""
        start = int(move.get("from") or 0)
        end = move.get("to")
        if end is None or int(end) <= start:
            return
        end = int(end)
        current = track.pos
        if _dist(BASES[end], current) < 1.0:
            return                              # already there
        route = [BASES[b] for b in range(start + 1, end + 1)
                 if _dist(BASES[b], current) > 1.0 or b == end]
        track.run_path(route, t_from, t_from + 1.2 + _PER_BASE_S * 0.75 * len(route),
                       "score" if end == 4 else "safe")

    target_track = runners.get(runner_id)
    if target_track is None:
        return None
    move = moves.get(runner_id, {})

    if kind == "pickoff":
        base = int(from_base)
        receiver = scene.fielder(attempt.get("receiver")) or scene.cover(base)
        spot = _base_spot(base)
        lead_pt = _lerp(BASES[base], BASES[base + 1], 0.13)
        target_track.move(0.0, 0.7, lead_pt, "run", "ready")
        if receiver is not None:
            receiver.move(0.1, 0.8, spot, "run", "ready")
        t_throw = 1.0
        if pitcher is not None:
            pitcher.hold(t_throw, "throw")
        scene.anchor(t_throw, "throw", base=base)
        origin = pitcher.pos if pitcher is not None else MOUND
        if error:
            beyond = _lerp(origin, spot, 1.0 + 30.0 / max(_dist(origin, spot), 1.0))
            t_ball = scene.ball.fly("throw", t_throw, 0.75, origin,
                                    (beyond[0] + rng.uniform(-8, 8), beyond[1] + rng.uniform(-8, 8)),
                                    5.5, 0.0)
            target_track.move(t_throw + 0.05, t_ball, BASES[base], "slide", "safe")
            scene.anchor(t_ball, "error", base=base)
            for rid, track in runners.items():
                finish(track, moves.get(rid, {}), t_ball + 0.1)
        else:
            t_ball = scene.ball.fly("throw", t_throw, 0.55, origin, spot, 5.5, 3.0)
            if receiver is not None:
                receiver.hold(t_ball, "catch")
            picked_off = bool(move.get("out"))
            t_back = t_ball + (0.15 if picked_off else -0.12)
            target_track.move(t_throw + 0.05, t_back, BASES[base], "slide",
                              "out" if picked_off else "safe")
            scene.anchor(t_ball, "out" if picked_off else "safe", base=base, runner_id=runner_id)
        return scene.export()

    if kind != "steal":
        return None

    # A steal: the pitch, the runner going, the catcher's throw.
    target_base = int(from_base) + 1
    cover = catcher if target_base == 4 else scene.cover(target_base)
    spot = _base_spot(target_base)
    lead_pt = _lerp(BASES[from_base], BASES[target_base], 0.12)
    target_track.move(0.0, 0.5, lead_pt, "run", "ready")
    t_pitch = 0.7
    if pitcher is not None:
        pitcher.hold(t_pitch, "throw")
    t_caught_pitch = scene.ball.fly("pitch", t_pitch, 0.45, MOUND, (0.0, -3.0), 5.8, 2.5)
    scene.anchor(t_pitch, "pitch")

    t_runner_go = t_pitch - 0.1
    if target_base == 4:
        # Stealing home: the play is at the plate when the pitch arrives.
        safe = not move.get("out")
        t_slide = t_caught_pitch + (-0.1 if safe else 0.25)
        target_track.run_path([BASES[4]], t_runner_go, t_slide, "score" if safe else "out")
        scene.anchor(t_caught_pitch, "safe" if safe else "out", base=4, runner_id=runner_id)
        if error:
            scene.ball.fly("loose", t_caught_pitch, 0.6, (0.0, -3.0),
                           (rng.uniform(-12, 12), -18.0), 2.5, 0.0)
        for rid, track in runners.items():
            if rid != runner_id:
                finish(track, moves.get(rid, {}), t_pitch)
        return scene.export()

    if cover is not None:
        cover.move(t_pitch, t_caught_pitch + 0.55, spot, "run", "ready")
    t_throw = t_caught_pitch + 0.75           # the catcher's exchange
    if catcher is not None:
        catcher.hold(t_throw, "throw")
    scene.anchor(t_throw, "throw", base=target_base)
    throw_s = 1.15 if target_base == 2 else 0.85
    origin = catcher.pos if catcher is not None else (0.0, -3.0)

    if error:
        beyond = _lerp(origin, spot, 1.0 + 45.0 / max(_dist(origin, spot), 1.0))
        t_ball = scene.ball.fly("throw", t_throw, throw_s * 1.25, origin,
                                (beyond[0] + rng.uniform(-10, 10), beyond[1] + rng.uniform(-10, 10)),
                                5.0, 0.0)
        target_track.run_path([BASES[target_base]], t_runner_go, t_ball - 0.3, "safe")
        scene.anchor(t_ball, "error", base=target_base)
        for rid, track in runners.items():
            finish(track, moves.get(rid, {}), t_ball + 0.1 if rid == runner_id else t_pitch)
        return scene.export()

    t_ball = scene.ball.fly("throw", t_throw, throw_s, origin, spot, 5.0, 2.0)
    if cover is not None:
        cover.hold(t_ball, "catch")
    caught_stealing = bool(move.get("out"))
    t_slide = t_ball + (0.15 if caught_stealing else -0.15)
    target_track.run_path([BASES[target_base]], t_runner_go, t_slide,
                          "out" if caught_stealing else "safe")
    scene.anchor(t_ball, "out" if caught_stealing else "safe", base=target_base, runner_id=runner_id)
    return scene.export()
