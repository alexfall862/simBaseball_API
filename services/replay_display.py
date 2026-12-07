# services/replay_display.py
"""
Display stats for the game replay (docs/game_replay_plan.md section 6).

Turns the engine's ratings and categories into numbers a viewer can show:
pitch velocity, exit velocity, distance, home-to-first time. These are
flavour for the replay and clips only. They are not stored or aggregated, and
the engine never reads them.

Rules:

- Pure functions. No database access.
- All noise is seeded from (game, action, purpose), so a replay always shows
  the same numbers. Nothing here touches the global ``random`` module.
- Inputs are *effective* ratings (after in-game fatigue), so velocity falls as
  a pitcher tires.
- A number never contradicts the record: distance stays inside the recorded
  depth zone, a home run clears the fence.

Ratings come from the internal play-by-play view and must stay server-side.
Only the derived numbers leave the API. Bump DISPLAY_VERSION when a formula
changes: old games will then show different numbers.
"""

import random
from typing import Any, Dict, Optional, Tuple

DISPLAY_VERSION = 1

# One standard field for every park (feet).
FENCE_LINE_FT = 330.0      # down each foul line
FENCE_CENTER_FT = 400.0    # straightaway centre
FOUL_LINE_DEG = 45.0       # fair territory is -45 (left line) .. +45 (right line)


def seeded(game_id: Any, action_id: Any, purpose: str) -> random.Random:
    """A private random stream for one purpose on one action."""
    return random.Random(f"replay:{game_id}:{action_id}:{purpose}")


def _num(value: Any, default: float = 50.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------- #
# Pitches
# --------------------------------------------------------------------------- #

# Pitch families: (mph below the pitcher's fastball, horizontal break in
# inches toward the pitcher's glove side (+) or arm side (-), vertical drop in
# inches beyond a straight line, typical target height: "up" | "mid" | "low").
_PITCH_FAMILIES: Dict[str, Tuple[float, float, float, str]] = {
    "four-seam fastball": (0.0, -3.0, 2.0, "up"),
    "fastball":           (0.0, -3.0, 2.0, "up"),
    "two-seam fastball":  (1.5, -8.0, 5.0, "mid"),
    "sinker":             (2.0, -8.0, 8.0, "low"),
    "cutter":             (3.5, 3.0, 5.0, "mid"),
    "splitter":           (6.5, -4.0, 12.0, "low"),
    "forkball":           (8.0, -3.0, 14.0, "low"),
    "slider":             (7.5, 7.0, 9.0, "low"),
    "sweeper":            (9.5, 13.0, 8.0, "mid"),
    "slurve":             (10.5, 9.0, 13.0, "low"),
    "change up":          (8.5, -7.0, 10.0, "low"),
    "changeup":           (8.5, -7.0, 10.0, "low"),
    "circle change":      (9.0, -9.0, 10.0, "low"),
    "curveball":          (13.5, 5.0, 17.0, "low"),
    "knuckle curve":      (12.0, 4.0, 16.0, "low"),
    "screwball":          (11.0, -10.0, 12.0, "low"),
    "knuckleball":        (20.0, 0.0, 12.0, "mid"),
    "eephus":             (30.0, 0.0, 24.0, "mid"),
}
_DEFAULT_FAMILY = (6.0, 0.0, 8.0, "mid")


def pitch_family(pitch_type: Optional[str]) -> Tuple[float, float, float, str]:
    """(mph off the fastball, glove-side break in, drop in, target height)."""
    return _PITCH_FAMILIES.get((pitch_type or "").strip().lower(), _DEFAULT_FAMILY)


def fastball_mph(throw_power: Any) -> float:
    """
    A pitcher's fastball speed from effective throw power, with no noise.
    Rating 50 is 91 mph; each point is 0.2 mph (80 -> 97, 20 -> 85).
    """
    return 91.0 + (_num(throw_power) - 50.0) * 0.2


def pitch_velocity_mph(pitch_type: Optional[str], throw_power: Any,
                       rng: random.Random) -> float:
    """Displayed speed of one pitch."""
    off, _, _, _ = pitch_family(pitch_type)
    mph = fastball_mph(throw_power) - off + rng.gauss(0.0, 0.9)
    return round(_clamp(mph, 45.0, 105.0), 1)


# --------------------------------------------------------------------------- #
# Batted balls
# --------------------------------------------------------------------------- #

# Contact type -> typical exit velocity (mph) at 50 power.
_EXIT_VELO_BASE = {
    "barrel": 105.0, "solid": 98.0, "burner": 95.0, "flare": 81.0,
    "under": 86.0, "topped": 79.0, "weak": 66.0,
}

# Depth zone -> (nearest, farthest) distance from home plate in feet, as a
# share of the fence distance in that direction for outfield zones (so a deep
# fly never lands beyond the wall and a home run always does).
_INFIELD_FT = {
    "catcher": (3.0, 25.0),
    "mound": (45.0, 70.0),
    "shallow_if": (60.0, 100.0),
    "middle_if": (100.0, 135.0),
    "deep_if": (135.0, 175.0),
}
_OUTFIELD_SHARE = {
    "shallow_of": (0.55, 0.70),
    "middle_of": (0.70, 0.86),
    "deep_of": (0.86, 0.985),
}
_HOME_RUN_SHARE = (1.03, 1.20)

# Direction -> centre of that slice of fair territory, in degrees from
# straightaway centre (negative = left field).
_DIRECTION_DEG = {
    "far left": -39.0, "left": -26.0, "center left": -13.0, "dead center": 0.0,
    "center right": 13.0, "right": 26.0, "far right": 39.0,
}


def fence_distance_ft(angle_deg: float) -> float:
    """Distance to the wall along a spray angle on the standard field."""
    t = min(abs(angle_deg) / FOUL_LINE_DEG, 1.0)
    return FENCE_CENTER_FT - (FENCE_CENTER_FT - FENCE_LINE_FT) * (t ** 1.6)


def exit_velocity_mph(contact_type: Optional[str], power: Any,
                      rng: random.Random) -> Optional[float]:
    base = _EXIT_VELO_BASE.get((contact_type or "").lower())
    if base is None:
        return None
    mph = base + (_num(power) - 50.0) * 0.12 + rng.gauss(0.0, 2.2)
    return round(_clamp(mph, 45.0, 121.0), 1)


def spray_angle_deg(direction: Optional[str], rng: random.Random) -> Optional[float]:
    """Spray angle inside the recorded direction slice (always fair)."""
    centre = _DIRECTION_DEG.get((direction or "").lower())
    if centre is None:
        return None
    return round(_clamp(centre + rng.uniform(-5.5, 5.5), -44.0, 44.0), 1)


def batted_ball_distance_ft(depth: Optional[str], angle_deg: float, power: Any,
                            rng: random.Random) -> Optional[float]:
    """
    Where the ball comes down (fly balls) or is fielded (ground balls), in
    feet from home plate, inside the recorded depth zone. More power sits
    deeper in the zone.
    """
    depth = (depth or "").lower()
    lean = _clamp((_num(power) - 50.0) / 100.0, -0.3, 0.3)       # -0.3 .. +0.3
    spot = _clamp(rng.random() * 0.7 + 0.15 + lean, 0.0, 1.0)     # position in zone
    if depth in _INFIELD_FT:
        low, high = _INFIELD_FT[depth]
        return round(low + (high - low) * rng.random(), 1)
    fence = fence_distance_ft(angle_deg)
    if depth == "homerun":
        low, high = _HOME_RUN_SHARE
    elif depth in _OUTFIELD_SHARE:
        low, high = _OUTFIELD_SHARE[depth]
    else:
        return None
    return round(fence * (low + (high - low) * spot), 1)


def home_to_first_seconds(speed: Any) -> float:
    """The engine's own home-to-first time for a speed rating (no noise)."""
    return round(4.3 * (1.0 - (_num(speed) - 50.0) * 0.005), 2)


def batted_ball_display(*, contact_type: Optional[str], direction: Optional[str],
                        depth: Optional[str], air_or_ground: Optional[str],
                        power: Any, speed: Any, hang_time: Any,
                        game_id: Any, action_id: Any) -> Dict[str, Any]:
    """Everything shown for one ball in play, plus where it lands."""
    angle = spray_angle_deg(direction, seeded(game_id, action_id, "spray"))
    distance = None
    if angle is not None:
        distance = batted_ball_distance_ft(depth, angle, power,
                                           seeded(game_id, action_id, "distance"))
    out: Dict[str, Any] = {
        "contact": contact_type,
        "trajectory": air_or_ground,
        "exit_velocity_mph": exit_velocity_mph(
            contact_type, power, seeded(game_id, action_id, "exit_velo")),
        "spray_angle_deg": angle,
        "distance_ft": distance,
        "home_to_first_s": home_to_first_seconds(speed) if speed is not None else None,
    }
    try:
        if hang_time is not None and air_or_ground == "air":
            out["hang_time_s"] = round(float(hang_time), 2)
    except (TypeError, ValueError):
        pass
    return out
