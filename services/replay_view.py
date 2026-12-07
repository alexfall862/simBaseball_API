# services/replay_view.py
"""
Game replay: matchup manifest and view payloads (docs/game_replay_plan.md §6).

A game is divided into **matchups** (one pitcher against one batter). A
matchup is an ordered list of **beats**: each pitch, each steal or pickoff
attempt, an intentional walk. A pitch put in play carries the batted ball as
well. The replay viewer plays one matchup at a time.

  build_manifest(...)  every matchup in a game, for lists and navigation
  build_view(...)      one matchup, with everything the renderer draws

This module reads the *internal* play-by-play view, which includes ratings.
Nothing it returns may contain a rating: only derived display numbers
(services.replay_display) and positions (services.replay_plate) go out.

A beat that happens on the field (a ball in play, a steal, a pickoff) carries
``field_tracks`` from services.replay_field: where every fielder, runner and
the ball is over time. It is null for games stored before the engine emitted
the play events and runner moves the tracks are built from.
"""

from typing import Any, Dict, List, Optional

from sqlalchemy import text as sa_text

from services import pbp_normalize as N
from services.pbp_codec import load_pbp
import logging

from services.replay_display import DISPLAY_VERSION, batted_ball_display
from services.replay_highlights import (
    DEFAULT_REEL_LENGTH, annotate as annotate_highlights, pick_highlights,
)
from services.replay_field import FIELD, build_attempt_tracks, build_in_play_tracks
from services.replay_plate import ZONE, batter_side, build_pitch

logger = logging.getLogger("app")

REPLAY_VIEW_VERSION = 2

# Umpires are not players. Their ids sit far above any player id and only
# seed a face.
UMPIRE_ID_BASE = 900_000_000

PLAYBACK = {"width": 960, "height": 540, "fps": 30,
            "between_pitches_ms": 900, "result_hold_ms": 1400}

_FIELD_POSITIONS = (
    ("Catcher", "catcher"), ("First Base", "firstbase"), ("Second Base", "secondbase"),
    ("Third Base", "thirdbase"), ("Shortstop", "shortstop"), ("Left Field", "leftfield"),
    ("Center Field", "centerfield"), ("Right Field", "rightfield"),
)

# Play_Timing keys that are times. The rest of that block is fielder ratings.
_TIMING_KEYS = ("ball_travel", "reaction_time", "reach_time_modified",
                "retrieval_time", "field_time")

_CALL_TEXT = {
    "ball": "Ball", "called_strike": "Called strike", "swinging_strike": "Swinging strike",
    "foul": "Foul", "hit_by_pitch": "Hit by pitch", "in_play": "In play",
}


LEAGUE_LOGOS = {
    "college": "https://calebrose.io/simfba-logo-cdn/icons/simcbl.png",
    "pro": "https://calebrose.io/simfba-logo-cdn/icons/simplb.png",
}


def league_for_level(level: Any) -> Dict[str, Any]:
    """The league a level belongs to, for its logo: college up to level 3, pro above."""
    try:
        kind = "college" if int(level) <= 3 else "pro"
    except (TypeError, ValueError):
        kind = "pro"
    return {"kind": kind, "level": level, "logo_url": LEAGUE_LOGOS[kind]}


# Play naming lives with the play-by-play normalizer, which the v2 feed shares.
play_text = N.play_text


class ReplayNotAvailable(LookupError):
    """The game has no stored play-by-play (never stored, or pruned)."""


# --------------------------------------------------------------------------- #
# Small readers over a raw action
# --------------------------------------------------------------------------- #

def _pid(ref: Any) -> Optional[int]:
    p = N._player(ref)
    return p["id"] if p else None


def _engine_value(raw: Dict[str, Any], key: str) -> Any:
    """A value from the engine's Viz block, else its Interaction_Data."""
    viz = raw.get("Viz")
    if isinstance(viz, dict) and viz.get(key) is not None:
        return viz[key]
    interaction = raw.get("Interaction_Data")
    if isinstance(interaction, dict):
        return interaction.get(key)
    return None


def _bases(raw: Dict[str, Any], keys) -> Dict[str, Optional[int]]:
    return {label: _pid(raw.get(key)) for label, key in zip(("1B", "2B", "3B"), keys)}


def _defense(raw: Dict[str, Any]) -> Dict[str, Optional[int]]:
    defense = {position: _pid(raw.get(key)) for key, position in _FIELD_POSITIONS}
    defense["pitcher"] = _pid(raw.get("Pitcher"))
    return defense


def _tracks(build, raw: Dict[str, Any], **kwargs: Any) -> Optional[Dict[str, Any]]:
    """Run a field choreographer; a failure costs the picture, not the view."""
    try:
        return build(**kwargs)
    except Exception:
        logger.exception("replay: field tracks failed for action %s", raw.get("ID"))
        return None


def _half(raw: Dict[str, Any]) -> Optional[str]:
    half = N.none_to_null(raw.get("Inning Half"))
    return half.lower() if isinstance(half, str) else None


# --------------------------------------------------------------------------- #
# Grouping
# --------------------------------------------------------------------------- #

def group_matchups(raw_actions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Split a game's raw actions into matchups, with the same rule as the v2
    play-by-play (pbp_normalize.group_at_bats): a matchup ends on the action
    that ends the plate appearance, or when the half-inning changes (a
    half-inning ended by a pickoff or caught stealing leaves a matchup with no
    plate result).

    Each matchup: ``{"n": 1-based number, "actions": [raw...], "summary": the
    v2 at-bat summary}``.
    """
    matchups: List[Dict[str, Any]] = []
    cur_raw: List[Dict[str, Any]] = []
    cur_norm: List[Dict[str, Any]] = []
    cur_key = None

    def flush() -> None:
        if cur_raw:
            summary = N._finalize_at_bat(list(cur_norm))
            matchup = {"n": len(matchups) + 1, "actions": list(cur_raw), "summary": summary}
            if summary.get("play"):
                matchup["play"] = summary["play"]
            matchups.append(matchup)
            cur_raw.clear()
            cur_norm.clear()

    for raw in raw_actions:
        if not isinstance(raw, dict):
            continue
        norm = N.normalize_action(raw)
        key = (norm.get("inning"), norm.get("half"))
        if cur_raw and key != cur_key:
            flush()
        cur_key = key
        cur_raw.append(raw)
        cur_norm.append(norm)
        if norm.get("ab_over"):
            flush()
            cur_key = None
    flush()
    return matchups


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #

def _manifest_entry(matchup: Dict[str, Any]) -> Dict[str, Any]:
    summary = matchup["summary"]
    actions = matchup["actions"]
    events = summary.get("events") or []
    runs = len(summary.get("runs_scored") or [])
    result = summary.get("result")

    tags: List[str] = []
    if runs:
        tags.append("scoring")
    if result in ("home_run", "inside_the_park_hr"):
        tags.append("home_run")
    if result == "strikeout":
        tags.append("strikeout")
    if any(a.get("Is_DP") or a.get("Is_TP") for a in actions):
        tags.append("double_play")
    if any(e.get("kind") in ("steal", "pickoff") for e in events):
        tags.append("baserunning")
    if any((a.get("Error_Count") or 0) > 0 for a in actions):
        tags.append("error")

    first, last = actions[0], actions[-1]
    score_after = summary.get("score_after") or {}
    # The score when the matchup began: the first action's score less its own runs.
    first_runs = int(first.get("Runners_Scored") or 0) + sum(
        1 for d in (first.get("WP_Descriptions") or []) if "scores" in str(d))
    side = "away" if summary.get("half") == "top" else "home"
    score_before = {"home": first.get("Home Score") or 0, "away": first.get("Away Score") or 0}
    score_before[side] = max(score_before[side] - first_runs, 0)
    if any(k in first for k in ("Pre_R1", "Pre_R2", "Pre_R3")):
        bases_before = _bases(first, ("Pre_R1", "Pre_R2", "Pre_R3"))
    else:
        bases_before = {"1B": None, "2B": None, "3B": None}

    # For the highlight ranking only (removed again by replay_highlights.annotate).
    play_events = _clean_events(last.get("Play_Events")) or []
    caught = bool(play_events and play_events[0].get("type") == "catch"
                  and play_events[0].get("result") == "out")
    catch_probability = last.get("Catch Probability") if caught else None
    outfield_assist = any(
        e.get("type") == "throw" and e.get("result") == "out"
        and ((e.get("fielder") or {}).get("position") or "").endswith("field")
        for e in play_events)

    return {
        "_catch_probability": catch_probability if isinstance(catch_probability, (int, float)) else None,
        "_outfield_assist": outfield_assist,
        "bases_before": bases_before,
        "score_before": score_before,
        "n": matchup["n"],
        "first_action_id": actions[0].get("ID"),
        "last_action_id": actions[-1].get("ID"),
        "inning": summary.get("inning"),
        "half": summary.get("half"),
        "batter": summary.get("batter"),
        "pitcher": summary.get("pitcher"),
        "result": result,
        "play": matchup.get("play"),
        "description": matchup.get("description") or summary.get("description"),
        "outs_before": summary.get("outs_before"),
        "outs_after": summary.get("outs_after"),
        "score_after": summary.get("score_after"),
        "runs": runs,
        "pitches": sum(1 for e in events if e.get("kind") == "pitch" and e.get("pitch")),
        "in_play": bool(summary.get("result_detail")),
        "tags": tags,
    }


def manifest_entries(matchups: List[Dict[str, Any]], game: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every matchup's manifest entry, with win expectancy and highlight score."""
    entries = [_manifest_entry(m) for m in matchups]
    annotate_highlights(entries, game.get("home_score"), game.get("away_score"))
    return entries


def build_highlights(raw_actions: List[Dict[str, Any]], game: Dict[str, Any],
                     limit: Optional[int] = None) -> Dict[str, Any]:
    """The highlight reel for a game: its best matchups, in game order."""
    entries = manifest_entries(group_matchups(raw_actions), game)
    picked = pick_highlights(entries, limit or DEFAULT_REEL_LENGTH)
    return {
        "view_version": REPLAY_VIEW_VERSION,
        "game_id": game.get("game_id"),
        "teams": {"home": game.get("home"), "away": game.get("away")},
        "league": league_for_level(game.get("league_level")),
        "final": {"home": game.get("home_score"), "away": game.get("away_score")},
        "matchup_count": len(entries),
        "count": len(picked),
        "highlights": picked,
    }


def build_manifest(raw_actions: List[Dict[str, Any]], game: Dict[str, Any]) -> Dict[str, Any]:
    matchups = group_matchups(raw_actions)
    entries = manifest_entries(matchups, game)
    return {
        "view_version": REPLAY_VIEW_VERSION,
        "game_id": game.get("game_id"),
        "teams": {"home": game.get("home"), "away": game.get("away")},
        "league": league_for_level(game.get("league_level")),
        "final": {"home": game.get("home_score"), "away": game.get("away_score")},
        "matchup_count": len(matchups),
        "matchups": entries,
    }


# --------------------------------------------------------------------------- #
# Beats
# --------------------------------------------------------------------------- #

_clean_events = N.clean_play_events


def _clean_timing(timing: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(timing, dict):
        return None
    return {k: timing[k] for k in _TIMING_KEYS if k in timing}


def _beat_common(raw: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    """Fields every beat has, and the running state carried between beats."""
    outs_before = N.none_to_null(raw.get("Pre_Outs"))
    if outs_before is None:
        outs_before = raw.get("Out Count") or 0
    outs_after = min(int(outs_before) + int(raw.get("Outs this Action") or 0), 3)

    if any(k in raw for k in ("Pre_R1", "Pre_R2", "Pre_R3")):
        bases_before = _bases(raw, ("Pre_R1", "Pre_R2", "Pre_R3"))
    else:
        # Games stored before Pre_R* was kept: carry the previous beat's bases.
        bases_before = dict(state.get("bases") or {"1B": None, "2B": None, "3B": None})
    bases_after = _bases(raw, ("On First", "On Second", "On Third"))
    state["bases"] = bases_after

    score_after = {"home": raw.get("Home Score") or 0, "away": raw.get("Away Score") or 0}
    score_before = state.get("score")
    if score_before is None:
        # First beat of the matchup: take this action's runs back off the
        # batting side.
        runs = int(raw.get("Runners_Scored") or 0) + sum(
            1 for d in (raw.get("WP_Descriptions") or []) if "scores" in str(d))
        side = "away" if _half(raw) == "top" else "home"
        score_before = dict(score_after)
        score_before[side] = max(score_before[side] - runs, 0)
    state["score"] = score_after

    return {
        "action_id": raw.get("ID"),
        "score_before": score_before,
        "outs_before": int(outs_before),
        "outs_after": outs_after,
        "bases_before": bases_before,
        "bases_after": bases_after,
        "score_after": score_after,
        "runs_scored_ids": list(raw.get("Runners_Scored_IDs") or []),
        "runner_moves": raw.get("Runner_Moves") if isinstance(raw.get("Runner_Moves"), list) else None,
    }


def _attempt_beat(raw: Dict[str, Any], kind: str, state: Dict[str, Any]) -> Dict[str, Any]:
    beat = _beat_common(raw, state)
    events = _clean_events(raw.get("Play_Events")) or []
    attempt = next((e for e in events if e.get("type") == kind), events[0] if events else {})
    result = N._result_enum(raw, kind)
    count = dict(state["count"])
    beat.update({
        "kind": kind,
        "scene": "field",
        "count_before": count,
        "count_after": count,
        "attempt": {
            "type": kind,
            "runner_id": attempt.get("runner_id"),
            "from_base": attempt.get("from_base"),
            "thrower": attempt.get("thrower"),
            "receiver": attempt.get("receiver"),
            "result": result,
        },
        "events": events,
        "text": (result or kind).replace("_", " ").capitalize(),
    })
    beat["field_tracks"] = _tracks(
        build_attempt_tracks, raw,
        game_id=state.get("game_id"), action_id=raw.get("ID"), defense=_defense(raw),
        batter_id=_pid(raw.get("Batter")),
        batter_side=batter_side(_engine_value(raw, "batter_hand"),
                                _engine_value(raw, "pitcher_hand")),
        attempt=beat["attempt"], runner_moves=beat["runner_moves"])
    return beat


def _pitch_beat(raw: Dict[str, Any], outcomes: Dict[str, Any], state: Dict[str, Any],
                game_id: Any, share_state: bool = False) -> Dict[str, Any]:
    beat = _beat_common(raw, state) if not share_state else dict(state["last_common"])
    count_before = dict(state["count"])
    count_after = {"balls": raw.get("Ball Count") or 0, "strikes": raw.get("Strike Count") or 0}
    state["count"] = count_after

    pitch = build_pitch(
        game_id=game_id, action_id=raw.get("ID"),
        pitch_type=outcomes.get("pitch"),
        result=outcomes.get("result"), descriptor=outcomes.get("swing"),
        final_location=_engine_value(raw, "final_location"),
        is_hbp=bool(raw.get("Is_HBP")), is_wild_pitch=bool(raw.get("Is_WildPitch")),
        batter_hand=_engine_value(raw, "batter_hand"),
        pitcher_hand=_engine_value(raw, "pitcher_hand"),
        arm_angle=_engine_value(raw, "arm_angle"),
        throw_power=_engine_value(raw, "eff_pthrowpower"),
    )

    result = N._result_enum(raw, "pitch")
    text = _CALL_TEXT.get(pitch["call"], pitch["call"])
    if result and pitch["call"] != "in_play":
        text = {"strikeout": text + ", strikeout", "walk": "Ball four, walk",
                "hbp": "Hit by pitch"}.get(result, text)

    beat.update({
        "kind": "pitch",
        "scene": "plate",
        "count_before": count_before,
        "count_after": count_after,
        "pitch": pitch,
        "plate_result": result,
        "wild_pitch": list(raw.get("WP_Descriptions") or []) or None,
        "text": text,
    })

    if raw.get("Is_InPlay"):
        timing = raw.get("Play_Timing") if isinstance(raw.get("Play_Timing"), dict) else {}
        contact = N.none_to_null(raw.get("Batted Ball"))
        trajectory = N.none_to_null(raw.get("Air or Ground"))
        beat["in_play"] = {
            "result": result,
            "display": batted_ball_display(
                contact_type=contact,
                direction=N.none_to_null(raw.get("Hit Direction")),
                depth=N.none_to_null(raw.get("Hit Depth")),
                air_or_ground=trajectory,
                power=_engine_value(raw, "eff_power"),
                speed=_engine_value(raw, "batter_speed"),
                hang_time=timing.get("ball_travel"),
                game_id=game_id, action_id=raw.get("ID")),
            "direction": N.none_to_null(raw.get("Hit Direction")),
            "depth": N.none_to_null(raw.get("Hit Depth")),
            "situation": N.none_to_null(raw.get("Hit Situation")),
            "fielder_id": _pid(raw.get("Targeted Defender")),
            "errors": N._errors(raw),
            "events": _clean_events(raw.get("Play_Events")),
            "timing": _clean_timing(raw.get("Play_Timing")),
        }
        display = beat["in_play"]["display"]
        beat["field_tracks"] = _tracks(
            build_in_play_tracks, raw,
            game_id=game_id, action_id=raw.get("ID"), defense=_defense(raw),
            batter_id=_pid(raw.get("Batter")), batter_side=pitch["batter"]["side"],
            trajectory=trajectory, depth=beat["in_play"]["depth"],
            spray_angle_deg=display.get("spray_angle_deg"),
            distance_ft=display.get("distance_ft"),
            home_to_first_s=display.get("home_to_first_s"),
            fielder_id=beat["in_play"]["fielder_id"],
            events=beat["in_play"]["events"], timing=beat["in_play"]["timing"],
            runner_moves=beat["runner_moves"])
        named = play_text(result, beat["in_play"]["direction"], beat["in_play"]["depth"],
                          trajectory, beat["in_play"]["events"], beat["runner_moves"])
        beat["in_play"]["text"] = named
        beat["text"] = named or ("In play: " + (result or "out").replace("_", " "))
    return beat


def _beats_for_action(raw: Dict[str, Any], state: Dict[str, Any], game_id: Any) -> List[Dict[str, Any]]:
    kind = N.classify_action(raw)
    outcomes = N.parse_outcomes(raw.get("Outcomes"))
    beats: List[Dict[str, Any]] = []

    if kind in ("steal", "pickoff"):
        attempt = _attempt_beat(raw, kind, state)
        beats.append(attempt)
        if outcomes is not None:
            # Rare: the engine also threw a pitch in the same action. Show the
            # attempt, then the pitch, both ending in the action's state.
            state["last_common"] = {k: attempt[k] for k in (
                "action_id", "score_before", "outs_before", "outs_after", "bases_before", "bases_after",
                "score_after", "runs_scored_ids", "runner_moves")}
            beats.append(_pitch_beat(raw, outcomes, state, game_id, share_state=True))
        return beats

    if outcomes is None:
        beat = _beat_common(raw, state)
        count = dict(state["count"])
        if raw.get("Is_Walk"):
            beat.update({"kind": "intentional_walk", "scene": "plate",
                         "count_before": count, "count_after": count,
                         "plate_result": "walk", "text": "Intentional walk"})
        else:
            beat.update({"kind": "other", "scene": "plate",
                         "count_before": count, "count_after": count, "text": ""})
        return [beat]

    return [_pitch_beat(raw, outcomes, state, game_id)]


# --------------------------------------------------------------------------- #
# View
# --------------------------------------------------------------------------- #

def _collect_people(matchup: Dict[str, Any], batting_team_id: Any,
                    fielding_team_id: Any) -> Dict[int, Dict[str, Any]]:
    people: Dict[int, Dict[str, Any]] = {}

    def add(ref: Any, team_id: Any, role: Optional[str] = None) -> None:
        p = N._player(ref)
        if not p:
            return
        entry = people.setdefault(p["id"], {"id": p["id"], "name": p["name"],
                                            "team_id": team_id, "jersey_number": None})
        if role and "position" not in entry:
            entry["position"] = role

    for raw in matchup["actions"]:
        add(raw.get("Pitcher"), fielding_team_id, "pitcher")
        for key, position in _FIELD_POSITIONS:
            add(raw.get(key), fielding_team_id, position)
        add(raw.get("Batter"), batting_team_id, "batter")
        for key in ("Pre_R1", "Pre_R2", "Pre_R3", "On First", "On Second", "On Third"):
            add(raw.get(key), batting_team_id, "runner")
        for ref in raw.get("Home") or []:
            add(ref, batting_team_id, "runner")
    return people


def build_view(raw_actions: List[Dict[str, Any]], game: Dict[str, Any], n: int,
               jersey_numbers: Optional[Dict[int, str]] = None) -> Optional[Dict[str, Any]]:
    """
    The view payload for matchup ``n`` (1-based), or None when there is no
    such matchup.
    """
    matchups = group_matchups(raw_actions)
    if n < 1 or n > len(matchups):
        return None
    matchup = matchups[n - 1]
    summary = matchup["summary"]
    game_id = game.get("game_id")

    home, away = game.get("home") or {}, game.get("away") or {}
    top = summary.get("half") == "top"
    batting, fielding = (away, home) if top else (home, away)

    state: Dict[str, Any] = {"count": {"balls": 0, "strikes": 0}, "bases": None,
                             "game_id": game_id}
    beats: List[Dict[str, Any]] = []
    for raw in matchup["actions"]:
        beats.extend(_beats_for_action(raw, state, game_id))
    for i, beat in enumerate(beats):
        beat["seq"] = i

    people = _collect_people(matchup, batting.get("id"), fielding.get("id"))
    for pid, number in (jersey_numbers or {}).items():
        if pid in people:
            people[pid]["jersey_number"] = number

    defense = _defense(matchup["actions"][0])

    entry = manifest_entries(matchups, game)[n - 1]
    # Pitches this pitcher had thrown in the game before this matchup.
    pitcher_id = (summary.get("pitcher") or {}).get("id")
    pitches_before = 0
    for earlier in matchups[:n - 1]:
        for raw in earlier["actions"]:
            if _pid(raw.get("Pitcher")) == pitcher_id and N.parse_outcomes(raw.get("Outcomes")) is not None:
                pitches_before += 1
    entry["pitcher_pitches_before"] = pitches_before
    return {
        "view_version": REPLAY_VIEW_VERSION,
        "display_version": DISPLAY_VERSION,
        "game_id": game_id,
        "matchup": entry,
        "matchup_count": len(matchups),
        "prev": n - 1 if n > 1 else None,
        "next": n + 1 if n < len(matchups) else None,
        "teams": {"home": home, "away": away,
                  "batting": batting.get("id"), "fielding": fielding.get("id")},
        "league": league_for_level(game.get("league_level")),
        # The plate umpire: one per game, an icon only (he has no record).
        "umpire": {"id": UMPIRE_ID_BASE + int(game_id or 0) % 1000},
        "people": sorted(people.values(), key=lambda p: p["id"]),
        "defense": defense,
        "strike_zone": ZONE,
        "field": FIELD,
        "beats": beats,
        "playback": PLAYBACK,
    }


# --------------------------------------------------------------------------- #
# Database loading
# --------------------------------------------------------------------------- #

def _team(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    get = row.get if hasattr(row, "get") else (lambda k, d=None: row[k] if k in row else d)
    name = " ".join(str(x) for x in (get("team_city"), get("team_nickname")) if x) or get("team_name")
    return {
        "id": get("id"),
        "abbrev": get("team_abbrev"),
        "name": name,
        "colors": [get("color_one"), get("color_two"), get("color_three")],
        "logo_url": get("logo_url"),      # None until the phase 0 migration and seed
    }


def load_game(conn, game_id: int) -> Dict[str, Any]:
    """
    Game header, teams and the internal play-by-play for one game.
    Raises LookupError when the game has no result row, ReplayNotAvailable
    when it has no stored play-by-play.
    """
    row = conn.execute(sa_text("""
        SELECT gr.game_id, gr.home_team_id, gr.away_team_id, gr.home_score,
               gr.away_score, gr.league_level, gr.season_week, gr.season_subweek,
               gr.game_type, gr.play_by_play_json, gr.play_by_play_z
        FROM game_results gr
        WHERE gr.game_id = :gid
    """), {"gid": int(game_id)}).mappings().first()
    if not row:
        raise LookupError(f"No results for game {game_id}")

    actions = load_pbp(row, internal=True)
    if not actions:
        raise ReplayNotAvailable(f"No play-by-play stored for game {game_id}")

    teams = {int(t["id"]): t for t in conn.execute(sa_text(
        "SELECT * FROM teams WHERE id IN (:h, :a)"),
        {"h": row["home_team_id"], "a": row["away_team_id"]}).mappings().all()}

    return {
        "game_id": int(row["game_id"]),
        # The interface keys a team's jersey style on org * 100 + level.
        "jersey_keys": {tid: int(t["orgID"]) * 100 + int(t["team_level"]) for tid, t in teams.items()},
        "home": _team(teams.get(int(row["home_team_id"]))),
        "away": _team(teams.get(int(row["away_team_id"]))),
        "home_score": row["home_score"],
        "away_score": row["away_score"],
        "league_level": row["league_level"],
        "season_week": row["season_week"],
        "season_subweek": row["season_subweek"],
        "game_type": row["game_type"],
        "actions": actions,
    }


def attach_faces(view: Dict[str, Any], jersey_by_team: Optional[Dict[Any, str]] = None,
                 face_config: Optional[Dict[str, Any]] = None) -> None:
    """
    Put facesjs face data on every person and the umpire, generated the way
    the interface's faces are (services.face_generator), so a replay shows the
    face the site shows. Pure: no database.
    """
    from services.face_generator import JERSEY_IDS, generate_face

    jersey_by_team = jersey_by_team or {}
    default = "baseball" if "baseball" in JERSEY_IDS else JERSEY_IDS[0]
    for person in view.get("people") or []:
        jersey = jersey_by_team.get(person.get("team_id")) or default
        person["face"] = generate_face(int(person["id"]), face_config, jersey=jersey)
    umpire = view.get("umpire")
    if umpire:
        umpire["face"] = generate_face(int(umpire["id"]), face_config, jersey=default)


def manifest_for_game(conn, game_id: int) -> Dict[str, Any]:
    game = load_game(conn, game_id)
    game.pop("jersey_keys", None)
    return build_manifest(game.pop("actions"), game)


def highlights_for_game(conn, game_id: int, limit: Optional[int] = None) -> Dict[str, Any]:
    game = load_game(conn, game_id)
    game.pop("jersey_keys", None)
    return build_highlights(game.pop("actions"), game, limit)


def view_for_matchup(conn, game_id: int, n: int) -> Optional[Dict[str, Any]]:
    game = load_game(conn, game_id)
    actions = game.pop("actions")
    jersey_keys = game.pop("jersey_keys", {})
    view = build_view(actions, game, n)
    if view is None:
        return None
    try:
        from services.face_generator import get_team_jersey, load_face_config
        with conn.begin_nested():
            face_config = load_face_config(conn)
        attach_faces(view, {tid: get_team_jersey(key, face_config) for tid, key in jersey_keys.items()},
                     face_config)
    except Exception:
        logger.exception("replay: faces failed for game %s", game_id)
    try:
        from services.jersey_numbers import get_jersey_numbers
        with conn.begin_nested():
            numbers = get_jersey_numbers(conn, [p["id"] for p in view["people"]])
        for person in view["people"]:
            person["jersey_number"] = numbers.get(person["id"])
    except Exception:
        pass        # player_jersey not migrated yet: numbers stay None
    return view
