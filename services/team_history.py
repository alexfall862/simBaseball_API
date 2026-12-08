# services/team_history.py
"""
An organization's page: who it is, how it has done, and what it has done.

One page per organization. For MLB the MLB club stands for the organization,
with a short line for each affiliate; for college it is the program.

  - ``org_page``: the organization, its clubs at every level, this season's
    payroll, who has run it, and its history: each season's record, division
    finish, run difference and postseason run; titles; its players' awards;
    franchise leaders; draft classes.
  - ``org_activity``: what has happened lately. Internal moves (promotions,
    demotions, the injured list) from the last week, and this season's
    trades that moved a player on or off the MLB roster.
  - ``projected_lineup``: the lineup the game engine would field today from
    the club's gameplan, built by the engine's own lineup builder. Only names,
    positions and order go out: never the ratings it uses.

Read-only. SQL is kept plain so the tests can run it against SQLite.
Docs: docs/team_pages.md.  Tests: tests/test_team_history.py.
"""

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

log = logging.getLogger("app")

MLB_LEVEL = 9
COLLEGE_LEVEL = 3
INTERNAL_MOVES = ("promote", "demote", "ir_place", "ir_activate")
RECENT_DAYS = 7
LEADERS = 5

# Postseason rounds, in the order a club goes through them, with their names.
ROUND_ORDER: List[Tuple[str, str]] = [
    ("WC", "Wild Card"), ("DS", "Division Series"), ("CS", "Championship Series"),
    ("WS", "World Series"),
    ("QF", "Quarterfinals"), ("SF", "Semifinals"), ("F", "Finals"),
    ("CT_R1", "Conference tournament"), ("CT_R2", "Conference tournament"),
    ("CT_R3", "Conference tournament"), ("CT_R4", "Conference tournament"),
    ("CT_R5", "Conference tournament"),
    ("REG_G1", "Regional"), ("REG_WF", "Regional"), ("REG_LB", "Regional"),
    ("REG_L2", "Regional"), ("REG_RF", "Regional final"), ("REG_RF2", "Regional final"),
    ("SUP", "Super Regional"),
    ("MCWS_G1", "College World Series"), ("MCWS_WF", "College World Series"),
    ("MCWS_LB", "College World Series"), ("MCWS_L2", "College World Series"),
    ("MCWS_RF", "College World Series"), ("MCWS_RF2", "College World Series"),
    ("FINAL", "College World Series finals"),
]
_ROUND_INDEX = {code: index for index, (code, _) in enumerate(ROUND_ORDER)}
_ROUND_LABEL = dict(ROUND_ORDER)
# The rounds that decide a champion.
TITLE_ROUNDS = {"WS": "World Series champions", "F": "League champions",
                "FINAL": "National champions"}


def _int(value: Any) -> int:
    return int(value or 0)


def _details(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def division_finish(team_id: int, records: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Where a team finished among ``records`` (its division, its conference or
    its level): place by winning percentage, then wins, then fewest losses,
    and games behind the leader. None when it has no record there.
    """
    played = [r for r in records if _int(r["wins"]) + _int(r["losses"]) > 0]
    if not any(int(r["team_id"]) == int(team_id) for r in played):
        return None

    def pct(r):
        return _int(r["wins"]) / (_int(r["wins"]) + _int(r["losses"]))

    ordered = sorted(played, key=lambda r: (-pct(r), -_int(r["wins"]), _int(r["losses"])))
    leader = ordered[0]
    for place, r in enumerate(ordered, start=1):
        if int(r["team_id"]) == int(team_id):
            back = ((_int(leader["wins"]) - _int(r["wins"]))
                    + (_int(r["losses"]) - _int(leader["losses"]))) / 2.0
            return {"place": place, "of": len(ordered), "games_back": back}
    return None


def postseason_run(team_id: int, series: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    A club's postseason from its series: the rounds it played and how it
    ended. ``series`` are one season's series at its level.
    """
    mine = [s for s in series if int(team_id) in (int(s["team_a_id"]), int(s["team_b_id"]))]
    if not mine:
        return None
    mine.sort(key=lambda s: (_ROUND_INDEX.get(s["round"], 999), int(s.get("id") or 0)))
    rounds = []
    for s in mine:
        a = int(s["team_a_id"]) == int(team_id)
        winner = s.get("winner_team_id")
        rounds.append({
            "round": s["round"], "label": _ROUND_LABEL.get(s["round"], s["round"]),
            "opponent_id": int(s["team_b_id"] if a else s["team_a_id"]),
            "wins": _int(s["wins_a"] if a else s["wins_b"]),
            "losses": _int(s["wins_b"] if a else s["wins_a"]),
            "won": None if winner is None else int(winner) == int(team_id),
        })
    last = rounds[-1]
    if last["won"] is None:
        result = "In %s" % last["label"]
    elif last["won"] and last["round"] in TITLE_ROUNDS:
        result = TITLE_ROUNDS[last["round"]]
    elif last["won"]:
        result = "Won %s" % last["label"]
    else:
        result = "Lost in %s" % last["label"]
    return {"rounds": rounds, "result": result,
            "champion": bool(last["won"] and last["round"] in TITLE_ROUNDS)}


def trade_moves_mlb(details: Dict[str, Any], org_id: int,
                    levels_now: Dict[int, int]) -> Dict[str, Any]:
    """
    Who a trade sent to and from ``org_id``, and whether any of them was on
    an MLB roster. The trade records each player's level when it was made;
    an older trade without that falls back to his level now.
    """
    org_a = int(details.get("org_a_id") or 0)
    to_b = [int(p) for p in details.get("players_to_b") or []]
    to_a = [int(p) for p in details.get("players_to_a") or []]
    received, sent = (to_a, to_b) if org_a == int(org_id) else (to_b, to_a)
    recorded = {int(k): int(v) for k, v in (details.get("player_levels") or {}).items()}

    def level(pid):
        return recorded.get(pid, levels_now.get(pid))

    return {"received": received, "sent": sent,
            "touches_mlb": any(level(pid) == MLB_LEVEL for pid in received + sent)}


# ---------------------------------------------------------------------------
# The organization
# ---------------------------------------------------------------------------

def _org(conn, org_id: int) -> Dict[str, Any]:
    row = conn.execute(text(
        "SELECT id, org_abbrev, league, owner_name, gm_name, manager_name, scout_name, coach "
        "FROM organizations WHERE id = :o"), {"o": int(org_id)}).mappings().first()
    if not row:
        raise ValueError("No organization %s" % org_id)
    return dict(row)


# The levels an organization's own clubs play at: college, unassigned, the
# minors and MLB. National and All-Star teams are filed under an organization
# but are not its clubs.
CLUB_LEVELS = (3, 4, 5, 6, 7, 8, 9)
UNASSIGNED_LEVEL = 4


def _teams(conn, org_id: int) -> List[Dict[str, Any]]:
    rows = conn.execute(text("""
        SELECT id, team_abbrev, team_city, team_name, team_nickname, team_level,
               conference, division, color_one, color_two, color_three,
               ballpark_name, ballpark_attendance
        FROM teams WHERE orgID = :o AND team_level IN (%s) ORDER BY team_level DESC
    """ % ", ".join(str(level) for level in CLUB_LEVELS)), {"o": int(org_id)}).mappings().all()
    return [dict(r) for r in rows]


def _seasons(conn) -> Dict[int, Dict[str, Any]]:
    """season id -> {league_year_id, year}, for seasons with a league year."""
    rows = conn.execute(text("""
        SELECT s.id AS season_id, s.year, ly.id AS league_year_id
        FROM seasons s JOIN league_years ly ON ly.league_year = s.year
    """)).mappings().all()
    return {int(r["season_id"]): {"league_year_id": int(r["league_year_id"]), "year": int(r["year"])}
            for r in rows}


def _records(conn, level: int, season_id: Optional[int] = None) -> Dict[int, List[Dict[str, Any]]]:
    """Every team's regular-season record at a level, by season id: every
    season, or the one given."""
    only = "" if season_id is None else " AND season = :season"
    rows = conn.execute(text("""
        SELECT x.season, x.team_id,
               SUM(CASE WHEN x.mine > x.theirs THEN 1 ELSE 0 END) AS wins,
               SUM(CASE WHEN x.mine < x.theirs THEN 1 ELSE 0 END) AS losses,
               SUM(x.mine) AS runs_for, SUM(x.theirs) AS runs_against
        FROM (
            SELECT season, home_team_id AS team_id, home_score AS mine, away_score AS theirs
            FROM game_results WHERE league_level = :lvl AND game_type = 'regular'
              AND game_outcome <> 'CANCELLED'%(only)s
            UNION ALL
            SELECT season, away_team_id AS team_id, away_score AS mine, home_score AS theirs
            FROM game_results WHERE league_level = :lvl AND game_type = 'regular'
              AND game_outcome <> 'CANCELLED'%(only)s
        ) x
        GROUP BY x.season, x.team_id
    """ % {"only": only}), {"lvl": int(level), "season": season_id}).mappings().all()
    by_season: Dict[int, List[Dict[str, Any]]] = {}
    for r in rows:
        by_season.setdefault(int(r["season"]), []).append(dict(r))
    return by_season


def _team_groups(conn, level: int) -> Dict[int, Tuple[Any, Any]]:
    rows = conn.execute(text(
        "SELECT id, conference, division FROM teams WHERE team_level = :lvl"),
        {"lvl": int(level)}).all()
    return {int(r[0]): (r[1], r[2]) for r in rows}


def season_rows(conn, team: Dict[str, Any], latest_only: bool = False) -> List[Dict[str, Any]]:
    """Every season the club has a record in, newest first; or only the
    level's latest season, for an affiliate's line."""
    level = int(team["team_level"])
    team_id = int(team["id"])
    seasons = _seasons(conn)
    groups = _team_groups(conn, level)
    mine_group = groups.get(team_id, (None, None))
    series = conn.execute(text(
        "SELECT * FROM playoff_series WHERE league_level = :lvl AND "
        "(team_a_id = :t OR team_b_id = :t)"), {"lvl": level, "t": team_id}).mappings().all()
    series_by_year: Dict[int, List[Dict[str, Any]]] = {}
    for s in series:
        series_by_year.setdefault(int(s["league_year_id"]), []).append(dict(s))

    latest = None
    if latest_only:
        latest = conn.execute(text(
            "SELECT MAX(season) FROM game_results WHERE league_level = :lvl AND game_type = 'regular'"),
            {"lvl": level}).scalar()
        if latest is None:
            return []
    out = []
    for season_id, records in _records(conn, level, None if latest is None else int(latest)).items():
        mine = next((r for r in records if int(r["team_id"]) == team_id), None)
        if not mine or season_id not in seasons:
            continue
        # College ranks within its conference; MLB within its division;
        # a minor league, which has neither, within the level.
        if level == COLLEGE_LEVEL:
            same = [r for r in records if groups.get(int(r["team_id"]), (None,))[0] == mine_group[0]]
            group_name = mine_group[0]
        elif mine_group[1]:
            same = [r for r in records if groups.get(int(r["team_id"])) == mine_group]
            group_name = " ".join(str(part) for part in mine_group if part)
        else:
            same, group_name = records, None
        league_year_id = seasons[season_id]["league_year_id"]
        wins, losses = _int(mine["wins"]), _int(mine["losses"])
        out.append({
            "league_year_id": league_year_id, "year": seasons[season_id]["year"],
            "wins": wins, "losses": losses,
            "pct": round(wins / (wins + losses), 3) if wins + losses else None,
            "runs_for": _int(mine["runs_for"]), "runs_against": _int(mine["runs_against"]),
            "run_diff": _int(mine["runs_for"]) - _int(mine["runs_against"]),
            "group": group_name, "finish": division_finish(team_id, same),
            "postseason": postseason_run(team_id, series_by_year.get(league_year_id, [])),
        })
    out.sort(key=lambda r: -r["year"])
    return out


def _awards(conn, team_ids: List[int]) -> List[Dict[str, Any]]:
    if not team_ids:
        return []
    rows = conn.execute(text("""
        SELECT pa.player_id, pa.league_year_id, pa.award_code, pa.sub_league, pa.position_code,
               pa.team_id, at.name AS award_name, at.category,
               p.firstName AS first_name, p.lastName AS last_name, ly.league_year
        FROM player_awards pa
        JOIN award_types at ON at.code = pa.award_code
        LEFT JOIN simbbPlayers p ON p.id = pa.player_id
        LEFT JOIN league_years ly ON ly.id = pa.league_year_id
        WHERE pa.is_winner = 1 AND pa.team_id IN (%s)
        ORDER BY ly.league_year DESC, at.sort_order, pa.award_code
    """ % ", ".join(str(int(t)) for t in team_ids))).mappings().all()
    return [{
        "player_id": int(r["player_id"]),
        "name": ("%s %s" % (r["first_name"] or "", r["last_name"] or "")).strip(),
        "league_year_id": int(r["league_year_id"]), "year": r["league_year"],
        "award_code": r["award_code"], "award_name": r["award_name"], "category": r["category"],
        "position": r["position_code"] or None, "team_id": r["team_id"],
    } for r in rows]


def _leaders(conn, team_id: int) -> Dict[str, List[Dict[str, Any]]]:
    """A player's totals over every season with the club, top few in each."""
    bat = conn.execute(text("""
        SELECT b.player_id, p.firstName AS first_name, p.lastName AS last_name,
               SUM(b.games) AS g, SUM(b.at_bats) AS ab, SUM(b.hits) AS h, SUM(b.home_runs) AS hr,
               SUM(b.rbi) AS rbi, SUM(b.stolen_bases) AS sb, SUM(b.runs) AS r
        FROM player_batting_stats b JOIN simbbPlayers p ON p.id = b.player_id
        WHERE b.team_id = :t GROUP BY b.player_id, p.firstName, p.lastName
    """), {"t": int(team_id)}).mappings().all()
    pit = conn.execute(text("""
        SELECT s.player_id, p.firstName AS first_name, p.lastName AS last_name,
               SUM(s.games) AS g, SUM(s.wins) AS w, SUM(s.strikeouts) AS so, SUM(s.saves) AS sv,
               SUM(s.innings_pitched_outs) AS ipo, SUM(s.earned_runs) AS er
        FROM player_pitching_stats s JOIN simbbPlayers p ON p.id = s.player_id
        WHERE s.team_id = :t GROUP BY s.player_id, p.firstName, p.lastName
    """), {"t": int(team_id)}).mappings().all()

    def top(rows, key, label, fmt=None, keep=lambda r: True, low=False):
        if fmt is None:
            fmt = lambda r: _int(r[key])  # noqa: E731  (a SQL sum may be a Decimal)
        listed = [r for r in rows if keep(r) and r[key] is not None and float(r[key]) > 0]
        listed.sort(key=lambda r: (float(r[key]) if low else -float(r[key])))
        return {"key": key, "label": label, "rows": [{
            "player_id": int(r["player_id"]),
            "name": ("%s %s" % (r["first_name"] or "", r["last_name"] or "")).strip(),
            "value": fmt(r), "games": _int(r["g"]),
        } for r in listed[:LEADERS]]}

    bat = [dict(r) for r in bat]
    for r in bat:
        r["avg"] = (_int(r["h"]) / _int(r["ab"])) if _int(r["ab"]) else None
    pit = [dict(r) for r in pit]
    for r in pit:
        r["era"] = (_int(r["er"]) * 27.0 / _int(r["ipo"])) if _int(r["ipo"]) else None
    return {
        "batting": [
            top(bat, "hr", "Home runs"), top(bat, "h", "Hits"), top(bat, "rbi", "Runs batted in"),
            top(bat, "sb", "Stolen bases"),
            top(bat, "avg", "Batting average (300 at bats)",
                fmt=lambda r: ("%.3f" % r["avg"]).lstrip("0"), keep=lambda r: _int(r["ab"]) >= 300),
        ],
        "pitching": [
            top(pit, "w", "Wins"), top(pit, "so", "Strikeouts"), top(pit, "sv", "Saves"),
            top(pit, "era", "ERA (150 innings)", fmt=lambda r: "%.2f" % r["era"],
                keep=lambda r: _int(r["ipo"]) >= 450, low=True),
        ],
    }


def _draft_classes(conn, org_id: int) -> List[Dict[str, Any]]:
    rows = conn.execute(text("""
        SELECT dp.league_year_id, ly.league_year, dp.round, dp.pick_in_round, dp.overall_pick,
               dp.original_org_id, dp.player_id, p.firstName AS first_name, p.lastName AS last_name,
               p.ptype
        FROM draft_picks dp
        LEFT JOIN league_years ly ON ly.id = dp.league_year_id
        LEFT JOIN simbbPlayers p ON p.id = dp.player_id
        WHERE dp.current_org_id = :o AND dp.player_id IS NOT NULL
        ORDER BY ly.league_year DESC, dp.overall_pick
    """), {"o": int(org_id)}).mappings().all()
    classes: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        entry = classes.setdefault(int(r["league_year_id"]), {
            "league_year_id": int(r["league_year_id"]), "year": r["league_year"], "picks": []})
        entry["picks"].append({
            "round": int(r["round"]), "pick_in_round": int(r["pick_in_round"]),
            "overall_pick": int(r["overall_pick"]), "player_id": int(r["player_id"]),
            "name": ("%s %s" % (r["first_name"] or "", r["last_name"] or "")).strip(),
            "ptype": r["ptype"], "acquired": int(r["original_org_id"]) != int(org_id),
        })
    return sorted(classes.values(), key=lambda c: -(c["year"] or 0))


def _payroll(conn, org_id: int) -> Optional[float]:
    """What the organization pays in salary this season, its shares included."""
    value = conn.execute(text("""
        SELECT SUM(cd.salary * cts.salary_share)
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
        WHERE c.isActive = 1 AND cts.orgID = :o
    """), {"o": int(org_id)}).scalar()
    return None if value is None else round(float(value), 2)


def org_page(conn, org_id: int) -> Dict[str, Any]:
    """Everything an organization's page shows that is not live."""
    from services import staff_history

    org = _org(conn, org_id)
    college = (org["league"] or "").lower() == "college"
    teams = _teams(conn, org_id)
    main = next((t for t in teams if int(t["team_level"]) == (COLLEGE_LEVEL if college else MLB_LEVEL)),
                teams[0] if teams else None)
    if main is None:
        raise ValueError("Organization %s has no club" % org_id)
    seats = {role: staff_history.holder(org[staff_history.ROLES[role]])
             for role in staff_history.roles_for("college" if college else "mlb")}
    seasons = season_rows(conn, main)
    return {
        "org_id": int(org_id), "org_abbrev": org["org_abbrev"],
        "league": "college" if college else "mlb",
        "team": main,
        # Unassigned plays no games: it is no affiliate.
        "affiliates": [{**t, "season": next(iter(season_rows(conn, t, latest_only=True)), None)}
                       for t in teams
                       if t["id"] != main["id"] and int(t["team_level"]) != UNASSIGNED_LEVEL],
        "staff": {"current": seats, "history": staff_history.terms_for_org(conn, org_id),
                  "recorded": staff_history.installed(conn),
                  "labels": staff_history.ROLE_LABELS},
        "payroll": None if college else _payroll(conn, org_id),
        "seasons": seasons,
        "titles": [{"year": s["year"], "league_year_id": s["league_year_id"],
                    "title": s["postseason"]["result"]}
                   for s in seasons if s["postseason"] and s["postseason"]["champion"]],
        "awards": _awards(conn, [int(t["id"]) for t in teams]),
        "leaders": _leaders(conn, int(main["id"])),
        "draft_classes": [] if college else _draft_classes(conn, org_id),
    }


# ---------------------------------------------------------------------------
# Recent activity
# ---------------------------------------------------------------------------

def _names(conn, player_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    if not player_ids:
        return {}
    rows = conn.execute(text(
        "SELECT id, firstName, lastName, ptype FROM simbbPlayers WHERE id IN (%s)"
        % ", ".join(str(int(p)) for p in set(player_ids)))).all()
    return {int(r[0]): {"name": ("%s %s" % (r[1] or "", r[2] or "")).strip(), "ptype": r[3]}
            for r in rows}


def _levels_now(conn, player_ids: List[int]) -> Dict[int, int]:
    if not player_ids:
        return {}
    rows = conn.execute(text(
        "SELECT playerID, current_level FROM contracts WHERE isFinished = 0 AND playerID IN (%s)"
        % ", ".join(str(int(p)) for p in set(player_ids)))).all()
    return {int(r[0]): int(r[1]) for r in rows if r[1] is not None}


def org_activity(conn, org_id: int, league_year_id: int,
                 now: Optional[datetime] = None) -> Dict[str, Any]:
    """Internal moves from the last week, and this season's trades that
    moved a player on or off an MLB roster."""
    cutoff = (now or datetime.utcnow()) - timedelta(days=RECENT_DAYS)
    moves = conn.execute(text("""
        SELECT id, transaction_type, player_id, details, executed_at, executed_by
        FROM transaction_log
        WHERE primary_org_id = :o AND executed_at >= :cut AND transaction_type IN (%s)
        ORDER BY executed_at DESC, id DESC
    """ % ", ".join("'%s'" % kind for kind in INTERNAL_MOVES)),
        {"o": int(org_id), "cut": cutoff}).mappings().all()
    trades = conn.execute(text("""
        SELECT id, primary_org_id, secondary_org_id, details, executed_at
        FROM transaction_log
        WHERE transaction_type = 'trade' AND league_year_id = :ly
          AND (primary_org_id = :o OR secondary_org_id = :o)
        ORDER BY executed_at DESC, id DESC
    """), {"o": int(org_id), "ly": int(league_year_id)}).mappings().all()

    trade_rows = []
    for t in trades:
        details = _details(t["details"])
        ids = [int(p) for p in (details.get("players_to_a") or []) + (details.get("players_to_b") or [])]
        moved = trade_moves_mlb(details, org_id, _levels_now(conn, ids))
        if not moved["touches_mlb"]:
            continue
        other = int(t["secondary_org_id"] if int(t["primary_org_id"]) == int(org_id)
                    else t["primary_org_id"])
        trade_rows.append({"id": int(t["id"]), "partner_org_id": other,
                           "executed_at": str(t["executed_at"]) if t["executed_at"] else None,
                           "received": moved["received"], "sent": moved["sent"]})
    everyone = ([int(m["player_id"]) for m in moves if m["player_id"]]
                + [p for t in trade_rows for p in t["received"] + t["sent"]])
    names = _names(conn, everyone)
    partners = {int(r[0]): r[1] for r in conn.execute(text(
        "SELECT id, org_abbrev FROM organizations")).all()}
    for t in trade_rows:
        t["partner_abbrev"] = partners.get(t["partner_org_id"])
        t["received"] = [{"player_id": p, **names.get(p, {"name": "Player %d" % p})} for p in t["received"]]
        t["sent"] = [{"player_id": p, **names.get(p, {"name": "Player %d" % p})} for p in t["sent"]]
    return {
        "org_id": int(org_id), "since": cutoff.isoformat(),
        "internal_moves": [{
            "id": int(m["id"]), "kind": m["transaction_type"],
            "player_id": int(m["player_id"]) if m["player_id"] else None,
            **names.get(int(m["player_id"] or 0), {"name": None, "ptype": None}),
            # Only the levels: the rest of a log entry is for the commissioner.
            "from_level": _details(m["details"]).get("from_level"),
            "to_level": _details(m["details"]).get("to_level"),
            "level": _details(m["details"]).get("level"),
            "executed_at": str(m["executed_at"]) if m["executed_at"] else None,
            "executed_by": m["executed_by"],
        } for m in moves],
        "mlb_trades": trade_rows,
    }


# ---------------------------------------------------------------------------
# The projected lineup
# ---------------------------------------------------------------------------

POSITION_LABELS = {"c": "C", "fb": "1B", "sb": "2B", "tb": "3B", "ss": "SS",
                   "lf": "LF", "cf": "CF", "rf": "RF", "dh": "DH"}


def rotation_turns(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    The club's set rotation from the starter pick's candidates, in the order
    its turns come. A candidate without a slot is a spot starter or, when
    the club has set no rotation, any pitcher: neither is a turn.
    """
    return [{"player_id": int(c["player_id"]), "slot": int(c["slot"])}
            for c in candidates if c.get("slot") is not None]


def projected_lineup(conn, team_id: int, league_year_id: int, week: int) -> Dict[str, Any]:
    """
    The lineup the game engine would field for the club today, from its
    gameplan: its next starter, the defence, the batting order and the
    bench, built by the engine's own builder (services/game_payload). Against
    a pitcher of unknown hand, so a platoon plan uses its default side.
    """
    from services.game_payload import _get_level_rules_for_league, build_team_game_side
    from services.rotation import get_rotation_pitcher_ids, pick_starting_pitcher

    level = conn.execute(text("SELECT team_level FROM teams WHERE id = :t"),
                         {"t": int(team_id)}).scalar()
    if level is None:
        raise ValueError("No team %s" % team_id)
    empty = {"team_id": int(team_id), "week": int(week), "starting_pitcher": None,
             "lineup": [], "bench": [], "rotation": [], "rotation_set": False}
    try:
        rotation = pick_starting_pitcher(conn, int(team_id), int(league_year_id))
    except ValueError:
        # No pitcher on the roster: there is no lineup to project.
        return {**empty, "reason": "The club has no pitchers on its roster."}
    side = build_team_game_side(
        conn=conn, team_id=int(team_id), league_level_id=int(level),
        league_year_id=int(league_year_id), season_week=max(1, int(week)),
        starter_id=int(rotation["starter_id"]), vs_hand=None, random_seed=None,
        use_dh=bool(_get_level_rules_for_league(conn, int(level)).get("dh")),
        rotation_pitcher_ids=get_rotation_pitcher_ids(conn, int(team_id)),
    )
    if side.get("starting_pitcher_id") is None:
        return {**empty, "reason": "The club has nobody on its roster."}
    fielded = {int(pid): code for code, pid in (side.get("defense") or {}).items()
               if pid is not None and code in POSITION_LABELS}
    turns = rotation_turns(rotation.get("candidates") or [])
    names = _names(conn, list(side.get("lineup") or []) + [int(side["starting_pitcher_id"])]
                   + list(side.get("bench") or []) + [t["player_id"] for t in turns])

    def who(pid):
        return {"player_id": int(pid), **names.get(int(pid), {"name": "Player %d" % pid})}

    return {
        "team_id": int(team_id), "week": int(week),
        "starting_pitcher": who(side["starting_pitcher_id"]),
        "lineup": [{**who(pid), "order": index + 1,
                    "position": POSITION_LABELS.get(fielded.get(int(pid), ""), None)}
                   for index, pid in enumerate(side.get("lineup") or [])],
        "bench": [who(pid) for pid in side.get("bench") or []
                  if (names.get(int(pid)) or {}).get("ptype") != "Pitcher"],
        # The rotation in the order its turns come, the man whose turn it is first.
        "rotation": [{**who(t["player_id"]), "slot": t["slot"], "turn": index + 1,
                      "starts_next": t["player_id"] == int(side["starting_pitcher_id"])}
                     for index, t in enumerate(turns)],
        "rotation_set": bool(turns),
    }


# ---------------------------------------------------------------------------
# The league's payrolls
# ---------------------------------------------------------------------------

def league_payrolls(conn) -> Dict[str, Any]:
    """
    Every MLB organization's salary this season, shares included (the same
    sum an organization's page shows), most first, with its place. Clubs
    that pay the same share a place. Public, as each page's payroll is.
    """
    from services.org_constants import MLB_ORG_MAX, MLB_ORG_MIN

    rows = conn.execute(text("""
        SELECT o.id AS org_id, o.org_abbrev, COALESCE(p.payroll, 0) AS payroll
        FROM organizations o
        LEFT JOIN (
            SELECT cts.orgID AS org_id, SUM(cd.salary * cts.salary_share) AS payroll
            FROM contracts c
            JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
            JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
            WHERE c.isActive = 1
            GROUP BY cts.orgID
        ) p ON p.org_id = o.id
        WHERE o.id BETWEEN :lo AND :hi
    """), {"lo": MLB_ORG_MIN, "hi": MLB_ORG_MAX}).mappings().all()
    clubs = sorted(({"org_id": int(r["org_id"]), "org_abbrev": r["org_abbrev"],
                     "payroll": round(float(r["payroll"] or 0), 2)} for r in rows),
                   key=lambda club: (-club["payroll"], club["org_abbrev"] or ""))
    for index, club in enumerate(clubs):
        same = index > 0 and club["payroll"] == clubs[index - 1]["payroll"]
        club["rank"] = clubs[index - 1]["rank"] if same else index + 1
    return {"clubs": clubs, "count": len(clubs)}


# ---------------------------------------------------------------------------
# A game not yet played
# ---------------------------------------------------------------------------

def games_before(conn, team_id: int, game: Dict[str, Any]) -> int:
    """
    The club's games still to play that come before ``game`` in its season:
    earlier weeks, earlier days of the week, then earlier ids on the same day.
    Each one is a rotation turn taken before it.
    """
    return int(conn.execute(text("""
        SELECT COUNT(*) FROM gamelist g
        LEFT JOIN game_results gr ON gr.game_id = g.id
        WHERE g.season = :season AND gr.game_id IS NULL
          AND (g.home_team = :t OR g.away_team = :t)
          AND (g.season_week < :w
               OR (g.season_week = :w AND (g.season_subweek < :d
                   OR (g.season_subweek = :d AND g.id < :id))))
    """), {"season": game["season"], "t": int(team_id), "w": int(game["season_week"]),
           "d": game["season_subweek"], "id": int(game["id"])}).scalar() or 0)


def probable_starter(rotation: Dict[str, Any], ahead: int) -> Tuple[int, str]:
    """
    (pitcher id, basis) for a game with ``ahead`` of the club's games before
    it. The next game ("next"): whoever the engine would start today, rest
    and spot starts included. A later one ("rotation"): the turn it falls on.
    With no set rotation the engine chooses by rest on the day, so today's
    choice stands in ("unset").
    """
    turns = rotation_turns(rotation.get("candidates") or [])
    if ahead <= 0:
        return int(rotation["starter_id"]), "next"
    if not turns:
        return int(rotation["starter_id"]), "unset"
    return int(turns[ahead % len(turns)]["player_id"]), "rotation"


def game_preview(conn, game_id: int) -> Dict[str, Any]:
    """
    Who should play in a game not yet played, from each club's gameplan as it
    stands: each side's probable starter by its rotation's turns, and the
    lineup the engine's own builder fields against the other side's starter
    (so a platoon plan shows the side it would use). Probable, not certain:
    rest, injuries and gameplan changes before the day can change it. Only
    names, positions and order go out, as with ``projected_lineup``. A played
    game says so; its box score has the real lineups.
    """
    from services.game_payload import (
        _get_level_rules_for_league, _get_pitch_hands_bulk,
        _resolve_league_year_id_for_game, build_team_game_side,
    )
    from services.rotation import get_rotation_pitcher_ids, pick_starting_pitcher

    game = conn.execute(text(
        "SELECT id, season, season_week, season_subweek, league_level, home_team, away_team "
        "FROM gamelist WHERE id = :g"), {"g": int(game_id)}).mappings().first()
    if not game:
        raise ValueError("No game %s" % game_id)
    base = {"game_id": int(game_id), "season_week": int(game["season_week"]),
            "season_subweek": game["season_subweek"]}
    if conn.execute(text("SELECT 1 FROM game_results WHERE game_id = :g"),
                    {"g": int(game_id)}).first():
        return {**base, "played": True, "home": None, "away": None}

    league_year_id = int(_resolve_league_year_id_for_game(conn, game))
    level = int(game["league_level"])
    use_dh = bool(_get_level_rules_for_league(conn, level).get("dh"))
    teams = {"home": int(game["home_team"]), "away": int(game["away_team"])}

    picks: Dict[str, Optional[Dict[str, Any]]] = {}
    for side, team_id in teams.items():
        try:
            rotation = pick_starting_pitcher(conn, team_id, league_year_id)
        except ValueError:
            picks[side] = None           # no pitcher on the roster
            continue
        ahead = games_before(conn, team_id, game)
        starter_id, basis = probable_starter(rotation, ahead)
        picks[side] = {"starter_id": starter_id, "basis": basis, "games_before": ahead}
    hands = _get_pitch_hands_bulk(conn, [p["starter_id"] for p in picks.values() if p])

    out: Dict[str, Any] = {**base, "played": False, "league_year_id": league_year_id}
    for side, team_id in teams.items():
        pick = picks[side]
        other = picks["away" if side == "home" else "home"]
        empty = {"team_id": team_id, "starting_pitcher": None, "lineup": [],
                 "basis": None, "games_before": None}
        if pick is None:
            out[side] = {**empty, "reason": "The club has no pitchers on its roster."}
            continue
        built = build_team_game_side(
            conn=conn, team_id=team_id, league_level_id=level,
            league_year_id=league_year_id, season_week=max(1, int(game["season_week"])),
            starter_id=int(pick["starter_id"]),
            vs_hand=hands.get(int(other["starter_id"])) if other else None,
            random_seed=None, use_dh=use_dh,
            rotation_pitcher_ids=get_rotation_pitcher_ids(conn, team_id),
        )
        if built.get("starting_pitcher_id") is None:
            out[side] = {**empty, "reason": "The club has nobody on its roster."}
            continue
        fielded = {int(pid): code for code, pid in (built.get("defense") or {}).items()
                   if pid is not None and code in POSITION_LABELS}
        lineup_ids = [int(pid) for pid in built.get("lineup") or []]
        sp_id = int(built["starting_pitcher_id"])
        names = _names(conn, lineup_ids + [sp_id])

        def who(pid: int) -> Dict[str, Any]:
            return {"player_id": pid, **names.get(pid, {"name": "Player %d" % pid})}

        out[side] = {
            "team_id": team_id,
            "starting_pitcher": {**who(sp_id), "throws": hands.get(sp_id)},
            "lineup": [{**who(pid), "order": index + 1,
                        "position": POSITION_LABELS.get(fielded.get(pid, ""), None)}
                       for index, pid in enumerate(lineup_ids)],
            "basis": pick["basis"],
            "games_before": pick["games_before"],
            # Against which hand the lineup was set, as the engine saw it.
            "vs_hand": hands.get(int(other["starter_id"])) if other else None,
        }
    return out
