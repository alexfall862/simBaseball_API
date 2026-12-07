# services/replay_highlights.py
"""
Highlights for the game replay (docs/game_replay_plan.md section 8).

Ranks a game's matchups so a highlight reel can be cut from them. Everything
is derived from the recorded game: runs, the kind of play, how hard a catch
was, and how far the play moved the home team's chance of winning.

Win expectancy here is a small static model, not a table fitted to this
league: a run-expectancy value for the bases and outs, and a normal spread
for the runs still to come. It is good enough to tell a tie game in the
eighth from a blowout in the third, which is all the ranking needs. It is not
a stat to publish.

Pure functions: no database, no randomness.
"""

import math
from typing import Any, Dict, List, Optional, Tuple

# Runs expected in the rest of a half-inning, by (first, second, third) and outs.
_RUN_EXPECTANCY: Dict[Tuple[bool, bool, bool], Tuple[float, float, float]] = {
    (False, False, False): (0.48, 0.25, 0.10),
    (True, False, False): (0.85, 0.50, 0.22),
    (False, True, False): (1.10, 0.66, 0.32),
    (True, True, False): (1.44, 0.88, 0.43),
    (False, False, True): (1.35, 0.95, 0.35),
    (True, False, True): (1.78, 1.13, 0.48),
    (False, True, True): (1.96, 1.38, 0.58),
    (True, True, True): (2.29, 1.54, 0.75),
}
_RUNS_PER_HALF = 0.48
_VARIANCE_PER_HALF = 1.05
_INNINGS = 9

# A matchup makes the reel when it scores, or when its score reaches this.
HIGHLIGHT_THRESHOLD = 14.0
DEFAULT_REEL_LENGTH = 12


def run_expectancy(bases: Tuple[bool, bool, bool], outs: int) -> float:
    if outs >= 3:
        return 0.0
    return _RUN_EXPECTANCY[tuple(bool(b) for b in bases)][max(outs, 0)]


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def home_win_probability(inning: int, half: str, outs: int,
                         bases: Tuple[bool, bool, bool], home: int, away: int) -> float:
    """
    The home team's chance of winning from this state, 0 to 1.

    The final margin is taken as normal: the current lead, plus the runs the
    side at bat is still expected to score this half-inning, with a spread
    that shrinks as half-innings run out.
    """
    inning = max(int(inning or 1), 1)
    top = (half or "top") == "top"
    lead = int(home or 0) - int(away or 0)
    inning_eff = min(inning, _INNINGS)          # extra innings play like the ninth

    if outs >= 3:
        # The half is over: step to the start of the next one.
        if top:
            return home_win_probability(inning, "bottom", 0, (False, False, False), home, away)
        if inning >= _INNINGS and lead != 0:
            return 1.0 if lead > 0 else 0.0
        return home_win_probability(inning + 1, "top", 0, (False, False, False), home, away)

    if not top and inning >= _INNINGS and lead > 0:
        return 1.0                               # walk-off: the home side already leads

    halves_left_each = _INNINGS - inning_eff     # full innings still to come
    now = run_expectancy(bases, outs)
    share = (3 - outs) / 3.0
    if top:
        # Away finishes this half; home still has the bottom half and the rest.
        mean = lead - now + _RUNS_PER_HALF
        variance = _VARIANCE_PER_HALF * (share + 1 + 2 * halves_left_each)
    else:
        mean = lead + now
        variance = _VARIANCE_PER_HALF * (share + 2 * halves_left_each)
    # A sliver of home edge stands in for last at-bats in a tie.
    return min(max(_phi((mean + 0.05) / math.sqrt(max(variance, 0.05))), 0.0), 1.0)


def _bases(entry: Dict[str, Any]) -> Tuple[bool, bool, bool]:
    b = entry.get("bases_before") or {}
    return (b.get("1B") is not None, b.get("2B") is not None, b.get("3B") is not None)


def annotate(matchups: List[Dict[str, Any]], final_home: Optional[int], final_away: Optional[int]) -> None:
    """
    Add win expectancy and a highlight score to every manifest entry, in place.

    Each entry must carry: inning, half, outs_before, bases_before,
    score_before, score_after, runs, result, tags, and the private keys
    ``_catch_probability`` and ``_outfield_assist`` (removed here).
    """
    n = len(matchups)
    befores: List[float] = []
    for m in matchups:
        before = m.get("score_before") or {"home": 0, "away": 0}
        befores.append(home_win_probability(m.get("inning"), m.get("half"), m.get("outs_before") or 0,
                                            _bases(m), before.get("home") or 0, before.get("away") or 0))
    for i, m in enumerate(matchups):
        after = m.get("score_after") or {"home": 0, "away": 0}
        if i + 1 < n:
            wp_after = befores[i + 1]
        elif final_home is not None and final_away is not None and final_home != final_away:
            wp_after = 1.0 if final_home > final_away else 0.0
        else:
            wp_after = home_win_probability(m.get("inning"), m.get("half"), m.get("outs_after") or 0,
                                            (False, False, False), after.get("home") or 0, after.get("away") or 0)
        swing = wp_after - befores[i]
        top = m.get("half") == "top"
        before = m.get("score_before") or {"home": 0, "away": 0}
        bat, fld = ("away", "home") if top else ("home", "away")
        runs = int(m.get("runs") or 0)
        tags = list(m.get("tags") or [])
        catch_probability = m.pop("_catch_probability", None)
        outfield_assist = m.pop("_outfield_assist", False)

        score = 100.0 * abs(swing) + 6.0 * runs
        if runs and (before.get(bat) or 0) <= (before.get(fld) or 0) < (after.get(bat) or 0):
            tags.append("go_ahead")
            score += 10.0
        if i == n - 1 and not top and runs and (after.get("home") or 0) > (after.get("away") or 0):
            tags.append("walk_off")
            score += 30.0
        if "home_run" in tags:
            score += 12.0
        if "double_play" in tags:
            score += 10.0
        if catch_probability is not None and catch_probability <= 0.35:
            tags.append("great_catch")
            score += 6.0 + (0.35 - catch_probability) * 60.0
        if outfield_assist:
            tags.append("outfield_assist")
            score += 10.0
        if m.get("result") == "strikeout" and abs(swing) >= 0.04:
            tags.append("big_strikeout")
            score += 4.0
        if abs(swing) >= 0.12:
            tags.append("high_leverage")

        m["tags"] = tags
        m["win_probability_home"] = {"before": round(befores[i], 3), "after": round(wp_after, 3)}
        m["win_probability_swing"] = round(swing, 3)
        m["highlight_score"] = round(score, 1)


def pick_highlights(matchups: List[Dict[str, Any]], limit: int = DEFAULT_REEL_LENGTH) -> List[Dict[str, Any]]:
    """
    The reel: every matchup that scored or cleared the threshold, the best
    ``limit`` of them, back in game order. Each item is the manifest entry
    plus its ``rank`` (1 = best).
    """
    limit = max(1, min(int(limit or DEFAULT_REEL_LENGTH), 60))
    eligible = [m for m in matchups
                if (m.get("runs") or 0) > 0 or (m.get("highlight_score") or 0) >= HIGHLIGHT_THRESHOLD]
    ranked = sorted(eligible, key=lambda m: (-(m.get("highlight_score") or 0), m["n"]))[:limit]
    rank = {m["n"]: i + 1 for i, m in enumerate(ranked)}
    return [dict(m, rank=rank[m["n"]]) for m in sorted(ranked, key=lambda m: m["n"])]
