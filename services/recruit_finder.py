"""
The recruit finder: what a college program needs to pick recruits out of a
pool of thousands. For each recruit in the pool it adds

  * where his recruitment stands (the same status, fuzzed interest gauge and
    leading competitors the program's board shows),
  * the positions he has played and how ready he is at each (defensive
    familiarity, as a tier: the score itself is never sent),
  * whether the program has him on its board, or has passed on him,

and it filters and sorts on those. It also counts a program's roster by
position and class, so a program can see where it is thin.

The pool rows themselves, and their fog of war, come from the scouting
pool endpoint (scouting/__init__.py), which calls in here.
docs/recruit_finder.md describes the API.
"""

import logging
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import text

log = logging.getLogger(__name__)

COLLEGE_LEVEL = 3
INTEREST_ORDER = ["Low", "Medium", "High", "Very High"]
# Sorts the finder adds to the pool's own.
SORTS = ("familiarity", "competitors", "interest")
PASSED_MODES = ("hide", "only", "all")
# A recruit who has not played a position counts as able to play it from
# this tier up (by carry-over from the positions he has played).
CARRY_OVER_TIER = "Capable"
POSITION_GROUPS = ["P", "C", "1B", "2B", "3B", "SS", "LF", "CF", "RF"]
CLASSES = ["FR", "SO", "JR", "SR"]

_INSTALLED = False


def installed(conn) -> bool:
    """Whether the passes table exists (cached once it does)."""
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        count = conn.execute(text(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = 'recruiting_passes'")).scalar()
    except Exception:  # noqa: BLE001  (a database without information_schema)
        return False
    _INSTALLED = bool(count)
    return _INSTALLED


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def position_code(label: Optional[str]) -> Optional[str]:
    """ "SS" or "ss" -> "ss"; "1B" -> "fb"; None for anything else."""
    from services.familiarity import POSITION_LABELS
    wanted = (label or "").strip().upper()
    for code, shown in POSITION_LABELS.items():
        if wanted in (shown, code.upper()):
            return code
    return None


def familiarity_rows(own: Dict[str, float], settings) -> List[Dict[str, Any]]:
    """
    A recruit's positions, most familiar first, each with its tier against
    the college line (what he will be asked to do when he arrives).
    ``score`` is for sorting and filtering here and is removed before a row
    is sent.
    """
    from services.familiarity import POSITIONS, POSITION_LABELS, effective, tier
    eff = effective(own, settings.transfer)
    rows = [{"position": POSITION_LABELS[pos], "tier": tier(eff[pos], COLLEGE_LEVEL, settings),
             "played": own.get(pos, 0) > 0, "score": eff[pos]}
            for pos in POSITIONS if eff[pos] > 0]
    rows.sort(key=lambda r: (-r["score"], r["position"]))
    return rows


def leading_competitors(org_points: List[tuple], org_id: int) -> List[int]:
    """The team ids of the other schools with at least half the leader's
    points: ``org_points`` is [(org_id, team_id, points)]. Same rule as the board."""
    if not org_points:
        return []
    half = max(points for _, _, points in org_points) * 0.50
    return [team_id for other, team_id, points in org_points
            if other != int(org_id) and points >= half]


def parse_filters(args) -> Dict[str, Any]:
    """The finder's own filters from a query string."""
    from services.familiarity import TIERS

    def flag(name):
        return str(args.get(name, "")).lower() in ("1", "true", "yes")

    tier_name = next((t for t in TIERS if t.lower() == str(args.get("fam_min", "")).lower()), None)
    passed = str(args.get("passed", "hide")).lower()
    max_competitors = args.get("competitors_max", type=int)
    return {
        "position": position_code(args.get("fam_pos")),
        "min_tier": tier_name,
        "played_only": flag("fam_played"),
        "bats": (args.get("bats") or "").upper() or None,
        "throws": (args.get("throws") or "").upper() or None,
        "hide_committed": flag("hide_committed"),
        "max_competitors": max_competitors,
        "passed": passed if passed in PASSED_MODES else "hide",
        "board": {"on": True, "off": False}.get(str(args.get("board", "")).lower()),
        "scouted_only": flag("scouted"),
    }


def _row_at(player: Dict[str, Any], code: Optional[str]) -> Optional[Dict[str, Any]]:
    from services.familiarity import POSITION_LABELS
    label = POSITION_LABELS.get(code or "")
    return next((r for r in player.get("familiarity") or [] if r["position"] == label), None)


def keep(player: Dict[str, Any], f: Dict[str, Any]) -> bool:
    """Whether an annotated recruit passes the finder's filters."""
    from services.familiarity import TIERS
    rec = player.get("recruiting") or {}
    if f["passed"] == "hide" and rec.get("passed"):
        return False
    if f["passed"] == "only" and not rec.get("passed"):
        return False
    if f["board"] is not None and bool(rec.get("on_board")) != f["board"]:
        return False
    if f.get("scouted_only") and not rec.get("scouted"):
        return False
    if f["hide_committed"] and rec.get("committed_to"):
        return False
    if f["max_competitors"] is not None and len(rec.get("competitor_team_ids") or []) > f["max_competitors"]:
        return False
    if f["bats"] and (player.get("bat_hand") or "").upper() != f["bats"]:
        return False
    if f["throws"] and (player.get("pitch_hand") or "").upper() != f["throws"]:
        return False
    if f["position"]:
        row = _row_at(player, f["position"])
        if row is None:
            return False
        rank = TIERS.index(row["tier"])
        if f["min_tier"]:
            if rank < TIERS.index(f["min_tier"]):
                return False
        elif f["played_only"]:
            if not row["played"]:
                return False
        elif not row["played"] and rank < TIERS.index(CARRY_OVER_TIER):
            # A trace of carry-over from another position is not "plays there".
            return False
    return True


def sort_value(player: Dict[str, Any], sort: str, f: Dict[str, Any]) -> float:
    """What a finder sort orders by. Familiarity is at the position asked
    for, else at the recruit's best position."""
    rec = player.get("recruiting") or {}
    if sort == "competitors":
        return float(len(rec.get("competitor_team_ids") or []))
    if sort == "interest":
        gauge = rec.get("interest_gauge")
        return float(INTEREST_ORDER.index(gauge)) if gauge in INTEREST_ORDER else -1.0
    if sort == "familiarity":
        rows = player.get("familiarity") or []
        row = _row_at(player, f["position"]) if f["position"] else (rows[0] if rows else None)
        return float(row["score"]) if row else 0.0
    return 0.0


def is_scouted(player: Dict[str, Any]) -> bool:
    """Whether the program can see any of a recruit's potentials: they are
    "?" until it scouts him. Call on a row whose hidden values are hidden."""
    return any(key.endswith("_pot") and value not in (None, "", "?")
               for key, value in player.items())


def column_sort(players: List[Dict[str, Any]], name: str, descending: bool) -> None:
    """Order pool rows by one of their own columns, as the pool's SQL sort
    would: text without regard to case, a potential by its grade, and a
    row without a value last either way."""
    from services.familiarity import _GRADE_ORDER

    def value(player):
        v = player.get(name)
        if name.endswith("_pot"):
            # Ascending puts the best grade first, as the pool's SQL sort does.
            return -_GRADE_ORDER.index(v) if v in _GRADE_ORDER else None
        return v.lower() if isinstance(v, str) else v

    have = [p for p in players if value(p) is not None]
    lack = [p for p in players if value(p) is None]
    have.sort(key=value, reverse=descending)
    players[:] = have + lack


def strip_private(players: Iterable[Dict[str, Any]]) -> None:
    """Remove what was only for sorting: the familiarity scores."""
    for player in players:
        for row in player.get("familiarity") or []:
            row.pop("score", None)


def class_of(current_year: int, is_extension: bool) -> str:
    """FR/SO/JR/SR from a college contract (a redshirt year does not count)."""
    index = max(int(current_year) - 1, 1) if is_extension else int(current_year)
    return CLASSES[min(max(index, 1), 4) - 1]


def needs_table(roster: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    A roster counted by position and class. ``roster`` rows carry
    ``position`` ("SS", "SP"; a pitcher of either kind counts under "P"),
    ``class`` and ``leaving`` (in his last year of eligibility).
    """
    groups = {name: {"position": name, "total": 0, "leaving": 0,
                     "classes": {c: 0 for c in CLASSES}} for name in POSITION_GROUPS}
    other = {"position": "Other", "total": 0, "leaving": 0, "classes": {c: 0 for c in CLASSES}}
    for player in roster:
        position = (player.get("position") or "").upper()
        name = "P" if position in ("SP", "RP", "P") else position
        group = groups.get(name, other)
        group["total"] += 1
        group["classes"][player["class"]] += 1
        if player.get("leaving"):
            group["leaving"] += 1
    rows = list(groups.values())
    if other["total"]:
        rows.append(other)
    for row in rows:
        row["returning"] = row["total"] - row["leaving"]
    return rows


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _chunks(ids: List[int], size: int = 1000):
    for start in range(0, len(ids), size):
        yield ids[start:start + size]


def pass_ids(conn, org_id: int, league_year_id: int) -> set:
    if not installed(conn):
        return set()
    return {int(r[0]) for r in conn.execute(text(
        "SELECT player_id FROM recruiting_passes WHERE org_id = :o AND league_year_id = :ly"),
        {"o": int(org_id), "ly": int(league_year_id)}).all()}


def pool_areas(conn, pool_org_id: int, age: Optional[int]) -> List[str]:
    """The home areas of the recruits in the pool, for a pick list."""
    rows = conn.execute(text("""
        SELECT DISTINCT p.area
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        JOIN simbbPlayers p ON p.id = c.playerID
        WHERE c.isActive = 1 AND cts.orgID = :o AND (:age IS NULL OR p.age = :age)
          AND p.area IS NOT NULL AND p.area <> ''
        ORDER BY p.area
    """), {"o": int(pool_org_id), "age": age}).all()
    return [r[0] for r in rows]


def annotate(conn, players: List[Dict[str, Any]], org_id: int, league_year_id: int) -> None:
    """Add ``recruiting`` and ``familiarity`` to every pool row, in place."""
    from services import familiarity
    from services.recruiting import (_TENDENCY_MULT, _cfg_float, _fuzz_interest_gauge,
                                     _get_recruiting_stage, get_recruiting_config)

    ids = [int(p["id"]) for p in players]
    if not ids:
        return
    params = {"o": int(org_id), "ly": int(league_year_id)}
    week = conn.execute(text(
        "SELECT current_week FROM recruiting_state WHERE league_year_id = :ly"), params).scalar() or 0
    config = get_recruiting_config(conn)
    star_config = {s: (_cfg_float(config, "star%d_base" % s, 20 * s),
                       _cfg_float(config, "star%d_decay" % s, s)) for s in range(1, 6)}

    board = {int(r[0]) for r in conn.execute(text(
        "SELECT player_id FROM recruiting_board WHERE org_id = :o AND league_year_id = :ly"), params).all()}
    passed = pass_ids(conn, org_id, league_year_id)
    mine = {int(r[0]): int(r[1]) for r in conn.execute(text(
        "SELECT player_id, SUM(points) FROM recruiting_investments "
        "WHERE org_id = :o AND league_year_id = :ly GROUP BY player_id"), params).all()}
    commits = {int(r[0]): {"org_id": int(r[1]), "org_abbrev": r[2], "week_committed": r[3],
                           "team_id": r[4]}
               for r in conn.execute(text("""
                   SELECT rc.player_id, rc.org_id, o.org_abbrev, rc.week_committed, t.id
                   FROM recruiting_commitments rc
                   JOIN organizations o ON o.id = rc.org_id
                   LEFT JOIN teams t ON t.orgID = rc.org_id AND t.team_level = 3
                   WHERE rc.league_year_id = :ly"""), params).all()}
    # Points before this week only: this week's stay hidden until it is resolved.
    by_player: Dict[int, List[tuple]] = {}
    for r in conn.execute(text("""
            SELECT ri.player_id, ri.org_id, t.id, SUM(ri.points)
            FROM recruiting_investments ri
            JOIN teams t ON t.orgID = ri.org_id AND t.team_level = 3
            WHERE ri.league_year_id = :ly AND ri.week < :week
            GROUP BY ri.player_id, ri.org_id, t.id"""), {**params, "week": week}).all():
        by_player.setdefault(int(r[0]), []).append((int(r[1]), int(r[2]), int(r[3])))

    tendencies: Dict[int, str] = {}
    own: Dict[int, Dict[str, float]] = {}
    fam_on = familiarity.is_installed(conn)
    for chunk in _chunks(ids):
        listed = ", ".join(str(i) for i in chunk)
        for pid, tendency in conn.execute(text(
                "SELECT id, signing_tendency FROM simbbPlayers WHERE id IN (%s)" % listed)).all():
            tendencies[int(pid)] = tendency or "Signs Normal"
    if fam_on:
        own, _last = familiarity._load_detail(conn, ids)
        settings = familiarity.load_settings(conn)

    for player in players:
        pid = int(player["id"])
        points = by_player.get(pid, [])
        total = sum(p for _, _, p in points)
        commit = commits.get(pid)
        if commit:
            status = "Signed to %s" % commit["org_abbrev"]
        else:
            base, decay = star_config.get(int(player.get("star_rating") or 1), star_config[1])
            threshold = max(base * _TENDENCY_MULT.get(tendencies.get(pid, "Signs Normal"), 1.0)
                            - week * decay, 0)
            status = _get_recruiting_stage(total, threshold)
        player["recruiting"] = {
            "status": status,
            "committed_to": commit,
            "interest_gauge": _fuzz_interest_gauge(total, org_id, pid),
            "competitor_team_ids": leading_competitors(points, org_id),
            "on_board": pid in board,
            "passed": pid in passed,
            "your_points": mine.get(pid, 0),
        }
        player["familiarity"] = familiarity_rows(own.get(pid, {}), settings) if fam_on else []


def apply(conn, players: List[Dict[str, Any]], org_id: int, league_year_id: int,
          args, sort: Optional[str], descending: bool) -> List[Dict[str, Any]]:
    """Annotate the pool, keep what the finder's filters allow and, for one
    of the finder's own sorts, order it. Scores stay on the rows: the caller
    strips them (strip_private) once it has cut its page."""
    annotate(conn, players, org_id, league_year_id)
    for player in players:
        player["recruiting"]["scouted"] = is_scouted(player)
    filters = parse_filters(args)
    kept = [p for p in players if keep(p, filters)]
    if sort in SORTS:
        kept.sort(key=lambda p: sort_value(p, sort, filters), reverse=descending)
    return kept


# ---------------------------------------------------------------------------
# Passing on a recruit
# ---------------------------------------------------------------------------

def add_pass(conn, org_id: int, league_year_id: int, player_id: int,
             created_by: Optional[str] = None) -> Dict[str, Any]:
    if not installed(conn):
        raise ValueError("Passing on recruits is not turned on for the league yet")
    exists = conn.execute(text(
        "SELECT 1 FROM recruiting_passes WHERE org_id = :o AND league_year_id = :ly AND player_id = :p"),
        {"o": int(org_id), "ly": int(league_year_id), "p": int(player_id)}).first()
    if not exists:
        conn.execute(text(
            "INSERT INTO recruiting_passes (org_id, league_year_id, player_id, created_by) "
            "VALUES (:o, :ly, :p, :by)"),
            {"o": int(org_id), "ly": int(league_year_id), "p": int(player_id),
             "by": (created_by or None)})
    return {"player_id": int(player_id), "passed": True}


def remove_pass(conn, org_id: int, league_year_id: int, player_id: int) -> Dict[str, Any]:
    if not installed(conn):
        raise ValueError("Passing on recruits is not turned on for the league yet")
    conn.execute(text(
        "DELETE FROM recruiting_passes WHERE org_id = :o AND league_year_id = :ly AND player_id = :p"),
        {"o": int(org_id), "ly": int(league_year_id), "p": int(player_id)})
    return {"player_id": int(player_id), "passed": False}


# ---------------------------------------------------------------------------
# Roster needs
# ---------------------------------------------------------------------------

def roster_needs(conn, org_id: int, league_year_id: int) -> Dict[str, Any]:
    """A program's roster by position and class, with who is in his last
    year, and how many recruits it has signed this cycle."""
    from services.roster_rules import _listed_positions
    rows = conn.execute(text("""
        SELECT c.playerID, c.current_year, c.years, c.isExtension, p.ptype
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        JOIN simbbPlayers p ON p.id = c.playerID
        WHERE c.isActive = 1 AND cts.orgID = :o AND c.current_level = :lvl
    """), {"o": int(org_id), "lvl": COLLEGE_LEVEL}).mappings().all()
    listed = _listed_positions(conn, [int(r["playerID"]) for r in rows])
    roster = [{
        "position": listed.get(int(r["playerID"])) or ("P" if r["ptype"] == "Pitcher" else ""),
        "class": class_of(r["current_year"], bool(r["isExtension"])),
        "leaving": int(r["current_year"]) >= int(r["years"]),
    } for r in rows]
    signed = conn.execute(text(
        "SELECT COUNT(*) FROM recruiting_commitments WHERE org_id = :o AND league_year_id = :ly"),
        {"o": int(org_id), "ly": int(league_year_id)}).scalar() or 0
    return {"org_id": int(org_id), "players": len(roster),
            "leaving": sum(1 for r in roster if r["leaving"]),
            "signed": int(signed), "pass_installed": installed(conn),
            "positions": needs_table(roster)}
