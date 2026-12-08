# services/roster_rules.py
"""
Roster rules that are enforced, the organization movement view, and the
league's trade block.

  - Roster limits. During the season a club over a level's limit has its
    surplus moved to the unassigned level before games are simulated: the
    lowest-rated players by the club's OWN scouts' overall, never the true
    ratings. Each move is recorded so the club is told and can put it right.
    In the offseason clubs may hold any numbers.
  - Injured-list terms. A player placed on the injured list stays for a
    minimum number of weeks from when he was placed. Only a player who is
    hurt may be placed during the season: injured-list players do not count
    against a limit, so without that the limits would mean nothing.
  - The movement view: one answer with every player a club holds at every
    level, as its scouts see him, with what a decision needs.
  - The trade block: players a club says it will move, and what it is
    looking for, seen across the league through each viewer's own scouts.

Nothing here applies until migrations/season2_roster_rules.sql has run
(``installed``). Docs: docs/roster_rules.md.  Tests: tests/test_roster_rules.py.
"""

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

log = logging.getLogger("app")

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

PRO_LEVELS = (4, 9)            # unassigned to MLB
UNASSIGNED_LEVEL = 4
MAX_NOTE = 200
NEED_POSITIONS = ("SP", "RP", "C", "1B", "2B", "3B", "SS", "LF", "CF", "RF", "DH")

DEFAULT_SETTINGS: Dict[str, Any] = {
    # Move a club's surplus to the unassigned level before games, in season.
    "enforce_limits": True,
    # Weeks a player must stay on the injured list from when he was placed.
    "il_min_weeks": 2,
    # In season, only a player who is hurt may be placed on the injured list.
    "il_requires_injury": True,
}


def normalize_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = dict(DEFAULT_SETTINGS)
    for key in ("enforce_limits", "il_requires_injury"):
        if raw and key in raw:
            out[key] = bool(raw[key])
    if raw and raw.get("il_min_weeks") is not None:
        try:
            weeks = int(raw["il_min_weeks"])
        except (TypeError, ValueError):
            raise ValueError("il_min_weeks must be a whole number of weeks")
        if not 0 <= weeks <= 26:
            raise ValueError("il_min_weeks must be between 0 and 26")
        out["il_min_weeks"] = weeks
    return out


_INSTALLED = False
_TABLES = ("roster_settings", "injured_list_terms", "roster_forced_moves",
           "trade_block", "trade_block_needs")


def installed(conn) -> bool:
    """Whether the roster rule tables exist (cached once they do)."""
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        count = conn.execute(text(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name IN (%s)"
            % ", ".join("'%s'" % name for name in _TABLES))).scalar()
    except Exception:  # noqa: BLE001  (a database without information_schema)
        return False
    _INSTALLED = int(count or 0) == len(_TABLES)
    return _INSTALLED


def _require_installed(conn) -> None:
    if not installed(conn):
        raise ValueError("Roster rules are not turned on yet (migrations/season2_roster_rules.sql)")


def get_settings(conn) -> Dict[str, Any]:
    if not installed(conn):
        return normalize_settings(None)
    raw = conn.execute(text("SELECT settings_json FROM roster_settings WHERE id = 1")).scalar()
    try:
        return normalize_settings(json.loads(raw) if raw else None)
    except (ValueError, TypeError):
        log.warning("roster settings are unreadable; using the defaults")
        return normalize_settings(None)


def save_settings(conn, changes: Dict[str, Any]) -> Dict[str, Any]:
    _require_installed(conn)
    merged = normalize_settings({**get_settings(conn), **(changes or {})})
    payload = json.dumps(merged)
    updated = conn.execute(text(
        "UPDATE roster_settings SET settings_json = :j WHERE id = 1"), {"j": payload}).rowcount
    if not updated:
        exists = conn.execute(text("SELECT COUNT(*) FROM roster_settings WHERE id = 1")).scalar()
        if not exists:
            conn.execute(text(
                "INSERT INTO roster_settings (id, settings_json) VALUES (1, :j)"), {"j": payload})
    return merged


def season_clock(conn) -> Dict[str, Any]:
    """The week the league is in, and whether it is the offseason."""
    row = conn.execute(text(
        "SELECT week, is_offseason FROM timestamp_state WHERE id = 1")).first()
    if not row:
        return {"week": 0, "offseason": True}
    return {"week": int(row[0] or 0), "offseason": bool(row[1])}


# ---------------------------------------------------------------------------
# Injured-list terms (pure rules, then storage)
# ---------------------------------------------------------------------------

def il_eligible_week(placed_week: int, min_weeks: int) -> int:
    """The first week a player placed in ``placed_week`` may come off."""
    return int(placed_week) + max(0, int(min_weeks))


def il_block_reason(term: Optional[Dict[str, Any]], league_year_id: int, week: int,
                    offseason: bool) -> Optional[str]:
    """Why a player may not come off the injured list yet, or None if he may.

    A term binds only in the season it was set in, and never in the offseason.
    """
    if not term or offseason:
        return None
    if int(term["league_year_id"]) != int(league_year_id):
        return None
    eligible = il_eligible_week(term["placed_week"], term["min_weeks"])
    if int(week) >= eligible:
        return None
    left = eligible - int(week)
    return ("He went on the injured list in week %d and must stay %d %s: he can come off "
            "in week %d (%d more %s)."
            % (int(term["placed_week"]), int(term["min_weeks"]),
               "week" if int(term["min_weeks"]) == 1 else "weeks", eligible, left,
               "week" if left == 1 else "weeks"))


def _is_hurt(conn, player_id: int) -> bool:
    row = conn.execute(text("""
        SELECT COUNT(*) FROM player_injury_events pie
        JOIN player_injury_state pis ON pis.player_id = pie.player_id
        WHERE pie.player_id = :pid AND pie.weeks_remaining > 0 AND pis.status = 'injured'
    """), {"pid": int(player_id)}).scalar()
    return int(row or 0) > 0


def check_il_placement(conn, player_id: int) -> None:
    """Refuse an injured-list placement the rules do not allow."""
    if not installed(conn):
        return
    settings = get_settings(conn)
    if not settings["il_requires_injury"] or season_clock(conn)["offseason"]:
        return
    if not _is_hurt(conn, player_id):
        raise ValueError("Only a player who is hurt can go on the injured list during the season.")


def record_il_placement(conn, contract_id: int, player_id: int, org_id: int,
                        league_year_id: int) -> Optional[Dict[str, Any]]:
    """Start a player's injured-list term. Returns the term, or None when off."""
    if not installed(conn):
        return None
    term = {"contract_id": int(contract_id), "player_id": int(player_id), "org_id": int(org_id),
            "league_year_id": int(league_year_id), "placed_week": season_clock(conn)["week"],
            "min_weeks": get_settings(conn)["il_min_weeks"]}
    conn.execute(text("DELETE FROM injured_list_terms WHERE contract_id = :contract_id"), term)
    conn.execute(text("""
        INSERT INTO injured_list_terms
            (contract_id, player_id, org_id, league_year_id, placed_week, min_weeks)
        VALUES (:contract_id, :player_id, :org_id, :league_year_id, :placed_week, :min_weeks)
    """), term)
    return term


def _terms(conn, contract_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    if not contract_ids or not installed(conn):
        return {}
    rows = conn.execute(text(
        "SELECT contract_id, league_year_id, placed_week, min_weeks FROM injured_list_terms "
        "WHERE contract_id IN (%s)" % ", ".join(str(int(i)) for i in contract_ids))).mappings().all()
    return {int(r["contract_id"]): dict(r) for r in rows}


def check_il_activation(conn, contract_id: int, league_year_id: int) -> None:
    """Refuse taking a player off the injured list before his term is up."""
    if not installed(conn):
        return
    term = _terms(conn, [contract_id]).get(int(contract_id))
    clock = season_clock(conn)
    reason = il_block_reason(term, league_year_id, clock["week"], clock["offseason"])
    if reason:
        raise ValueError(reason)


def clear_il_term(conn, contract_id: int) -> None:
    if installed(conn):
        conn.execute(text("DELETE FROM injured_list_terms WHERE contract_id = :c"),
                     {"c": int(contract_id)})


# ---------------------------------------------------------------------------
# Roster limits (pure rules)
# ---------------------------------------------------------------------------

def overall_value(value: Any) -> float:
    """A scouts' overall as a number; one that is not known sorts lowest."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return -1.0


def pick_surplus(players: List[Dict[str, Any]], max_roster: Optional[int]) -> List[Dict[str, Any]]:
    """
    The players a level must lose to be inside its limit: the lowest by the
    club's scouts' overall, then the oldest, then the highest id, so the same
    roster always gives the same answer. ``players`` are the level's active
    players (injured list excluded), each with ``overall``, ``age``, ``player_id``.
    """
    if max_roster is None or len(players) <= max_roster:
        return []
    ordered = sorted(players, key=lambda p: (overall_value(p.get("overall")),
                                             -int(p.get("age") or 0),
                                             -int(p["player_id"])))
    return ordered[: len(players) - int(max_roster)]


def level_counts(players: List[Dict[str, Any]], limits: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each level's active count against its limits, top level first."""
    out = []
    for level_id in sorted(limits, reverse=True):
        limit = limits[level_id]
        active = [p for p in players if p["level_id"] == level_id and not p["on_ir"]]
        injured = [p for p in players if p["level_id"] == level_id and p["on_ir"]]
        low, high = limit.get("min_roster"), limit.get("max_roster")
        unassigned = level_id == UNASSIGNED_LEVEL
        out.append({
            "level_id": level_id, "level_name": limit.get("level_name"),
            "count": len(active), "injured_list": len(injured),
            "min_roster": low, "max_roster": high,
            # The unassigned level has no limit, only a warning.
            "over_limit": bool(high is not None and len(active) > high and not unassigned),
            "under_limit": bool(low and len(active) < low),
            "warning": bool(unassigned and high is not None and len(active) > high),
        })
    return out


# ---------------------------------------------------------------------------
# A club's players as its own scouts see them
# ---------------------------------------------------------------------------

def _limits(conn) -> Dict[int, Dict[str, Any]]:
    rows = conn.execute(text(
        "SELECT id, league_level, min_roster, max_roster FROM levels "
        "WHERE id BETWEEN :lo AND :hi"), {"lo": PRO_LEVELS[0], "hi": PRO_LEVELS[1]}).mappings().all()
    return {int(r["id"]): {"level_name": r["league_level"],
                           "min_roster": int(r["min_roster"]) if r["min_roster"] is not None else None,
                           "max_roster": int(r["max_roster"]) if r["max_roster"] is not None else None}
            for r in rows}


def _scouted(conn, viewing_org_id: int, *, org_abbrev: Optional[str] = None,
             player_ids: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    """
    Pro players (unassigned to MLB) as ``viewing_org_id``'s scouts see them:
    one club's, or the ones named. The fog of war is the roster endpoints'
    own; a failure there fails the caller, the true ratings are never used.
    """
    from rosters import (_apply_fog_of_war, _build_player_with_ratings, _build_ratings_base_stmt,
                         _get_player_column_categories, _get_tables, _load_dist_by_level,
                         _load_position_weights)
    from services.ovr_core import load_breakpoints, load_weights

    stmt = _build_ratings_base_stmt(level_filter=PRO_LEVELS, org_abbrev=org_abbrev)
    if player_ids is not None:
        if not player_ids:
            return []
        stmt = stmt.where(_get_tables()["players"].c.id.in_([int(i) for i in player_ids]))
    rows = conn.execute(stmt).all()
    if not rows:
        return []
    col_cats = _get_player_column_categories()
    dist_by_level, _ = _load_dist_by_level(conn, col_cats)
    weights = _load_position_weights(conn)
    ovr_weights, breakpoints = load_weights(conn), load_breakpoints(conn)
    players = [_build_player_with_ratings(row, dist_by_level, col_cats, weights,
                                          ovr_weights=ovr_weights, breakpoints=breakpoints)
               for row in rows]
    players = _apply_fog_of_war(conn, players, rows, int(viewing_org_id),
                                dist_by_level, col_cats, weights)
    listed = _listed_positions(conn, [int(row._mapping["id"]) for row in rows])
    out = []
    for row, player in zip(rows, players):
        m = row._mapping
        bio = player.get("bio") or {}
        contract = player.get("contract") or {}
        detail = contract.get("current_year_detail") or {}
        out.append({
            "player_id": int(m["id"]),
            "name": ("%s %s" % (bio.get("firstname") or "", bio.get("lastname") or "")).strip(),
            "age": bio.get("age"),
            "ptype": bio.get("ptype"),
            "position": (listed.get(int(m["id"])) or player.get("listed_position")
                         or bio.get("listed_position")),
            "bats": bio.get("bat_hand"), "throws": bio.get("pitch_hand"),
            "overall": player.get("displayovr"),
            "org_id": int(m["org_id"]), "org_abbrev": m["org_abbrev"],
            "team_abbrev": m.get("team_abbrev"),
            "level_id": int(m["current_level"]),
            "contract_id": int(m["contract_id"]),
            "on_ir": bool(contract.get("on_ir")),
            "contract_year": contract.get("current_year"),
            "contract_years": contract.get("years"),
            "salary": detail.get("salary_for_org"),
        })
    return out


def _listed_positions(conn, player_ids: List[int]) -> Dict[int, str]:
    """Where each player is listed to play this league year ("SS", "RP")."""
    if not player_ids:
        return {}
    from services.listed_position import POSITION_DISPLAY
    try:
        rows = conn.execute(text(
            "SELECT lp.player_id, lp.position_code FROM player_listed_position lp "
            "WHERE lp.league_year_id = (SELECT current_league_year_id FROM league_state LIMIT 1) "
            "AND lp.player_id IN (%s)" % ", ".join(str(int(i)) for i in player_ids))).all()
    except Exception as e:  # noqa: BLE001  (positions are context, not a rule)
        log.warning("roster rules: listed positions unavailable: %s", e)
        return {}
    return {int(r[0]): POSITION_DISPLAY.get(r[1], r[1]) for r in rows}


def _org_abbrev(conn, org_id: int) -> str:
    abbrev = conn.execute(text("SELECT org_abbrev FROM organizations WHERE id = :o"),
                          {"o": int(org_id)}).scalar()
    if not abbrev:
        raise ValueError("No organization %s" % org_id)
    return abbrev


# ---------------------------------------------------------------------------
# Forced moves
# ---------------------------------------------------------------------------

def _open_forced(conn, org_id: int) -> List[Dict[str, Any]]:
    """Forced moves the club has not put right. One stops being open when it
    is acknowledged, or once the player is no longer where he was moved to."""
    if not installed(conn):
        return []
    rows = conn.execute(text("""
        SELECT f.id, f.player_id, f.contract_id, f.from_level, f.to_level, f.season_week,
               f.league_year_id, f.overall, f.created_at,
               c.current_level, c.isFinished
        FROM roster_forced_moves f
        LEFT JOIN contracts c ON c.id = f.contract_id
        WHERE f.org_id = :o AND f.resolved_at IS NULL
        ORDER BY f.id DESC
    """), {"o": int(org_id)}).mappings().all()
    still, stale = [], []
    for r in rows:
        moved_on = (r["current_level"] is None or r["isFinished"]
                    or int(r["current_level"]) != int(r["to_level"]))
        (stale if moved_on else still).append(r)
    if stale:
        conn.execute(text(
            "UPDATE roster_forced_moves SET resolved_at = CURRENT_TIMESTAMP, resolved_by = 'moved' "
            "WHERE id IN (%s)" % ", ".join(str(int(r["id"])) for r in stale)))
    return [{"id": int(r["id"]), "player_id": int(r["player_id"]),
             "contract_id": int(r["contract_id"]), "from_level": int(r["from_level"]),
             "to_level": int(r["to_level"]), "season_week": int(r["season_week"]),
             "league_year_id": int(r["league_year_id"]), "overall": r["overall"],
             "created_at": str(r["created_at"]) if r["created_at"] else None} for r in still]


def resolve_forced(conn, org_id: int, move_id: int, resolved_by: Optional[str]) -> bool:
    """A club acknowledges a forced move. True when one was marked."""
    _require_installed(conn)
    done = conn.execute(text("""
        UPDATE roster_forced_moves SET resolved_at = CURRENT_TIMESTAMP, resolved_by = :by
        WHERE id = :id AND org_id = :o AND resolved_at IS NULL
    """), {"id": int(move_id), "o": int(org_id), "by": (resolved_by or "club")[:64]}).rowcount
    return bool(done)


def clubs_over(conn, limits: Dict[int, Dict[str, Any]],
               org_id: Optional[int] = None) -> List[int]:
    """
    The clubs with a level over its limit, from one count of active players.
    Building a club's scouts' view costs a few tenths of a second, so the
    sweep does it only for these: most weeks that is nobody.
    """
    rows = conn.execute(text("""
        SELECT cts.orgID AS org_id, c.current_level AS level_id,
               COUNT(DISTINCT c.playerID) AS active
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.isActive = 1 AND COALESCE(c.onIR, 0) = 0
          AND c.current_level > :unassigned AND c.current_level <= :top
        GROUP BY cts.orgID, c.current_level
    """), {"unassigned": UNASSIGNED_LEVEL, "top": PRO_LEVELS[1]}).mappings().all()
    over = set()
    for row in rows:
        high = (limits.get(int(row["level_id"])) or {}).get("max_roster")
        if high is not None and int(row["active"]) > high:
            over.add(int(row["org_id"]))
    if org_id is not None:
        over &= {int(org_id)}
    return sorted(over)


def enforce_limits(conn, league_year_id: int, *, dry_run: bool = False,
                   org_id: Optional[int] = None) -> Dict[str, Any]:
    """
    Bring every club (or one) inside its roster limits by moving surplus
    players to the unassigned level. Does nothing in the offseason, when the
    rule is switched off, or before the tables exist.
    """
    if not installed(conn):
        return {"ran": False, "reason": "not installed", "moves": []}
    settings = get_settings(conn)
    clock = season_clock(conn)
    if not settings["enforce_limits"]:
        return {"ran": False, "reason": "enforcement is switched off", "moves": []}
    if clock["offseason"]:
        return {"ran": False, "reason": "offseason", "moves": []}

    from services.transactions import demote_player

    limits = _limits(conn)
    moves = []
    for oid in clubs_over(conn, limits, org_id):
        abbrev = _org_abbrev(conn, oid)
        players = _scouted(conn, int(oid), org_abbrev=abbrev)
        for level_id, limit in limits.items():
            if level_id == UNASSIGNED_LEVEL:
                continue
            active = [p for p in players if p["level_id"] == level_id and not p["on_ir"]]
            for player in pick_surplus(active, limit["max_roster"]):
                move = {"org_id": int(oid), "org_abbrev": abbrev,
                        "player_id": player["player_id"], "name": player["name"],
                        "contract_id": player["contract_id"], "from_level": level_id,
                        "to_level": UNASSIGNED_LEVEL, "overall": player["overall"]}
                moves.append(move)
                if dry_run:
                    continue
                demote_player(conn, contract_id=player["contract_id"],
                              target_level_id=UNASSIGNED_LEVEL, league_year_id=int(league_year_id),
                              executed_by="roster limits")
                conn.execute(text("""
                    INSERT INTO roster_forced_moves
                        (league_year_id, org_id, player_id, contract_id, from_level, to_level,
                         season_week, overall)
                    VALUES (:ly, :o, :p, :c, :f, :t, :w, :ovr)
                """), {"ly": int(league_year_id), "o": int(oid), "p": player["player_id"],
                       "c": player["contract_id"], "f": level_id, "t": UNASSIGNED_LEVEL,
                       "w": clock["week"],
                       "ovr": None if player["overall"] is None else str(player["overall"])[:16]})
    return {"ran": True, "dry_run": dry_run, "week": clock["week"], "moves": moves}


# ---------------------------------------------------------------------------
# The movement view
# ---------------------------------------------------------------------------

def movement_view(conn, org_id: int, league_year_id: int) -> Dict[str, Any]:
    """Everything the organization movement page shows for one club."""
    from rosters import _load_injury_data_for_players, _load_stamina_for_players

    abbrev = _org_abbrev(conn, org_id)
    players = _scouted(conn, int(org_id), org_abbrev=abbrev)
    ids = [p["player_id"] for p in players]
    injuries = _load_injury_data_for_players(conn, ids)
    stamina = _load_stamina_for_players(conn, ids)
    clock = season_clock(conn)
    on = installed(conn)
    settings = get_settings(conn)
    terms = _terms(conn, [p["contract_id"] for p in players if p["on_ir"]])
    block = _block_rows(conn, org_id=int(org_id)) if on else {}
    forced = _open_forced(conn, org_id)
    forced_ids = {move["player_id"] for move in forced}

    for player in players:
        hurt = injuries.get(player["player_id"]) or {}
        details = hurt.get("injury_details") or []
        player["injury"] = ({
            "name": ", ".join(d["injury_name"] for d in details),
            "weeks_remaining": max(d["weeks_remaining"] for d in details),
        } if details else None)
        fatigue = stamina.get(player["player_id"])
        player["stamina"] = fatigue["stamina"] if fatigue else None
        term = terms.get(player["contract_id"])
        reason = il_block_reason(term, league_year_id, clock["week"], clock["offseason"])
        player["il_term"] = ({
            "placed_week": int(term["placed_week"]), "min_weeks": int(term["min_weeks"]),
            "eligible_week": il_eligible_week(term["placed_week"], term["min_weeks"]),
            "locked": reason is not None, "reason": reason,
        } if term and player["on_ir"] else None)
        listed = block.get(player["player_id"])
        player["on_block"] = listed is not None
        player["block_note"] = listed["note"] if listed else None
        player["forced"] = player["player_id"] in forced_ids

    limits = _limits(conn)
    return {
        "org_id": int(org_id), "org_abbrev": abbrev, "league_year_id": int(league_year_id),
        "installed": on, "week": clock["week"], "offseason": clock["offseason"],
        "rules": {**settings,
                  # Whether the limits will be acted on at the next games.
                  "limits_enforced_now": bool(on and settings["enforce_limits"]
                                              and not clock["offseason"]),
                  "unassigned_level": UNASSIGNED_LEVEL},
        "levels": level_counts(players, limits),
        "players": players,
        "forced_moves": forced,
        "needs": get_needs(conn, org_id) if on else {"positions": [], "note": None},
    }


# ---------------------------------------------------------------------------
# The trade block
# ---------------------------------------------------------------------------

def clean_note(note: Any) -> Optional[str]:
    """A note as stored: trimmed, on one line, at most MAX_NOTE characters."""
    if note is None:
        return None
    text_value = " ".join(str(note).split())
    return text_value[:MAX_NOTE] or None


def clean_positions(positions: Any) -> List[str]:
    """The positions a club is looking for: known ones, once each, in order."""
    if not isinstance(positions, (list, tuple)):
        raise ValueError("positions must be a list")
    wanted = {str(p).strip().upper() for p in positions}
    unknown = wanted - set(NEED_POSITIONS)
    if unknown:
        raise ValueError("Unknown position: %s" % ", ".join(sorted(unknown)))
    return [p for p in NEED_POSITIONS if p in wanted]


def _block_rows(conn, org_id: Optional[int] = None) -> Dict[int, Dict[str, Any]]:
    rows = conn.execute(text(
        "SELECT org_id, player_id, note, created_by, created_at FROM trade_block"
        + (" WHERE org_id = :o" if org_id is not None else "")),
        {"o": int(org_id)} if org_id is not None else {}).mappings().all()
    return {int(r["player_id"]): {"org_id": int(r["org_id"]), "note": r["note"],
                                  "created_by": r["created_by"],
                                  "created_at": str(r["created_at"]) if r["created_at"] else None}
            for r in rows}


def _holds(conn, org_id: int, player_id: int) -> bool:
    count = conn.execute(text("""
        SELECT COUNT(*) FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.playerID = :p AND cts.orgID = :o AND c.isFinished = 0
          AND c.current_level BETWEEN :lo AND :hi
    """), {"p": int(player_id), "o": int(org_id), "lo": PRO_LEVELS[0], "hi": PRO_LEVELS[1]}).scalar()
    return int(count or 0) > 0


def block_add(conn, org_id: int, player_id: int, note: Any, created_by: Optional[str]) -> Dict[str, Any]:
    _require_installed(conn)
    if not _holds(conn, org_id, player_id):
        raise ValueError("That player is not under contract to this organization.")
    values = {"o": int(org_id), "p": int(player_id), "n": clean_note(note),
              "by": (created_by or None) and str(created_by)[:64]}
    conn.execute(text("DELETE FROM trade_block WHERE org_id = :o AND player_id = :p"), values)
    conn.execute(text(
        "INSERT INTO trade_block (org_id, player_id, note, created_by) VALUES (:o, :p, :n, :by)"),
        values)
    return {"org_id": int(org_id), "player_id": int(player_id), "note": values["n"], "on_block": True}


def block_remove(conn, org_id: int, player_id: int) -> bool:
    _require_installed(conn)
    gone = conn.execute(text("DELETE FROM trade_block WHERE org_id = :o AND player_id = :p"),
                        {"o": int(org_id), "p": int(player_id)}).rowcount
    return bool(gone)


def get_needs(conn, org_id: int) -> Dict[str, Any]:
    row = conn.execute(text(
        "SELECT needs_json, note FROM trade_block_needs WHERE org_id = :o"),
        {"o": int(org_id)}).first()
    if not row:
        return {"positions": [], "note": None}
    try:
        positions = clean_positions(json.loads(row[0]) if row[0] else [])
    except (ValueError, TypeError):
        positions = []
    return {"positions": positions, "note": row[1]}


def set_needs(conn, org_id: int, positions: Any, note: Any, updated_by: Optional[str]) -> Dict[str, Any]:
    _require_installed(conn)
    values = {"o": int(org_id), "j": json.dumps(clean_positions(positions)),
              "n": clean_note(note), "by": (updated_by or None) and str(updated_by)[:64]}
    conn.execute(text("DELETE FROM trade_block_needs WHERE org_id = :o"), values)
    conn.execute(text(
        "INSERT INTO trade_block_needs (org_id, needs_json, note, updated_by) "
        "VALUES (:o, :j, :n, :by)"), values)
    return get_needs(conn, org_id)


def block_view(conn, viewing_org_id: int) -> Dict[str, Any]:
    """The league's trade block as ``viewing_org_id``'s scouts see the players."""
    if not installed(conn):
        return {"installed": False, "players": [], "needs": []}
    listed = _block_rows(conn)
    players = _scouted(conn, int(viewing_org_id), player_ids=list(listed))
    shown, held = [], set()
    for player in players:
        entry = listed[player["player_id"]]
        # A player traded or released since he was listed is no longer his
        # old club's to offer.
        if entry["org_id"] != player["org_id"]:
            continue
        held.add(player["player_id"])
        shown.append({**player, "note": entry["note"], "listed_at": entry["created_at"]})
    stale = [pid for pid in listed if pid not in held]
    if stale:
        conn.execute(text("DELETE FROM trade_block WHERE player_id IN (%s)"
                          % ", ".join(str(int(pid)) for pid in stale)))
    needs = []
    for row in conn.execute(text("""
        SELECT n.org_id, o.org_abbrev, n.needs_json, n.note
        FROM trade_block_needs n JOIN organizations o ON o.id = n.org_id
        ORDER BY o.org_abbrev
    """)).mappings().all():
        try:
            positions = clean_positions(json.loads(row["needs_json"]) if row["needs_json"] else [])
        except (ValueError, TypeError):
            positions = []
        if positions or row["note"]:
            needs.append({"org_id": int(row["org_id"]), "org_abbrev": row["org_abbrev"],
                          "positions": positions, "note": row["note"]})
    shown.sort(key=lambda p: (-overall_value(p.get("overall")), p["name"]))
    return {"installed": True, "players": shown, "needs": needs,
            "positions": list(NEED_POSITIONS)}
