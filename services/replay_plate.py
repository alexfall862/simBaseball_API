# services/replay_plate.py
"""
Plate-view choreography for the game replay (docs/game_replay_plan.md §6).

The engine knows a pitch's type, whether it finished inside or outside the
zone, and what the batter did. It has no coordinates. This module invents the
rest, consistently with that record: where the pitch crossed, how it moved,
where it was released.

Everything is deterministic: the same game and action always give the same
pitch. Nothing here touches the global ``random`` module or the database.

Coordinates are the catcher's view, in feet:
  x  across the plate, 0 = middle, positive = the catcher's right (first-base
     side). A right-handed batter stands at negative x.
  z  height above the ground.
  d  distance from the front of the plate (the pitch travels from RELEASE_D to 0).
"""

import random
from typing import Any, Dict, List, Optional

from services.replay_display import pitch_family, pitch_velocity_mph, seeded

# Strike zone edges (feet). Half-width is half the plate plus a ball's radius.
ZONE_HALF_WIDTH = 0.83
ZONE_BOTTOM = 1.6
ZONE_TOP = 3.4
RELEASE_D = 55.0            # mound distance less the pitcher's stride

ZONE = {"left": -ZONE_HALF_WIDTH, "right": ZONE_HALF_WIDTH,
        "bottom": ZONE_BOTTOM, "top": ZONE_TOP}

# Arm slot -> (how far to the pitcher's arm side, release height), feet.
_ARM_SLOTS = {
    "overhead": (1.0, 6.4),
    "3/4": (1.9, 5.8),
    "sidearm": (3.0, 4.3),
    "submarine": (2.6, 2.6),
}

_INCH = 1.0 / 12.0


def _arm_slot(arm_angle: Optional[str]):
    text = (arm_angle or "").lower()
    for key, slot in _ARM_SLOTS.items():
        if text.startswith(key):
            return slot
    return _ARM_SLOTS["3/4"]


def batter_side(batter_hand: Optional[str], pitcher_hand: Optional[str]) -> str:
    """Which side the batter hits from: 'L' or 'R'. A switch hitter bats
    opposite the pitcher's throwing hand."""
    hand = (batter_hand or "R").upper()[:1]
    if hand == "S":
        return "L" if (pitcher_hand or "R").upper()[:1] == "R" else "R"
    return "L" if hand == "L" else "R"


def classify_call(result: Optional[str], descriptor: Optional[str],
                  is_hbp: bool) -> str:
    """The pitch-level call from the engine's Outcomes triplet."""
    if is_hbp or result == "HBP":
        return "hit_by_pitch"
    if result == "Strike":
        if descriptor == "Foul":
            return "foul"
        return "swinging_strike" if descriptor == "Swinging" else "called_strike"
    if result == "Ball":
        return "ball"
    return "in_play"


def _in_zone_spot(rng: random.Random, height: str):
    mode_z = {"up": ZONE_TOP - 0.35, "low": ZONE_BOTTOM + 0.35}.get(
        height, (ZONE_TOP + ZONE_BOTTOM) / 2)
    edge = 1.2 * _INCH                      # stay clear of the lines
    x = rng.triangular(-ZONE_HALF_WIDTH + edge, ZONE_HALF_WIDTH - edge, 0.0)
    z = rng.triangular(ZONE_BOTTOM + edge, ZONE_TOP - edge, mode_z)
    return x, z


def _edge_spot(rng: random.Random, glove_sign: int, height: str,
               low_in: float, high_in: float, outside: bool):
    """A spot ``low_in``-``high_in`` inches from one zone edge, outside or
    inside it. The edge is picked the way the pitch type usually misses."""
    weights = {
        "low": {"below": 50, "glove": 25, "arm": 15, "above": 10},
        "up": {"above": 40, "arm": 25, "glove": 20, "below": 15},
    }.get(height, {"below": 25, "glove": 25, "arm": 25, "above": 25})
    side = rng.choices(list(weights), weights=list(weights.values()), k=1)[0]
    miss = rng.uniform(low_in, high_in) * _INCH * (1 if outside else -1)

    if side in ("below", "above"):
        x = rng.uniform(-ZONE_HALF_WIDTH, ZONE_HALF_WIDTH)
        z = ZONE_BOTTOM - miss if side == "below" else ZONE_TOP + miss
    else:
        sign = glove_sign if side == "glove" else -glove_sign
        x = sign * (ZONE_HALF_WIDTH + miss)
        z = rng.uniform(ZONE_BOTTOM, ZONE_TOP)
    return x, max(z, 0.15)


def build_pitch(*, game_id: Any, action_id: Any, pitch_type: Optional[str],
                result: Optional[str], descriptor: Optional[str],
                final_location: Optional[str], is_hbp: bool = False,
                is_wild_pitch: bool = False, batter_hand: Optional[str] = None,
                pitcher_hand: Optional[str] = None, arm_angle: Optional[str] = None,
                throw_power: Any = None) -> Dict[str, Any]:
    """
    One pitch for the plate view.

    ``final_location`` is the engine's "Inside" / "Outside" (of the zone).
    When it is missing (games stored before it was kept) the call decides:
    a called strike is in the zone, a taken ball is not, and a swing is in the
    zone 70% of the time.
    """
    rng = seeded(game_id, action_id, "pitch")
    call = classify_call(result, descriptor, is_hbp)
    p_hand = "L" if (pitcher_hand or "R").upper()[:1] == "L" else "R"
    side = batter_side(batter_hand, p_hand)
    batter_x = -1 if side == "R" else 1             # which side of the plate he stands
    glove_sign = 1 if p_hand == "R" else -1         # a RHP's glove side is +x
    off_mph, break_glove_in, drop_in, height = pitch_family(pitch_type)

    if final_location in ("Inside", "Outside"):
        in_zone = final_location == "Inside"
    elif call == "called_strike":
        in_zone = True
    elif call in ("ball", "hit_by_pitch"):
        in_zone = False
    else:
        in_zone = rng.random() < 0.7

    framed = call == "called_strike" and not in_zone       # catcher stole a strike
    missed_call = call == "ball" and in_zone                # taken in the zone, called a ball
    swung = call in ("swinging_strike", "foul", "in_play")

    if call == "hit_by_pitch":
        x = batter_x * rng.uniform(1.55, 2.2)
        z = rng.uniform(2.0, 4.6)
    elif is_wild_pitch and not in_zone:
        # In the dirt or well wide, past the catcher.
        if rng.random() < 0.65:
            x, z = rng.uniform(-1.6, 1.6), rng.uniform(0.15, 0.7)
        else:
            x, z = rng.choice((-1, 1)) * rng.uniform(2.0, 3.0), rng.uniform(1.0, 4.5)
    elif framed:
        x, z = _edge_spot(rng, glove_sign, height, 0.4, 2.0, outside=True)
    elif missed_call:
        x, z = _edge_spot(rng, glove_sign, height, 0.2, 1.5, outside=False)
    elif in_zone:
        x, z = _in_zone_spot(rng, height)
    elif swung:
        x, z = _edge_spot(rng, glove_sign, height, 1.0, 5.0, outside=True)   # a chase
    else:
        x, z = _edge_spot(rng, glove_sign, height, 2.0, 9.0, outside=True)   # a take

    # Movement, catcher's view, with a little pitch-to-pitch variation.
    break_x = glove_sign * break_glove_in * rng.uniform(0.8, 1.2) * _INCH
    drop = drop_in * rng.uniform(0.85, 1.15) * _INCH

    arm_side, release_z = _arm_slot(arm_angle)
    # A pitcher's throwing arm is on the catcher's left for a right-hander.
    release_x = (-arm_side if p_hand == "R" else arm_side) + rng.uniform(-0.12, 0.12)
    release_z += rng.uniform(-0.1, 0.1)

    velocity = pitch_velocity_mph(pitch_type, throw_power, seeded(game_id, action_id, "velocity"))
    # Average speed over the flight is a few percent under the release speed.
    flight_ms = int(round(RELEASE_D / (velocity * 1.4667 * 0.955) * 1000))

    # The ball starts on a straight line that would miss by the amount of
    # break, and the break pulls it onto the recorded location.
    path: List[Dict[str, float]] = []
    for i in range(7):
        t = i / 6.0
        px = release_x + (x - break_x - release_x) * t + break_x * t * t
        pz = release_z + (z + drop - release_z) * t - drop * t * t
        path.append({"t": round(t, 3), "x": round(px, 3), "z": round(max(pz, 0.12), 3),
                     "d": round(RELEASE_D * (1 - t), 2)})

    if call == "hit_by_pitch":
        batter_action, contact = "hit_by_pitch", None
    elif swung:
        batter_action = "swing"
        contact = {"swinging_strike": "miss", "foul": "foul", "in_play": "in_play"}[call]
    else:
        batter_action, contact = "take", None

    return {
        "pitch_type": pitch_type,
        "velocity_mph": velocity,
        "call": call,
        "in_zone": in_zone,
        "framed": framed,
        "missed_call": missed_call,
        "wild": bool(is_wild_pitch),
        "location": {"x": round(x, 3), "z": round(z, 3)},
        "release": {"x": round(release_x, 3), "z": round(release_z, 3), "d": RELEASE_D},
        "break_in": {"x": round(break_x * 12, 1), "drop": round(drop * 12, 1)},
        "flight_ms": flight_ms,
        "path": path,
        "pitcher_hand": p_hand,
        "batter": {"side": side, "action": batter_action, "contact": contact},
    }
