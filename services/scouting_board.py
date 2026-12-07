# services/scouting_board.py
"""
The pro scouting board: every professional player (levels 4 to 9) as one
club's scouts see him, with his season line and contract, plus that club's
watchlist and a league context built from the same view.

Sorting is by what the viewing club is SHOWN, never by the true value: a
club that has not scouted a player sorts him by its scouts' estimate. To do
that the whole matching set is built through the shared visibility system
(the one rosters and trades use), sorted, and then cut into a page.

The built set is kept for a short time per club and filter, and dropped the
moment that club scouts anyone, so paging and re-sorting do not rebuild it.

All public functions take a SQLAlchemy Core `conn`; the caller manages
commit / rollback.
"""

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from services.org_constants import MLB_ORG_MIN, MLB_ORG_MAX

log = logging.getLogger("app")

PRO_LEVELS = (4, 5, 6, 7, 8, 9)
BOARD_MAX_PER_PAGE = 100
BOARD_STATUSES = ("watchlist", "scouted", "unscouted")

# Potential grades, worst to best; "?" and anything else has no rank.
GRADE_LADDER = ["N", "F", "D-", "D", "D+", "C-", "C", "C+", "B-", "B", "B+", "A-", "A", "A+"]
_GRADE_RANK = {grade: index for index, grade in enumerate(GRADE_LADDER)}

_PLAIN_SORTS = ("name", "age", "level", "club", "ovr", "salary", "years")
BATTING_STATS = ("g", "pa", "avg", "obp", "slg", "ops", "hr", "rbi", "sb", "bb", "so")
PITCHING_STATS = ("g", "gs", "ip", "w", "sv", "era", "whip", "k9", "bb9", "hr9")
# Lower is better for these: best-first means ascending.
_LOWER_IS_BETTER = {"era", "whip", "bb9", "hr9"}


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def shown_number(value) -> Optional[float]:
    """A rating as a number for ordering: a 20-80 figure as it is, a letter
    grade by its place on the ladder (on the same 20-80 span), and nothing
    for a hidden or unknown value."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text_value = str(value).strip()
    if text_value in _GRADE_RANK:
        return 15.0 + 5.0 * _GRADE_RANK[text_value]
    try:
        return float(text_value)
    except ValueError:
        return None


def sort_value(player: Dict[str, Any], key: str):
    """What a player is ordered by for a sort key. Ratings and potentials
    come from what the viewing club is shown. None sinks to the bottom."""
    if key == "name":
        bio = player.get("bio") or {}
        return f"{bio.get('lastname') or ''} {bio.get('firstname') or ''}".strip().lower() or None
    if key == "age":
        return (player.get("bio") or {}).get("age")
    if key == "level":
        return player.get("level")
    if key == "club":
        return (player.get("org_abbrev") or "").lower() or None
    if key == "ovr":
        return shown_number(player.get("displayovr"))
    if key == "salary":
        return (player.get("contract") or {}).get("salary")
    if key == "years":
        return (player.get("contract") or {}).get("years_remaining")
    if key.startswith("bat:"):
        return (player.get("batting") or {}).get(key[4:])
    if key.startswith("pit:"):
        return (player.get("pitching") or {}).get(key[4:])
    if key.endswith("_pot"):
        return shown_number((player.get("potentials") or {}).get(key))
    return shown_number((player.get("ratings") or {}).get(key))


def valid_sort(key: str) -> bool:
    if key in _PLAIN_SORTS:
        return True
    if key.startswith("bat:"):
        return key[4:] in BATTING_STATS
    if key.startswith("pit:"):
        return key[4:] in PITCHING_STATS
    # A rating or potential: letters, digits and underscores only.
    return (key.endswith(("_display", "_pot", "_rating", "_ovr"))
            and key.replace("_", "").isalnum())


def default_descending(key: str) -> bool:
    """Best first unless asked: names, clubs and ages read low to high, and
    so do the pitching rates where lower is better."""
    if key in ("name", "club", "age"):
        return False
    if key.startswith("pit:") and key[4:] in _LOWER_IS_BETTER:
        return False
    return True


def sort_board(players: List[Dict[str, Any]], key: str,
               direction: Optional[str] = None) -> List[Dict[str, Any]]:
    """Order players by a key. A player with no value for it goes last
    whichever way the rest run; ties fall back to name, then id."""
    descending = (direction == "desc") if direction in ("asc", "desc") else default_descending(key)
    have, lack = [], []
    for player in players:
        value = sort_value(player, key)
        (lack if value is None else have).append((value, player))

    def tie(item):
        return (sort_value(item[1], "name") or "", item[1].get("player_id") or 0)

    have.sort(key=tie)
    have.sort(key=lambda item: item[0], reverse=descending)
    lack.sort(key=tie)
    return [player for _value, player in have + lack]


def filter_board(players: List[Dict[str, Any]], *, search: str = None, position: str = None,
                 min_age: int = None, max_age: int = None, status: str = None,
                 watchlist: Optional[set] = None) -> List[Dict[str, Any]]:
    """The filters applied after the set is built, so one built set serves
    every search and filter of it."""
    needle = (search or "").strip().lower()
    watch = watchlist or set()
    out = []
    for player in players:
        bio = player.get("bio") or {}
        if needle and needle not in f"{bio.get('firstname') or ''} {bio.get('lastname') or ''}".lower():
            continue
        if position and (player.get("listed_position") or "") != position:
            continue
        age = bio.get("age")
        if min_age is not None and (age is None or age < min_age):
            continue
        if max_age is not None and (age is None or age > max_age):
            continue
        scouted = player.get("scouted") or {}
        if status == "watchlist" and player.get("player_id") not in watch:
            continue
        if status == "scouted" and not (scouted.get("ratings") or scouted.get("potentials")):
            continue
        if status == "unscouted" and (scouted.get("ratings") or scouted.get("potentials")):
            continue
        out.append(player)
    return out


def batting_line(row: Dict[str, Any]) -> Dict[str, Any]:
    """A season batting line from summed counting stats."""
    ab = float(row.get("at_bats") or 0)
    hits = float(row.get("hits") or 0)
    walks = float(row.get("walks") or 0)
    hbp = float(row.get("hbp") or 0)
    sf = float(row.get("sacrifice_flies") or 0)
    doubles = float(row.get("doubles_hit") or 0)
    triples = float(row.get("triples") or 0)
    homers = float(row.get("home_runs") or 0)
    total_bases = hits + doubles + 2 * triples + 3 * homers
    on_base_den = ab + walks + hbp + sf
    avg = hits / ab if ab else None
    obp = (hits + walks + hbp) / on_base_den if on_base_den else None
    slg = total_bases / ab if ab else None
    return {
        "g": int(row.get("games") or 0), "pa": int(row.get("plate_appearances") or 0),
        "avg": round(avg, 3) if avg is not None else None,
        "obp": round(obp, 3) if obp is not None else None,
        "slg": round(slg, 3) if slg is not None else None,
        "ops": round(obp + slg, 3) if obp is not None and slg is not None else None,
        "hr": int(homers), "rbi": int(row.get("rbi") or 0),
        "sb": int(row.get("stolen_bases") or 0),
        "bb": int(walks), "so": int(row.get("strikeouts") or 0),
    }


def pitching_line(row: Dict[str, Any]) -> Dict[str, Any]:
    """A season pitching line from summed counting stats."""
    outs = float(row.get("innings_pitched_outs") or 0)
    innings = outs / 3.0

    def per_nine(count):
        return round(float(count or 0) * 9.0 / innings, 2) if innings else None

    whip = ((float(row.get("walks") or 0) + float(row.get("hits_allowed") or 0)) / innings
            if innings else None)
    return {
        "g": int(row.get("games") or 0), "gs": int(row.get("games_started") or 0),
        # Innings as baseball writes them: 6.2 is six and two thirds.
        "ip": round(int(outs // 3) + (outs % 3) / 10.0, 1),
        "w": int(row.get("wins") or 0), "sv": int(row.get("saves") or 0),
        "era": per_nine(row.get("earned_runs")),
        "whip": round(whip, 2) if whip is not None else None,
        "k9": per_nine(row.get("strikeouts")), "bb9": per_nine(row.get("walks")),
        "hr9": per_nine(row.get("home_runs_allowed")),
    }


CONTEXT_RATINGS = {
    "Position": ("contact_display", "power_display", "eye_display", "discipline_display",
                 "speed_display", "fieldreact_display", "throwpower_display"),
    "Pitcher": ("pthrowpower_display", "pgencontrol_display", "pendurance_display",
                "psequencing_display"),
}


def _mean(values: List[float], digits: int = 1) -> Optional[float]:
    return round(sum(values) / len(values), digits) if values else None


def summarize_context(players: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """What a typical player at each position looks like, from one club's
    view of a level: how many there are, their age, the overall and key
    ratings as that club's scouts show them, and their combined season line.
    Estimates err both ways, so their average sits close to the truth while
    no one player's true rating is given away."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for player in players:
        position = player.get("listed_position") or (
            "P" if (player.get("bio") or {}).get("ptype") == "Pitcher" else "?")
        groups.setdefault(position, []).append(player)

    out = []
    for position, members in groups.items():
        pitchers = sum(1 for m in members if (m.get("bio") or {}).get("ptype") == "Pitcher")
        ptype = "Pitcher" if pitchers * 2 > len(members) else "Position"
        ages = [float(m["bio"]["age"]) for m in members if (m.get("bio") or {}).get("age") is not None]
        overall = [v for v in (shown_number(m.get("displayovr")) for m in members) if v is not None]
        ratings = {}
        for key in CONTEXT_RATINGS[ptype]:
            values = [v for v in (shown_number((m.get("ratings") or {}).get(key)) for m in members)
                      if v is not None]
            ratings[key] = _mean(values)
        row = {
            "position": position, "ptype": ptype, "players": len(members),
            "avg_age": _mean(ages), "avg_ovr": _mean(overall), "ratings": ratings,
            "batting": None, "pitching": None,
        }
        totals: Dict[str, float] = {}
        source = "pitching_raw" if ptype == "Pitcher" else "batting_raw"
        counted = 0
        for member in members:
            raw = member.get(source)
            if not raw:
                continue
            counted += 1
            for stat, value in raw.items():
                totals[stat] = totals.get(stat, 0.0) + float(value or 0)
        if counted:
            line = pitching_line(totals) if ptype == "Pitcher" else batting_line(totals)
            line["players"] = counted
            row["pitching" if ptype == "Pitcher" else "batting"] = line
        out.append(row)
    order = ["C", "1B", "2B", "3B", "SS", "LF", "CF", "RF", "DH", "SP", "RP", "P"]
    out.sort(key=lambda r: (order.index(r["position"]) if r["position"] in order else len(order),
                            r["position"]))
    return out


# ---------------------------------------------------------------------------
# Watchlist
# ---------------------------------------------------------------------------

def watchlist_installed(conn) -> bool:
    """True once migrations/season2_scouting_watchlist.sql has been applied."""
    return conn.execute(text("""
        SELECT COUNT(*) FROM information_schema.tables
        WHERE table_schema = DATABASE() AND table_name = 'scouting_watchlist'
    """)).scalar() == 1


def get_watchlist_ids(conn, org_id: int) -> List[int]:
    """The players a club is watching; empty before the table exists."""
    if not watchlist_installed(conn):
        return []
    return [int(r[0]) for r in conn.execute(text(
        "SELECT player_id FROM scouting_watchlist WHERE org_id = :org ORDER BY player_id"
    ), {"org": int(org_id)}).all()]


def set_watchlist(conn, org_id: int, player_id: int, on: bool) -> Dict[str, Any]:
    """Put a player on a club's watchlist, or take him off. Either way,
    doing it twice changes nothing."""
    if not watchlist_installed(conn):
        raise ValueError("Watchlists are not installed on this league yet")
    if on:
        exists = conn.execute(text("SELECT 1 FROM simbbPlayers WHERE id = :pid"),
                              {"pid": int(player_id)}).first()
        if not exists:
            raise ValueError("Player not found")
        conn.execute(text(
            "INSERT IGNORE INTO scouting_watchlist (org_id, player_id) VALUES (:org, :pid)"
        ), {"org": int(org_id), "pid": int(player_id)})
    else:
        conn.execute(text(
            "DELETE FROM scouting_watchlist WHERE org_id = :org AND player_id = :pid"
        ), {"org": int(org_id), "pid": int(player_id)})
    return {"org_id": int(org_id), "player_id": int(player_id), "watching": bool(on)}


# ---------------------------------------------------------------------------
# Building the set
# ---------------------------------------------------------------------------

_CACHE_SECONDS = 120
_CACHE_MAX = 24
_cache: Dict[Tuple, Tuple[float, List[Dict[str, Any]]]] = {}


def _last_scouting_action(conn, org_id: int) -> int:
    """Changes whenever the club scouts anyone: the built set is then stale."""
    return int(conn.execute(text(
        "SELECT COALESCE(MAX(id), 0) FROM scouting_actions WHERE org_id = :org"
    ), {"org": int(org_id)}).scalar() or 0)


def _season_lines(conn, table: str, columns: List[str], stats_league_year_id: int,
                  player_ids: List[int]) -> Dict[int, Dict[str, float]]:
    """Each player's counting stats for a season, summed over his teams."""
    if not player_ids or not stats_league_year_id:
        return {}
    sums = ", ".join(f"SUM({c}) AS {c}" for c in columns)
    out: Dict[int, Dict[str, float]] = {}
    for start in range(0, len(player_ids), 2000):
        ids = ", ".join(str(int(p)) for p in player_ids[start:start + 2000])
        for r in conn.execute(text(f"""
            SELECT player_id, {sums} FROM {table}
            WHERE league_year_id = :ly AND player_id IN ({ids})
            GROUP BY player_id
        """), {"ly": int(stats_league_year_id)}).mappings().all():
            out[int(r["player_id"])] = {c: float(r[c] or 0) for c in columns}
    return out


_BATTING_COLUMNS = ["games", "plate_appearances", "at_bats", "hits", "doubles_hit", "triples",
                    "home_runs", "rbi", "walks", "strikeouts", "stolen_bases", "hbp",
                    "sacrifice_flies"]
_PITCHING_COLUMNS = ["games", "games_started", "wins", "saves", "innings_pitched_outs",
                     "hits_allowed", "earned_runs", "walks", "strikeouts", "home_runs_allowed"]


def build_board(conn, viewing_org_id: int, *, level: int = None, org_id: int = None,
                ptype: str = None, stats_league_year_id: int = None,
                player_ids: List[int] = None) -> List[Dict[str, Any]]:
    """Every pro player matching the level, club and type (or just the
    players named), as the viewing club's scouts see him, with his contract
    and season line. Uncached."""
    where = ["c.isActive = 1", "c.isFinished = 0", "cts.orgID BETWEEN :org_min AND :org_max",
             "c.current_level BETWEEN 4 AND 9"]
    params: Dict[str, Any] = {"org_min": MLB_ORG_MIN, "org_max": MLB_ORG_MAX}
    if level:
        where.append("c.current_level = :level")
        params["level"] = int(level)
    if org_id:
        where.append("cts.orgID = :club")
        params["club"] = int(org_id)
    if ptype:
        where.append("p.ptype = :ptype")
        params["ptype"] = ptype
    if player_ids is not None:
        if not player_ids:
            return []
        where.append(f"p.id IN ({', '.join(str(int(i)) for i in player_ids)})")

    rows = conn.execute(text(f"""
        SELECT p.*, c.current_level AS contract_level, c.years AS contract_years,
               c.current_year AS contract_year, c.onIR AS contract_on_ir,
               cd.salary AS contract_salary, cts.salary_share AS contract_share,
               cts.orgID AS holder_org_id, o.org_abbrev AS holder_abbrev, t.id AS holder_team_id
        FROM simbbPlayers p
        JOIN contracts c ON c.playerID = p.id
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        JOIN organizations o ON o.id = cts.orgID
        LEFT JOIN teams t ON t.orgID = cts.orgID AND t.team_level = c.current_level
        WHERE {' AND '.join(where)}
    """), params).mappings().all()

    from services.player_display import load_display_context, build_player_display
    from services.attribute_visibility import get_visible_players_batch
    display_ctx = load_display_context(conn)

    extra: Dict[int, Dict[str, Any]] = {}
    displays = []
    for r in rows:
        m = dict(r)
        pid = int(m["id"])
        if pid in extra:
            continue  # one row per player, should he hold two live contracts
        level_now = int(m["contract_level"])
        years = int(m["contract_years"] or 0)
        year = int(m["contract_year"] or 0)
        salary = float(m["contract_salary"] or 0)
        share = float(m["contract_share"] if m["contract_share"] is not None else 1)
        extra[pid] = {
            "player_id": pid, "level": level_now,
            "org_id": int(m["holder_org_id"]), "org_abbrev": m["holder_abbrev"],
            "team_id": int(m["holder_team_id"]) if m["holder_team_id"] is not None else None,
            "on_ir": bool(m["contract_on_ir"]),
            "contract": {"salary": salary, "holder_salary": round(salary * share, 2),
                         "years_remaining": years - year + 1 if years and year else None},
        }
        m["current_level"] = level_now
        displays.append(build_player_display(m, display_ctx))

    # Fog of war for the viewing club. A failure here must fail the request:
    # the true ratings are never a fallback.
    visible = get_visible_players_batch(
        conn, displays, viewing_org_id,
        {pid: info["org_id"] for pid, info in extra.items()},
        {pid: info["level"] for pid, info in extra.items()},
        display_ctx["dist_by_level"], display_ctx["col_cats"], display_ctx["position_weights"],
    )

    ids = list(extra)
    positions: Dict[int, str] = {}
    if ids:
        from services.listed_position import POSITION_DISPLAY
        for start in range(0, len(ids), 2000):
            chunk = ", ".join(str(i) for i in ids[start:start + 2000])
            for pid, code in conn.execute(text(
                f"SELECT player_id, position_code FROM player_listed_position WHERE player_id IN ({chunk})"
            )).all():
                positions[int(pid)] = POSITION_DISPLAY.get(code, code)
    batting = _season_lines(conn, "player_batting_stats", _BATTING_COLUMNS, stats_league_year_id, ids)
    pitching = _season_lines(conn, "player_pitching_stats", _PITCHING_COLUMNS, stats_league_year_id, ids)

    out = []
    for player in visible:
        pid = int(player.get("id"))
        info = extra[pid]
        context = player.get("visibility_context") or {}
        is_pitcher = (player.get("bio") or {}).get("ptype") == "Pitcher"
        bat_raw, pit_raw = batting.get(pid), pitching.get(pid)
        player.update(info)
        player["listed_position"] = positions.get(pid)
        player["scouted"] = {"ratings": bool(context.get("attributes_precise")),
                             "potentials": bool(context.get("potentials_precise"))}
        # A position player's line is his batting, a pitcher's his pitching.
        player["batting"] = batting_line(bat_raw) if bat_raw and not is_pitcher else None
        player["pitching"] = pitching_line(pit_raw) if pit_raw and is_pitcher else None
        player["batting_raw"] = bat_raw if not is_pitcher else None
        player["pitching_raw"] = pit_raw if is_pitcher else None
        out.append(player)
    return out


def _cached_board(conn, viewing_org_id: int, level, org_id, ptype,
                  stats_league_year_id) -> List[Dict[str, Any]]:
    key = (int(viewing_org_id), level, org_id, ptype, stats_league_year_id,
           _last_scouting_action(conn, viewing_org_id))
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < _CACHE_SECONDS:
        return hit[1]
    board = build_board(conn, viewing_org_id, level=level, org_id=org_id, ptype=ptype,
                        stats_league_year_id=stats_league_year_id)
    for stale in [k for k, (at, _b) in _cache.items() if now - at >= _CACHE_SECONDS]:
        _cache.pop(stale, None)
    while len(_cache) >= _CACHE_MAX:
        _cache.pop(min(_cache, key=lambda k: _cache[k][0]), None)
    _cache[key] = (now, board)
    return board


def _public(player: Dict[str, Any], watch: set) -> Dict[str, Any]:
    row = {k: v for k, v in player.items() if k not in ("batting_raw", "pitching_raw")}
    row["watching"] = player.get("player_id") in watch
    return row


def _clean(level, org_id, ptype, sort, direction, status):
    if level is not None and int(level) not in PRO_LEVELS:
        raise ValueError("level must be between 4 and 9")
    if ptype not in (None, "", "Pitcher", "Position"):
        raise ValueError("ptype must be 'Pitcher' or 'Position'")
    if not valid_sort(sort):
        raise ValueError(f"Cannot sort by '{sort}'")
    if direction not in (None, "", "asc", "desc"):
        raise ValueError("direction must be 'asc' or 'desc'")
    if status not in (None, "") and status not in BOARD_STATUSES:
        raise ValueError(f"status must be one of {', '.join(BOARD_STATUSES)}")


def get_pro_board(conn, viewing_org_id: int, *, page: int = 1, per_page: int = 50,
                  level: int = None, org_id: int = None, ptype: str = None,
                  position: str = None, min_age: int = None, max_age: int = None,
                  search: str = None, status: str = None, sort: str = "ovr",
                  direction: str = None, stats_league_year_id: int = None) -> Dict[str, Any]:
    """One page of the pro scouting board for a club."""
    _clean(level, org_id, ptype, sort, direction, status)
    page = max(1, int(page or 1))
    per_page = max(1, min(int(per_page or 50), BOARD_MAX_PER_PAGE))
    board = _cached_board(conn, viewing_org_id, level or None, org_id or None, ptype or None,
                          stats_league_year_id or None)
    watch = set(get_watchlist_ids(conn, viewing_org_id))
    matching = filter_board(board, search=search, position=position or None, min_age=min_age,
                            max_age=max_age, status=status or None, watchlist=watch)
    ordered = sort_board(matching, sort, direction or None)
    start = (page - 1) * per_page
    level_counts = {str(r[0]): int(r[1]) for r in conn.execute(text("""
        SELECT c.current_level, COUNT(DISTINCT c.playerID)
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.isActive = 1 AND c.isFinished = 0
          AND cts.orgID BETWEEN :org_min AND :org_max AND c.current_level BETWEEN 4 AND 9
        GROUP BY c.current_level
    """), {"org_min": MLB_ORG_MIN, "org_max": MLB_ORG_MAX}).all()}
    return {
        "players": [_public(p, watch) for p in ordered[start:start + per_page]],
        "total": len(ordered), "page": page, "per_page": per_page,
        "pages": (len(ordered) + per_page - 1) // per_page,
        "level_counts": level_counts,
        "positions": sorted({p["listed_position"] for p in board if p.get("listed_position")}),
        "watchlist_installed": watchlist_installed(conn),
        "watchlist_count": len(watch),
    }


def get_board_players(conn, viewing_org_id: int, player_ids: List[int],
                      stats_league_year_id: int = None) -> List[Dict[str, Any]]:
    """The given pro players as the board shows them, in the order asked:
    for comparing a few side by side."""
    wanted = [int(p) for p in player_ids][:8]
    if not wanted:
        return []
    board = build_board(conn, viewing_org_id, player_ids=wanted,
                        stats_league_year_id=stats_league_year_id or None)
    by_id = {p["player_id"]: p for p in board}
    watch = set(get_watchlist_ids(conn, viewing_org_id))
    return [_public(by_id[p], watch) for p in wanted if p in by_id]


def get_league_context(conn, viewing_org_id: int, level: int,
                       stats_league_year_id: int = None) -> Dict[str, Any]:
    """What a typical player at each position of a level looks like."""
    if int(level) not in PRO_LEVELS:
        raise ValueError("level must be between 4 and 9")
    board = _cached_board(conn, viewing_org_id, int(level), None, None,
                          stats_league_year_id or None)
    ages = [float(p["bio"]["age"]) for p in board if (p.get("bio") or {}).get("age") is not None]
    return {
        "level": int(level), "players": len(board), "avg_age": _mean(ages),
        "stats_league_year_id": stats_league_year_id,
        "positions": summarize_context(board),
    }
