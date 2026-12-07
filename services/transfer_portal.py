# services/transfer_portal.py
"""
College transfer portal.

A short offseason recruiting window for players who are between programs:

  * players a program has **cut** (they keep the eligibility they had left), and
  * **unsigned** high school graduates: in this year's draft pool, with no
    college commitment and no pro contract once the draft is complete.

It runs like the season-long high school recruiting (``services/recruiting.py``)
squeezed into ``portal_weeks`` (default 5): programs spend weekly points on
players, a player commits once total interest crosses a star-based threshold
(a weighted lottery among the programs close to the leader), and in the final
week everyone with any interest goes to his point leader. The thresholds are
the recruiting ones, with the weeks scaled so week 5 of 5 is as open as week
20 of 20.

A commitment signs the player at once: a college contract for the eligibility
he has left. When the window closes, players nobody recruited are placed as
walk-ons where there is room (never back with the program that cut them) and
the rest retire; then programs under the roster floor are topped up, exactly
as the draft used to do on its own.

The window is driven by ``advance_portal_week`` (week 0 -> 1 opens it), which
the ``transfer_portal_advance_week`` job calls, so it can sit on the league
calendar. All functions take a SQLAlchemy Core connection.
"""

import logging
import random
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import bindparam, text

from services.org_constants import is_college_org

log = logging.getLogger(__name__)

COLLEGE_LEVEL = 3
COLLEGE_YEARS = 4

_INSTALLED = False


def is_installed(conn) -> bool:
    """True once migrations/season2_transfer_portal.sql has been applied."""
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        n = conn.execute(text("""
            SELECT COUNT(*) FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'transfer_portal_entries'
        """)).scalar()
        _INSTALLED = bool(n)
    except Exception:  # noqa: BLE001
        return False
    return _INSTALLED


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def portal_settings(config: Dict[str, str]) -> Dict[str, Any]:
    """The portal's rules from ``recruiting_config``. A portal key that is
    missing falls back to the recruiting value, so the two stay alike unless
    the league sets them apart."""
    def num(key: str, fallback: float) -> float:
        try:
            return float(config.get(key, fallback))
        except (TypeError, ValueError):
            return float(fallback)

    recruiting_weeks = int(num("recruiting_weeks", 20))
    stars = {
        s: {"base": num(f"star{s}_base", 20 * s), "decay": num(f"star{s}_decay", s)}
        for s in range(1, 6)
    }
    return {
        "enabled": int(num("portal_enabled", 1)) == 1,
        "weeks": max(1, int(num("portal_weeks", 5))),
        "recruiting_weeks": max(1, recruiting_weeks),
        "points_per_week": int(num("portal_points_per_week", num("points_per_week", 100))),
        "max_per_player": int(num("portal_max_points_per_player_per_week",
                                  num("max_points_per_player_per_week", 20))),
        "lottery_exponent": num("lottery_exponent", 1.3),
        "lottery_floor_pct": num("lottery_floor_pct", 0.50),
        "snipe_pct": num("snipe_threshold_pct", 0.80),
        "snipe_weeks": int(num("portal_snipe_cooldown_weeks", 1)),
        "snipe_mult": num("snipe_threshold_mult", 1.3),
        "stars": stars,
    }


def load_settings(conn) -> Dict[str, Any]:
    from services.recruiting import get_recruiting_config
    return portal_settings(get_recruiting_config(conn))


def is_enabled(conn) -> bool:
    """The portal takes over unsigned high school graduates only when its
    tables exist and the league has not switched it off."""
    return is_installed(conn) and load_settings(conn)["enabled"]


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

_TENDENCY_MULT = {
    "Signs Very Early": 0.70,
    "Signs Early": 0.85,
    "Signs Normal": 1.00,
    "Signs Late": 1.15,
    "Signs Very Late": 1.30,
}


def tendency_multiplier(tendency: Optional[str]) -> float:
    """How a player's signing tendency moves his threshold. The recruiting
    table is used when it can be imported, so the two never drift."""
    try:
        from services.recruiting import _TENDENCY_MULT as shared
        return float(shared.get(tendency or "Signs Normal", 1.0))
    except Exception:  # noqa: BLE001
        return _TENDENCY_MULT.get(tendency or "Signs Normal", 1.0)


def commit_threshold(star: int, week: int, settings: Dict[str, Any],
                     tendency: Optional[str] = None) -> float:
    """Total interest a player needs before he commits in ``week``.

    The recruiting rule is ``base - week * decay`` over ``recruiting_weeks``.
    The portal has fewer weeks, so each one counts for several: week 5 of 5
    lands where week 20 of 20 does.
    """
    star_rule = settings["stars"].get(int(star)) or settings["stars"][1]
    scaled_week = week * settings["recruiting_weeks"] / settings["weeks"]
    base = star_rule["base"] * tendency_multiplier(tendency)
    return max(base - scaled_week * star_rule["decay"], 0.0)


def decide_commitment(org_totals: Sequence[Tuple[int, float, int]], threshold: float,
                      week: int, settings: Dict[str, Any],
                      rng: Optional[random.Random] = None) -> Optional[int]:
    """Whether a player commits this week, and to whom.

    ``org_totals`` is ``(org_id, total_points, first_week)`` per program,
    highest total first. Returns the winning org id, or None when total
    interest is still under the threshold. As in recruiting: a program that
    reaches ``snipe_pct`` of the leader within the last ``snipe_weeks`` raises
    the threshold, and only programs holding ``lottery_floor_pct`` of the
    leader's points are in the lottery.
    """
    if not org_totals:
        return None
    leader_org, leader_pts = org_totals[0][0], float(org_totals[0][1])
    total_interest = float(sum(float(r[1]) for r in org_totals))

    for org_id, pts, first_week in org_totals[1:]:
        if float(pts) >= settings["snipe_pct"] * leader_pts and int(first_week) > week - settings["snipe_weeks"]:
            threshold *= settings["snipe_mult"]
            break

    if total_interest < threshold:
        return None

    floor_pts = settings["lottery_floor_pct"] * leader_pts
    weights = [(org_id, float(pts) ** settings["lottery_exponent"])
               for org_id, pts, _first in org_totals if float(pts) >= floor_pts]
    total_weight = sum(w for _, w in weights)
    if total_weight <= 0:
        return leader_org
    draw = (rng or random).random() * total_weight
    running = 0.0
    for org_id, weight in weights:
        running += weight
        if draw <= running:
            return org_id
    return weights[-1][0]


def interest_stage(total_interest: float, threshold: float) -> str:
    """How close a player is to committing, in the words recruiting uses."""
    if threshold <= 0:
        return "Ready to commit" if total_interest > 0 else "Open"
    ratio = total_interest / threshold
    if ratio >= 1.0:
        return "Ready to commit"
    if ratio >= 0.66:
        return "Narrowing"
    if ratio >= 0.33:
        return "Listening"
    return "Open"


def class_label(eligibility_years: int, redshirted: bool = False) -> str:
    """A player's class for the coming season from the seasons he has left."""
    name = {4: "Freshman", 3: "Sophomore", 2: "Junior", 1: "Senior"}.get(
        max(1, min(COLLEGE_YEARS, int(eligibility_years))), "Senior")
    return f"Redshirt {name.lower()}" if redshirted else name


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def get_state(conn, league_year_id: int) -> Dict[str, Any]:
    """Where the window stands. A year with no row yet is pending at week 0."""
    settings = load_settings(conn)
    base = {
        "league_year_id": int(league_year_id), "installed": is_installed(conn),
        "enabled": settings["enabled"], "current_week": 0,
        "total_weeks": settings["weeks"], "status": "pending",
        "points_per_week": settings["points_per_week"],
        "max_points_per_player": settings["max_per_player"],
    }
    if not base["installed"]:
        return base
    row = conn.execute(text("""
        SELECT current_week, total_weeks, status FROM transfer_portal_state
        WHERE league_year_id = :ly
    """), {"ly": int(league_year_id)}).first()
    if row:
        base.update(current_week=int(row[0]), total_weeks=int(row[1]), status=row[2])
    return base


def _require_installed(conn) -> None:
    if not is_installed(conn):
        raise ValueError("The transfer portal is not installed "
                         "(apply migrations/season2_transfer_portal.sql)")


# ---------------------------------------------------------------------------
# Entering the portal
# ---------------------------------------------------------------------------

def _holding_contract(conn, player_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(text("""
        SELECT c.id, c.years, c.current_year, c.current_level, c.isExtension,
               cts.orgID AS org_id
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.playerID = :pid AND c.isFinished = 0
        ORDER BY c.id DESC LIMIT 1
    """), {"pid": int(player_id)}).mappings().first()
    return dict(row) if row else None


def cut_player(conn, org_id: int, player_id: int, league_year_id: int,
               executed_by: Optional[str] = None) -> Dict[str, Any]:
    """A program cuts a player into the portal.

    His college contract ends and he enters the portal with the eligibility
    he had left. Allowed from the end of the season until the window closes;
    during the season a roster is set.
    """
    _require_installed(conn)
    if not is_college_org(int(org_id)):
        raise ValueError("Only college programs can cut players into the transfer portal")
    state = get_state(conn, league_year_id)
    if state["status"] == "complete":
        raise ValueError("The transfer portal has closed for this year")
    ts = conn.execute(text("SELECT is_offseason FROM timestamp_state LIMIT 1")).first()
    if ts is not None and not ts[0]:
        raise ValueError("Players can be cut into the portal only in the offseason")

    contract = _holding_contract(conn, player_id)
    if not contract or int(contract["org_id"]) != int(org_id):
        raise ValueError("That player is not on your roster")
    if int(contract["current_level"]) != COLLEGE_LEVEL:
        raise ValueError("Only college players can enter the transfer portal")
    remaining = int(contract["years"]) - int(contract["current_year"]) + 1
    if remaining <= 0:
        raise ValueError("That player has no eligibility left")
    already = conn.execute(text("""
        SELECT 1 FROM transfer_portal_entries
        WHERE league_year_id = :ly AND player_id = :pid
    """), {"ly": int(league_year_id), "pid": int(player_id)}).first()
    if already:
        raise ValueError("That player has already been in the portal this year")

    conn.execute(text(
        "UPDATE contracts SET isFinished = 1, isActive = 0 WHERE id = :cid"
    ), {"cid": int(contract["id"])})
    conn.execute(text("""
        INSERT INTO transfer_portal_entries
            (league_year_id, player_id, source, from_org_id, eligibility_years,
             redshirted, entered_week, status)
        VALUES (:ly, :pid, 'cut', :org, :years, :rs, :week, 'available')
    """), {"ly": int(league_year_id), "pid": int(player_id), "org": int(org_id),
           "years": min(remaining, COLLEGE_YEARS), "rs": 1 if contract["isExtension"] else 0,
           "week": int(state["current_week"])})
    # A player who enters once the window is open needs his stars now.
    if state["status"] == "active":
        rank_entries(conn, league_year_id)
    from services.graduation import _log_tx
    _log_tx(conn, "portal_cut", int(league_year_id), int(org_id), int(player_id),
            int(contract["id"]), {"eligibility_years": remaining, "by": executed_by},
            "Cut into the transfer portal")
    return {"player_id": int(player_id), "org_id": int(org_id),
            "eligibility_years": min(remaining, COLLEGE_YEARS), "status": "available"}


def seed_unsigned(conn, league_year_id: int) -> int:
    """Enter this year's unsigned high school graduates: in the draft pool,
    with no contract and not retired. The same players the draft would
    otherwise place as walk-ons."""
    result = conn.execute(text("""
        INSERT IGNORE INTO transfer_portal_entries
            (league_year_id, player_id, source, eligibility_years, entered_week, status)
        SELECT :ly, dep.player_id, 'unsigned', :years, 0, 'available'
        FROM draft_eligible_players dep
        WHERE dep.league_year_id = :ly AND dep.source = 'hs'
          AND NOT EXISTS (SELECT 1 FROM contracts c
                          WHERE c.playerID = dep.player_id AND c.isFinished = 0)
          AND NOT EXISTS (SELECT 1 FROM player_retirements r
                          WHERE r.player_id = dep.player_id)
    """), {"ly": int(league_year_id), "years": COLLEGE_YEARS})
    return int(result.rowcount or 0)


def rank_entries(conn, league_year_id: int) -> int:
    """Give every available player his star rating: the recruiting composite,
    ranked among the portal's own players, pitchers and position players
    apart, in the recruiting star shares."""
    from services.recruiting import (
        _PIT_GROUPS, _POS_GROUPS, _assign_stars, _compute_recruiting_composite,
    )
    rows = conn.execute(text("""
        SELECT p.* FROM simbbPlayers p
        JOIN transfer_portal_entries e ON e.player_id = p.id
        WHERE e.league_year_id = :ly AND e.status = 'available'
    """), {"ly": int(league_year_id)}).mappings().all()
    pitchers, hitters = [], []
    for row in rows:
        ptype = row["ptype"] or "Position"
        if ptype == "Pitcher":
            pitchers.append((int(row["id"]), ptype, _compute_recruiting_composite(row, _PIT_GROUPS)))
        else:
            hitters.append((int(row["id"]), ptype, _compute_recruiting_composite(row, _POS_GROUPS)))
    ranked = []
    for group in (pitchers, hitters):
        group.sort(key=lambda item: item[2], reverse=True)
        ranked.extend(_assign_stars(group))
    for item in ranked:
        conn.execute(text("""
            UPDATE transfer_portal_entries
            SET star_rating = :star, composite_score = :comp
            WHERE league_year_id = :ly AND player_id = :pid
        """), {"star": int(item["star"]), "comp": round(float(item["composite"]), 4),
               "ly": int(league_year_id), "pid": int(item["player_id"])})
    return len(ranked)


# ---------------------------------------------------------------------------
# Weekly points
# ---------------------------------------------------------------------------

def submit_investments(conn, org_id: int, league_year_id: int, week: int,
                       investments: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Record a program's points for the current week. As in recruiting, a
    second submission for the same player replaces the first, 0 removes it,
    and each item is accepted or rejected on its own."""
    _require_installed(conn)
    if not is_college_org(int(org_id)):
        raise ValueError("Only college programs can recruit from the transfer portal")
    settings = load_settings(conn)
    state = get_state(conn, league_year_id)
    if state["status"] != "active":
        raise ValueError(f"The transfer portal is not open (status: {state['status']})")
    if int(state["current_week"]) != int(week):
        raise ValueError(f"Current week is {state['current_week']}, not {week}")

    existing = {int(r[0]): int(r[1]) for r in conn.execute(text("""
        SELECT player_id, points FROM transfer_portal_investments
        WHERE org_id = :org AND league_year_id = :ly AND week = :week
    """), {"org": int(org_id), "ly": int(league_year_id), "week": int(week)}).all()}
    used = sum(existing.values())
    entries = {int(r[0]): (r[1], r[2]) for r in conn.execute(text("""
        SELECT player_id, status, from_org_id FROM transfer_portal_entries
        WHERE league_year_id = :ly
    """), {"ly": int(league_year_id)}).all()}

    accepted, errors = [], []
    # Reductions first, so points freed by one player can go to another.
    ordered = sorted(investments, key=lambda inv: int(inv.get("points") or 0)
                     - existing.get(int(inv.get("player_id") or 0), 0))
    for inv in ordered:
        pid, pts = int(inv.get("player_id") or 0), int(inv.get("points") or 0)
        before = existing.get(pid, 0)
        if pts < 0:
            errors.append({"player_id": pid, "error": "Points cannot be negative"})
            continue
        if pts > settings["max_per_player"]:
            errors.append({"player_id": pid,
                           "error": f"Max {settings['max_per_player']} per player per week"})
            continue
        if pts == 0:
            if before:
                conn.execute(text("""
                    DELETE FROM transfer_portal_investments
                    WHERE org_id = :org AND player_id = :pid AND league_year_id = :ly AND week = :week
                """), {"org": int(org_id), "pid": pid, "ly": int(league_year_id), "week": int(week)})
                used -= before
                existing.pop(pid, None)
            accepted.append({"player_id": pid, "points": 0})
            continue
        entry = entries.get(pid)
        if not entry:
            errors.append({"player_id": pid, "error": "Player is not in the transfer portal"})
            continue
        if entry[0] != "available":
            errors.append({"player_id": pid, "error": "Player already committed"})
            continue
        if entry[1] is not None and int(entry[1]) == int(org_id):
            errors.append({"player_id": pid, "error": "You cut this player; you cannot recruit him back this year"})
            continue
        if used - before + pts > settings["points_per_week"]:
            errors.append({"player_id": pid, "error": "Exceeds weekly budget"})
            continue
        conn.execute(text("""
            INSERT INTO transfer_portal_investments (org_id, player_id, league_year_id, week, points)
            VALUES (:org, :pid, :ly, :week, :pts)
            ON DUPLICATE KEY UPDATE points = VALUES(points)
        """), {"org": int(org_id), "pid": pid, "ly": int(league_year_id),
               "week": int(week), "pts": pts})
        used += pts - before
        existing[pid] = pts
        accepted.append({"player_id": pid, "points": pts})

    return {"accepted": accepted, "errors": errors,
            "budget_remaining": settings["points_per_week"] - used}


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def _sign(conn, league_year_id: int, league_year_val: int, entry: Dict[str, Any],
          org_id: int, week: int, points_total: int) -> int:
    """Commit a player to a program: his college contract, the commitment
    row, and the entry marked committed. Returns the contract id."""
    from services.graduation import create_amateur_contract, _log_tx
    pid = int(entry["player_id"])
    years = max(1, min(COLLEGE_YEARS, int(entry["eligibility_years"])))
    contract_id = create_amateur_contract(conn, pid, int(org_id), COLLEGE_LEVEL, years,
                                          int(league_year_val))
    if entry.get("redshirted"):
        # He has used his redshirt; the flag travels with him.
        conn.execute(text("UPDATE contracts SET isExtension = 1 WHERE id = :cid"),
                     {"cid": contract_id})
    conn.execute(text("""
        INSERT INTO transfer_portal_commitments
            (player_id, org_id, league_year_id, week_committed, points_total,
             star_rating, contract_id)
        VALUES (:pid, :org, :ly, :week, :pts, :star, :cid)
    """), {"pid": pid, "org": int(org_id), "ly": int(league_year_id), "week": int(week),
           "pts": int(points_total), "star": int(entry.get("star_rating") or 1),
           "cid": contract_id})
    conn.execute(text("""
        UPDATE transfer_portal_entries SET status = 'committed'
        WHERE league_year_id = :ly AND player_id = :pid
    """), {"ly": int(league_year_id), "pid": pid})
    _log_tx(conn, "portal_commit", int(league_year_id), int(org_id), pid, contract_id,
            {"source": entry.get("source"), "years": years, "week": int(week),
             "from_org_id": entry.get("from_org_id")},
            "Signed from the transfer portal")
    return contract_id


def _interest(conn, league_year_id: int) -> Dict[int, List[Tuple[int, float, int]]]:
    """Per available player: (org, total points, first week), highest first."""
    by_player: Dict[int, List[Tuple[int, float, int]]] = {}
    for pid, org, total, first in conn.execute(text("""
        SELECT i.player_id, i.org_id, SUM(i.points) AS total_pts, MIN(i.week) AS first_week
        FROM transfer_portal_investments i
        JOIN transfer_portal_entries e
          ON e.league_year_id = i.league_year_id AND e.player_id = i.player_id
        WHERE i.league_year_id = :ly AND e.status = 'available'
        GROUP BY i.player_id, i.org_id
        ORDER BY i.player_id, total_pts DESC, i.org_id
    """), {"ly": int(league_year_id)}).all():
        by_player.setdefault(int(pid), []).append((int(org), float(total), int(first)))
    return by_player


def _available_entries(conn, league_year_id: int) -> Dict[int, Dict[str, Any]]:
    return {int(r["player_id"]): dict(r) for r in conn.execute(text("""
        SELECT e.player_id, e.source, e.from_org_id, e.eligibility_years, e.redshirted,
               e.star_rating, p.signing_tendency, p.age
        FROM transfer_portal_entries e
        JOIN simbbPlayers p ON p.id = e.player_id
        WHERE e.league_year_id = :ly AND e.status = 'available'
    """), {"ly": int(league_year_id)}).mappings().all()}


def resolve_week(conn, league_year_id: int, week: int, final: bool,
                 settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Settle one week: every player whose interest has crossed his threshold
    commits by lottery. In the final week anyone with any interest goes to
    his point leader."""
    from services.league_calendar import resolve_league_year
    settings = settings or load_settings(conn)
    league_year_val = resolve_league_year(conn, league_year_id)
    entries = _available_entries(conn, league_year_id)
    interest = _interest(conn, league_year_id)
    rng = random.Random(f"portal:{league_year_id}:{week}")

    commitments = []
    waiting = 0
    for pid in sorted(interest):
        entry, org_totals = entries.get(pid), interest[pid]
        if not entry:
            continue
        threshold = commit_threshold(int(entry["star_rating"] or 1), week, settings,
                                     entry.get("signing_tendency"))
        winner = decide_commitment(org_totals, threshold, week, settings, rng)
        if winner is None and final:
            winner = org_totals[0][0]
        if winner is None:
            waiting += 1
            continue
        points = int(next(pts for org, pts, _first in org_totals if org == winner))
        _sign(conn, league_year_id, league_year_val, entry, winner, week, points)
        commitments.append({"player_id": pid, "org_id": int(winner), "week": int(week),
                            "points_total": points,
                            "star_rating": int(entry["star_rating"] or 1),
                            "source": entry["source"]})
    return {"commitments": commitments, "uncommitted_count": waiting}


def _place_leftover_cuts(conn, league_year_id: int, league_year_val: int) -> Dict[str, int]:
    """Cut players nobody recruited: a walk-on spot at a program with room
    (not the one that cut him), best first; the rest retire."""
    from services.graduation import (
        _college_roster_sizes, _log_tx, _retire_players, create_amateur_contract,
    )
    from services.league_config import cfg_int, get_league_config
    target = cfg_int(get_league_config(conn), "college_roster_target", 28)
    rows = conn.execute(text("""
        SELECT e.player_id, e.from_org_id, e.eligibility_years, e.redshirted, p.age
        FROM transfer_portal_entries e
        JOIN simbbPlayers p ON p.id = e.player_id
        WHERE e.league_year_id = :ly AND e.status = 'available' AND e.source = 'cut'
        ORDER BY e.composite_score DESC, e.player_id
    """), {"ly": int(league_year_id)}).mappings().all()
    if not rows:
        return {"cut_walkons": 0, "cut_retired": 0}
    room = {org: target - n for org, n in _college_roster_sizes(conn).items() if n < target}
    rng = random.Random(f"portal-walkons:{league_year_id}")
    placed, retiring = 0, []
    for row in rows:
        pid = int(row["player_id"])
        open_orgs = sorted(org for org, left in room.items()
                           if left > 0 and org != row["from_org_id"])
        if not open_orgs:
            retiring.append({"player_id": pid, "age": int(row["age"] or 0),
                             "reason": "portal_unsigned"})
            conn.execute(text("""
                UPDATE transfer_portal_entries SET status = 'retired'
                WHERE league_year_id = :ly AND player_id = :pid
            """), {"ly": int(league_year_id), "pid": pid})
            continue
        org = open_orgs[rng.randrange(len(open_orgs))]
        years = max(1, min(COLLEGE_YEARS, int(row["eligibility_years"])))
        contract_id = create_amateur_contract(conn, pid, org, COLLEGE_LEVEL, years,
                                              int(league_year_val))
        if row["redshirted"]:
            conn.execute(text("UPDATE contracts SET isExtension = 1 WHERE id = :cid"),
                         {"cid": contract_id})
        conn.execute(text("""
            UPDATE transfer_portal_entries SET status = 'walkon'
            WHERE league_year_id = :ly AND player_id = :pid
        """), {"ly": int(league_year_id), "pid": pid})
        _log_tx(conn, "walkon_enroll", int(league_year_id), org, pid, contract_id,
                {"from": "portal_cut"}, "Unrecruited transfer enrolled as a walk-on")
        room[org] -= 1
        placed += 1
    if retiring:
        _retire_players(conn, int(league_year_id), retiring,
                        "Left the transfer portal without a program")
    return {"cut_walkons": placed, "cut_retired": len(retiring)}


def close_window(conn, league_year_id: int) -> Dict[str, Any]:
    """After the final week: place or retire everyone still in the portal,
    then top programs up to the roster floor. This is the walk-on step the
    draft runs itself when the portal is off."""
    from services.graduation import enroll_hs_walkons, topup_college_rosters
    from services.league_calendar import resolve_league_year
    league_year_val = resolve_league_year(conn, league_year_id)
    summary: Dict[str, Any] = {}
    summary.update(_place_leftover_cuts(conn, league_year_id, league_year_val))
    # Unsigned graduates still have no contract, so the draft's own walk-on
    # placement picks them up unchanged.
    summary.update(enroll_hs_walkons(conn, league_year_id, league_year_val))
    conn.execute(text("""
        UPDATE transfer_portal_entries e
        SET e.status = IF(EXISTS (SELECT 1 FROM contracts c
                                  WHERE c.playerID = e.player_id AND c.isFinished = 0),
                          'walkon', 'retired')
        WHERE e.league_year_id = :ly AND e.status = 'available'
    """), {"ly": int(league_year_id)})
    summary.update(topup_college_rosters(conn, league_year_id, league_year_val))
    return summary


def _cpu_orgs(conn) -> List[int]:
    return [int(r[0]) for r in conn.execute(text(
        "SELECT id FROM organizations WHERE league = 'college' AND coach = 'AI' ORDER BY id"
    )).all()]


def run_cpu_week(conn, league_year_id: int, week: int,
                 settings: Dict[str, Any]) -> Dict[str, int]:
    """Programs without a coach spend their week: each one that is short of
    the roster target puts the most it may on the best players it has not
    cut, starting from a different place in its star tier so they do not all
    chase the same few."""
    from services.graduation import _college_roster_sizes
    from services.league_config import cfg_int, get_league_config
    target = cfg_int(get_league_config(conn), "college_roster_target", 28)
    sizes = _college_roster_sizes(conn)
    pool = conn.execute(text("""
        SELECT player_id, from_org_id, star_rating, composite_score
        FROM transfer_portal_entries
        WHERE league_year_id = :ly AND status = 'available'
        ORDER BY star_rating DESC, composite_score DESC, player_id
    """), {"ly": int(league_year_id)}).all()
    if not pool:
        return {"orgs_acted": 0, "points_spent": 0}
    acted = spent = 0
    per_player = max(1, settings["max_per_player"])
    slots = max(1, settings["points_per_week"] // per_player)
    for org in _cpu_orgs(conn):
        need = target - sizes.get(org, 0)
        if need <= 0:
            continue
        mine = {int(r[0]) for r in conn.execute(text("""
            SELECT DISTINCT player_id FROM transfer_portal_investments
            WHERE org_id = :org AND league_year_id = :ly
        """), {"org": org, "ly": int(league_year_id)}).all()}
        rng = random.Random(f"portal-cpu:{league_year_id}:{org}")
        candidates = [r for r in pool if r[1] is None or int(r[1]) != org]
        # Keep chasing the players already invested in, then add new ones.
        kept = [r for r in candidates if int(r[0]) in mine]
        fresh = [r for r in candidates if int(r[0]) not in mine]
        start = rng.randrange(max(1, min(len(fresh), 4 * slots))) if fresh else 0
        targets = (kept + fresh[start:] + fresh[:start])[:min(slots, max(need, 1))]
        for row in targets:
            conn.execute(text("""
                INSERT INTO transfer_portal_investments (org_id, player_id, league_year_id, week, points)
                VALUES (:org, :pid, :ly, :week, :pts)
                ON DUPLICATE KEY UPDATE points = VALUES(points)
            """), {"org": org, "pid": int(row[0]), "ly": int(league_year_id),
                   "week": int(week), "pts": per_player})
            spent += per_player
        if targets:
            acted += 1
    return {"orgs_acted": acted, "points_spent": spent}


def advance_portal_week(conn, league_year_id: int) -> Dict[str, Any]:
    """Advance the window one week.

    - Week 0 -> 1: unsigned graduates enter, everyone is ranked, the window opens.
    - Weeks 1 to N-1: programs without a coach spend, then the week settles.
    - Week N: the same, everyone with interest goes to his leader, and the
      window closes (walk-ons, retirements, roster top-up).
    """
    _require_installed(conn)
    settings = load_settings(conn)
    if not settings["enabled"]:
        raise ValueError("The transfer portal is switched off (recruiting_config portal_enabled)")
    state = get_state(conn, league_year_id)
    if state["status"] == "complete":
        return {"status": "complete", "message": "The transfer portal has already closed"}

    current = int(state["current_week"])
    result: Dict[str, Any] = {"previous_week": current, "new_week": current + 1}
    if state["status"] == "pending":
        draft = conn.execute(text(
            "SELECT phase FROM draft_state WHERE league_year_id = :ly"
        ), {"ly": int(league_year_id)}).first()
        if draft is not None and draft[0] != "COMPLETE":
            raise ValueError("The transfer portal opens after the draft is complete")
        result["unsigned_entered"] = seed_unsigned(conn, league_year_id)
        result["ranked_players"] = rank_entries(conn, league_year_id)
        conn.execute(text("""
            INSERT INTO transfer_portal_state
                (league_year_id, current_week, total_weeks, status, opened_at)
            VALUES (:ly, 1, :weeks, 'active', NOW())
            ON DUPLICATE KEY UPDATE current_week = 1, total_weeks = VALUES(total_weeks),
                                    status = 'active', opened_at = NOW()
        """), {"ly": int(league_year_id), "weeks": settings["weeks"]})
        result.update(new_week=1, status="active")
        return result

    total = int(state["total_weeks"])
    settings = {**settings, "weeks": total}
    final = current >= total
    result["cpu"] = run_cpu_week(conn, league_year_id, current, settings)
    week_result = resolve_week(conn, league_year_id, current, final, settings)
    result.update(week_result)
    if final:
        result["close"] = close_window(conn, league_year_id)
        conn.execute(text("""
            UPDATE transfer_portal_state
            SET current_week = :week, status = 'complete', closed_at = NOW()
            WHERE league_year_id = :ly
        """), {"week": current + 1, "ly": int(league_year_id)})
        result["status"] = "complete"
    else:
        conn.execute(text("""
            UPDATE transfer_portal_state SET current_week = :week WHERE league_year_id = :ly
        """), {"week": current + 1, "ly": int(league_year_id)})
        result["status"] = "active"
    return result


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def _display_players(conn, player_ids: List[int], viewing_org_id: Optional[int]) -> Dict[int, Dict[str, Any]]:
    """Bio, ratings and potentials as the viewing program may see them. If
    the visibility pass fails, ratings and potentials are withheld: a portal
    list must not leak exact attributes."""
    if not player_ids:
        return {}
    from services.player_display import build_player_display, load_display_context
    rows = conn.execute(text(
        "SELECT * FROM simbbPlayers WHERE id IN :ids"
    ).bindparams(bindparam("ids", expanding=True)), {"ids": player_ids}).mappings().all()
    ctx = load_display_context(conn)
    built = []
    for row in rows:
        m = dict(row)
        m["current_level"] = COLLEGE_LEVEL
        built.append(build_player_display(m, ctx))
    try:
        if not viewing_org_id:
            raise ValueError("no viewing org")
        from services.attribute_visibility import get_visible_players_batch
        built = get_visible_players_batch(
            conn, built, int(viewing_org_id),
            {p["id"]: 0 for p in built}, {p["id"]: COLLEGE_LEVEL for p in built},
            ctx["dist_by_level"], ctx["col_cats"], ctx["position_weights"],
            force_free_agent=True,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("transfer portal: visibility pass failed, withholding ratings: %s", e)
        for p in built:
            p["ratings"], p["potentials"] = {}, {}
    return {int(p["id"]): p for p in built}


def get_pool(conn, league_year_id: int, viewing_org_id: Optional[int] = None,
             include_closed: bool = False) -> Dict[str, Any]:
    """Everyone in the portal, as a program sees them: its own points exactly,
    other programs only as a count and an interest stage."""
    state = get_state(conn, league_year_id)
    if not state["installed"]:
        return {"state": state, "budget": None, "players": []}
    settings = load_settings(conn)
    where = "" if include_closed else "AND e.status = 'available'"
    entries = conn.execute(text(f"""
        SELECT e.player_id, e.source, e.from_org_id, e.eligibility_years, e.redshirted,
               e.star_rating, e.entered_week, e.status,
               p.signing_tendency, forg.org_abbrev AS from_org_abbrev,
               c.org_id AS committed_org_id, corg.org_abbrev AS committed_org_abbrev,
               c.week_committed
        FROM transfer_portal_entries e
        JOIN simbbPlayers p ON p.id = e.player_id
        LEFT JOIN organizations forg ON forg.id = e.from_org_id
        LEFT JOIN transfer_portal_commitments c
          ON c.league_year_id = e.league_year_id AND c.player_id = e.player_id
        LEFT JOIN organizations corg ON corg.id = c.org_id
        WHERE e.league_year_id = :ly {where}
        ORDER BY e.star_rating DESC, e.composite_score DESC, e.player_id
    """), {"ly": int(league_year_id)}).mappings().all()

    totals: Dict[int, Dict[int, int]] = {}
    for pid, org, pts in conn.execute(text("""
        SELECT player_id, org_id, SUM(points) FROM transfer_portal_investments
        WHERE league_year_id = :ly GROUP BY player_id, org_id
    """), {"ly": int(league_year_id)}).all():
        totals.setdefault(int(pid), {})[int(org)] = int(pts)
    week = int(state["current_week"])
    this_week = {}
    spent = 0
    if viewing_org_id:
        this_week = {int(r[0]): int(r[1]) for r in conn.execute(text("""
            SELECT player_id, points FROM transfer_portal_investments
            WHERE league_year_id = :ly AND org_id = :org AND week = :week
        """), {"ly": int(league_year_id), "org": int(viewing_org_id), "week": week}).all()}
        spent = sum(this_week.values())

    display = _display_players(conn, [int(e["player_id"]) for e in entries], viewing_org_id)
    scaled = {**settings, "weeks": int(state["total_weeks"])}
    players = []
    for e in entries:
        pid = int(e["player_id"])
        by_org = totals.get(pid, {})
        total_interest = sum(by_org.values())
        leader = max(by_org.values()) if by_org else 0
        threshold = commit_threshold(int(e["star_rating"] or 1), max(week, 1), scaled,
                                     e["signing_tendency"])
        row = dict(display.get(pid, {"id": pid}))
        row.update({
            "player_id": pid,
            "source": e["source"],
            "from_org_abbrev": e["from_org_abbrev"],
            "eligibility_years": int(e["eligibility_years"]),
            "class_year": class_label(int(e["eligibility_years"]), bool(e["redshirted"])),
            "redshirted": bool(e["redshirted"]),
            "star_rating": int(e["star_rating"] or 1),
            "entered_week": int(e["entered_week"]),
            "status": e["status"],
            "committed_to": e["committed_org_abbrev"],
            "week_committed": e["week_committed"],
            # Other programs: how many, and how close he is. Never their points.
            "programs_interested": len(by_org),
            "interest_stage": (interest_stage(total_interest, threshold)
                               if e["status"] == "available" else None),
            "my_points_total": by_org.get(int(viewing_org_id), 0) if viewing_org_id else 0,
            "my_points_this_week": this_week.get(pid, 0),
            "i_lead": bool(viewing_org_id and by_org
                           and by_org.get(int(viewing_org_id), 0) == leader and leader > 0),
            "cut_by_me": bool(viewing_org_id and e["from_org_id"] is not None
                              and int(e["from_org_id"]) == int(viewing_org_id)),
        })
        players.append(row)

    budget = None
    if viewing_org_id:
        budget = {"points_per_week": settings["points_per_week"],
                  "max_per_player": settings["max_per_player"],
                  "spent_this_week": spent,
                  "remaining": settings["points_per_week"] - spent}
    return {"state": state, "budget": budget, "players": players}


def get_commitments(conn, league_year_id: int, org_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Who has signed from the portal, newest first; one program's if asked."""
    if not is_installed(conn):
        return []
    clause = "AND c.org_id = :org" if org_id else ""
    params: Dict[str, Any] = {"ly": int(league_year_id)}
    if org_id:
        params["org"] = int(org_id)
    return [{
        "player_id": int(r["player_id"]),
        "player_name": f"{r['firstName']} {r['lastName']}".strip(),
        "ptype": r["ptype"], "age": int(r["age"] or 0),
        "org_id": int(r["org_id"]), "org_abbrev": r["org_abbrev"],
        "from_org_abbrev": r["from_org_abbrev"], "source": r["source"],
        "week_committed": int(r["week_committed"]),
        "star_rating": int(r["star_rating"] or 1),
        "class_year": class_label(int(r["eligibility_years"]), bool(r["redshirted"])),
    } for r in conn.execute(text(f"""
        SELECT c.player_id, c.org_id, c.week_committed, c.star_rating,
               p.firstName, p.lastName, p.ptype, p.age,
               org.org_abbrev, forg.org_abbrev AS from_org_abbrev,
               e.source, e.eligibility_years, e.redshirted
        FROM transfer_portal_commitments c
        JOIN simbbPlayers p ON p.id = c.player_id
        JOIN organizations org ON org.id = c.org_id
        JOIN transfer_portal_entries e
          ON e.league_year_id = c.league_year_id AND e.player_id = c.player_id
        LEFT JOIN organizations forg ON forg.id = e.from_org_id
        WHERE c.league_year_id = :ly {clause}
        ORDER BY c.week_committed DESC, c.star_rating DESC, c.id DESC
    """), params).mappings().all()]


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

def admin_add_player(conn, league_year_id: int, player_id: int,
                     eligibility_years: int = COLLEGE_YEARS) -> Dict[str, Any]:
    """Put a player with no contract into the portal by hand."""
    _require_installed(conn)
    if get_state(conn, league_year_id)["status"] == "complete":
        raise ValueError("The transfer portal has closed for this year")
    if _holding_contract(conn, player_id):
        raise ValueError("That player is under contract; cut him from his program instead")
    if conn.execute(text("SELECT 1 FROM player_retirements WHERE player_id = :pid"),
                    {"pid": int(player_id)}).first():
        raise ValueError("That player has retired")
    years = max(1, min(COLLEGE_YEARS, int(eligibility_years)))
    conn.execute(text("""
        INSERT INTO transfer_portal_entries
            (league_year_id, player_id, source, eligibility_years, entered_week, status)
        VALUES (:ly, :pid, 'unsigned', :years, :week, 'available')
        ON DUPLICATE KEY UPDATE eligibility_years = VALUES(eligibility_years)
    """), {"ly": int(league_year_id), "pid": int(player_id), "years": years,
           "week": int(get_state(conn, league_year_id)["current_week"])})
    rank_entries(conn, league_year_id)
    return {"player_id": int(player_id), "eligibility_years": years, "status": "available"}


def admin_remove_player(conn, league_year_id: int, player_id: int) -> Dict[str, Any]:
    """Take an uncommitted player out of the portal, with his points."""
    _require_installed(conn)
    row = conn.execute(text("""
        SELECT status FROM transfer_portal_entries
        WHERE league_year_id = :ly AND player_id = :pid
    """), {"ly": int(league_year_id), "pid": int(player_id)}).first()
    if not row:
        raise ValueError("That player is not in the transfer portal")
    if row[0] != "available":
        raise ValueError(f"That player has already left the portal ({row[0]})")
    for table in ("transfer_portal_investments", "transfer_portal_entries"):
        conn.execute(text(
            f"DELETE FROM {table} WHERE league_year_id = :ly AND player_id = :pid"
        ), {"ly": int(league_year_id), "pid": int(player_id)})
    return {"player_id": int(player_id), "removed": True}


def admin_reset(conn, league_year_id: int) -> Dict[str, Any]:
    """Put the window back to pending. Only before anyone has committed:
    undoing signings is not supported. Cut players stay in the portal."""
    _require_installed(conn)
    committed = conn.execute(text(
        "SELECT COUNT(*) FROM transfer_portal_commitments WHERE league_year_id = :ly"
    ), {"ly": int(league_year_id)}).scalar()
    if committed:
        raise ValueError(f"{committed} players have already signed from the portal; it cannot be reset")
    if get_state(conn, league_year_id)["status"] == "complete":
        raise ValueError("The transfer portal has closed for this year; it cannot be reset")
    points = conn.execute(text(
        "DELETE FROM transfer_portal_investments WHERE league_year_id = :ly"
    ), {"ly": int(league_year_id)}).rowcount
    unsigned = conn.execute(text(
        "DELETE FROM transfer_portal_entries WHERE league_year_id = :ly AND source = 'unsigned'"
    ), {"ly": int(league_year_id)}).rowcount
    conn.execute(text(
        "DELETE FROM transfer_portal_state WHERE league_year_id = :ly"
    ), {"ly": int(league_year_id)})
    return {"investments_deleted": int(points or 0), "unsigned_removed": int(unsigned or 0),
            "status": "pending"}
