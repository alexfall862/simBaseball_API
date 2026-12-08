# services/stat_views.py
"""
What the interface's Statistics page reads beyond the leaderboards:

  - splits: batting and pitching by month or by opponent, from the per-game
    lines, as one row a month/opponent or as a list of players in one of them
  - a club's players against the league (percentiles and ranks)
  - how many plate appearances and innings qualify a player for a rate title
  - the best single games of a season
  - the public team rankings (Elo, RPI, expected record, power)

Everything is read-only and computed on the fly. The SQL is kept plain
(no MySQL-only functions) so tests can run it against SQLite.

Docs: docs/stats_views.md.  Tests: tests/test_stat_views.py.
"""

from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text as sa_text

# ---------------------------------------------------------------------------
# Months
# ---------------------------------------------------------------------------
# A season is twelve months of 4, 4 and 5 weeks; the interface shows the same
# (src/_utility/baseballSchedule.ts). Weeks past the twelfth month, the MLB
# postseason, are month 13.

MONTH_LENGTHS = [4, 4, 5] * 4
REGULAR_WEEKS = sum(MONTH_LENGTHS)
POSTSEASON_MONTH = len(MONTH_LENGTHS) + 1


def month_of_week(week: int) -> int:
    last = 0
    for index, length in enumerate(MONTH_LENGTHS):
        last += length
        if week <= last:
            return index + 1
    return POSTSEASON_MONTH


def month_weeks(month: int) -> Tuple[int, int]:
    """The first and last week of a month (the last is open-ended for 13)."""
    if month >= POSTSEASON_MONTH:
        return REGULAR_WEEKS + 1, 9999
    start = sum(MONTH_LENGTHS[: month - 1]) + 1
    return start, start + MONTH_LENGTHS[month - 1] - 1


def month_label(month: int) -> str:
    return "Postseason" if month >= POSTSEASON_MONTH else "Month %d" % month


def sum_weeks_into_months(rows) -> List[Tuple[int, Dict[str, int]]]:
    """
    Rows of sums by `week` added up into months, in order. Every other
    column of a row is a number to add.
    """
    months: Dict[int, Dict[str, int]] = {}
    for row in rows:
        data = dict(row)
        total = months.setdefault(month_of_week(int(data.pop("week"))), {})
        for key, value in data.items():
            total[key] = total.get(key, 0) + int(value or 0)
    return sorted(months.items())


# ---------------------------------------------------------------------------
# Lines: sums in, the sums and their rates out
# ---------------------------------------------------------------------------

def _n(row: Dict[str, Any], key: str) -> int:
    return int(row.get(key) or 0)


def _rate(value: float, digits: int = 3) -> str:
    """A rate the way the leaderboards serve it: "0.305", "1.012"."""
    return ("%." + str(digits) + "f") % value


BAT_SUMS = ("g", "ab", "r", "h", "d2", "d3", "hr", "rbi", "bb", "so", "sb", "cs", "hbp")
PIT_SUMS = ("g", "gs", "w", "l", "sv", "ipo", "ha", "ra", "er", "bb", "so", "hra")


def bat_line(row: Dict[str, Any]) -> Dict[str, Any]:
    ab, h, bb, hbp = _n(row, "ab"), _n(row, "h"), _n(row, "bb"), _n(row, "hbp")
    d2, d3, hr, so = _n(row, "d2"), _n(row, "d3"), _n(row, "hr"), _n(row, "so")
    pa = ab + bb + hbp
    tb = h + d2 + 2 * d3 + 3 * hr
    avg = h / ab if ab else 0.0
    obp = (h + bb + hbp) / pa if pa else 0.0
    slg = tb / ab if ab else 0.0
    return {
        "g": _n(row, "g"), "pa": pa, "ab": ab, "r": _n(row, "r"), "h": h,
        "2b": d2, "3b": d3, "hr": hr, "rbi": _n(row, "rbi"), "bb": bb, "so": so,
        "sb": _n(row, "sb"), "cs": _n(row, "cs"), "hbp": hbp, "tb": tb,
        "avg": _rate(avg), "obp": _rate(obp), "slg": _rate(slg), "ops": _rate(obp + slg),
        "iso": _rate(slg - avg),
        # Shares of plate appearances, as fractions like the leaderboards'.
        "bb_pct": _rate(bb / pa if pa else 0.0),
        "k_pct": _rate(so / pa if pa else 0.0),
    }


def pit_line(row: Dict[str, Any]) -> Dict[str, Any]:
    ipo, er, bb, so = _n(row, "ipo"), _n(row, "er"), _n(row, "bb"), _n(row, "so")
    ha, hra = _n(row, "ha"), _n(row, "hra")
    innings = ipo / 3.0
    return {
        "g": _n(row, "g"), "gs": _n(row, "gs"), "w": _n(row, "w"), "l": _n(row, "l"),
        "sv": _n(row, "sv"), "ip": "%d.%d" % (ipo // 3, ipo % 3), "ipo": ipo,
        "h": ha, "r": _n(row, "ra"), "er": er, "bb": bb, "so": so, "hr": hra,
        "era": "%.2f" % (er * 9.0 / innings if ipo else 0.0),
        "whip": "%.2f" % ((bb + ha) / innings if ipo else 0.0),
        "k9": "%.1f" % (so * 9.0 / innings if ipo else 0.0),
        "bb9": "%.1f" % (bb * 9.0 / innings if ipo else 0.0),
        "hr9": "%.1f" % (hra * 9.0 / innings if ipo else 0.0),
        "k_bb": "%.2f" % (so / bb if bb else float(so)),
    }


def add_sums(total: Dict[str, int], row: Dict[str, Any], keys) -> Dict[str, int]:
    for key in keys:
        total[key] = total.get(key, 0) + _n(row, key)
    return total


# ---------------------------------------------------------------------------
# Splits
# ---------------------------------------------------------------------------

SPLIT_KINDS = ("month", "opponent")
_GAME_TYPES = {"regular": "regular", "playoff": "playoff"}

_BAT_SELECT = """
    COUNT(DISTINCT gl.game_id) AS g,
    SUM(gl.at_bats) AS ab, SUM(gl.runs) AS r, SUM(gl.hits) AS h,
    SUM(gl.doubles_hit) AS d2, SUM(gl.triples) AS d3, SUM(gl.home_runs) AS hr,
    SUM(gl.rbi) AS rbi, SUM(gl.walks) AS bb, SUM(gl.strikeouts) AS so,
    SUM(gl.stolen_bases) AS sb, SUM(gl.caught_stealing) AS cs, SUM(gl.hbp) AS hbp
"""
_PIT_SELECT = """
    COUNT(DISTINCT gl.game_id) AS g,
    SUM(gl.games_started) AS gs, SUM(gl.win) AS w, SUM(gl.loss) AS l,
    SUM(gl.save_recorded) AS sv, SUM(gl.innings_pitched_outs) AS ipo,
    SUM(gl.hits_allowed) AS ha, SUM(gl.runs_allowed) AS ra,
    SUM(gl.earned_runs) AS er, SUM(gl.walks) AS bb, SUM(gl.strikeouts) AS so,
    SUM(gl.home_runs_allowed) AS hra
"""
_OPPONENT = "CASE WHEN g.home_team = gl.team_id THEN g.away_team ELSE g.home_team END"

# What a list of players in one month or against one opponent may be ordered by.
_BAT_ORDERS = {
    "ops": None, "avg": None, "obp": None, "slg": None,       # worked out after the query
    "pa": "SUM(gl.at_bats) + SUM(gl.walks) + SUM(gl.hbp)",
    "h": "SUM(gl.hits)", "hr": "SUM(gl.home_runs)", "rbi": "SUM(gl.rbi)",
    "r": "SUM(gl.runs)", "sb": "SUM(gl.stolen_bases)", "bb": "SUM(gl.walks)",
    "so": "SUM(gl.strikeouts)",
}
_PIT_ORDERS = {
    "era": None, "whip": None, "k9": None,
    "ip": "SUM(gl.innings_pitched_outs)", "so": "SUM(gl.strikeouts)",
    "w": "SUM(gl.win)", "sv": "SUM(gl.save_recorded)",
}
_LOWER_IS_BETTER = {"era", "whip"}


def _season_id(conn, league_year_id: int) -> int:
    from services.rankings import _resolve_season_id
    return _resolve_season_id(conn, league_year_id)


def _split_scope(conn, league_year_id, league_level, game_type, team_id):
    if game_type not in _GAME_TYPES:
        raise ValueError("stat_type must be 'regular' or 'playoff'")
    where = ["g.season = :sid", "g.league_level = :ll", "g.game_type = :gt",
             "gl.league_year_id = :lyid"]
    params = {"sid": _season_id(conn, league_year_id), "ll": league_level,
              "gt": game_type, "lyid": league_year_id}
    if team_id is not None:
        where.append("gl.team_id = :tid")
        params["tid"] = team_id
    return where, params


def _slice_filter(by: str, slice_value: Optional[int], where: List[str], params: Dict[str, Any]):
    if slice_value is None:
        return
    if by == "month":
        start, end = month_weeks(int(slice_value))
        where.append("g.season_week BETWEEN :w1 AND :w2")
        params["w1"], params["w2"] = start, end
    else:
        where.append("%s = :opp" % _OPPONENT)
        params["opp"] = int(slice_value)


def _splits(conn, kind: str, league_year_id: int, league_level: int, by: str,
            slice_value: Optional[int], team_id: Optional[int], game_type: str,
            minimum: float, sort: str, limit: int) -> Dict[str, Any]:
    if by not in SPLIT_KINDS:
        raise ValueError("by must be 'month' or 'opponent'")
    batting = kind == "batting"
    table = "game_batting_lines" if batting else "game_pitching_lines"
    select, sums, line = ((_BAT_SELECT, BAT_SUMS, bat_line) if batting
                          else (_PIT_SELECT, PIT_SUMS, pit_line))
    orders = _BAT_ORDERS if batting else _PIT_ORDERS
    if sort not in orders:
        raise ValueError("sort must be one of: %s" % ", ".join(sorted(orders)))

    where, params = _split_scope(conn, league_year_id, league_level, game_type, team_id)
    _slice_filter(by, slice_value, where, params)
    base = "FROM gamelist g JOIN %s gl ON gl.game_id = g.id" % table
    result: Dict[str, Any] = {
        "category": kind, "by": by, "slice": slice_value, "team_id": team_id,
        "stat_type": game_type, "league_level": league_level,
    }

    if slice_value is None:
        # One row for each month, or each opponent.
        if by == "month":
            rows = conn.execute(sa_text(
                "SELECT g.season_week AS week, %s %s WHERE %s GROUP BY g.season_week"
                % (select, base, " AND ".join(where))), params).mappings().all()
            months: Dict[int, Dict[str, int]] = {}
            for row in rows:
                add_sums(months.setdefault(month_of_week(int(row["week"])), {}), dict(row), sums)
            result["rows"] = [
                {"key": month, "label": month_label(month), **line(months[month])}
                for month in sorted(months)
            ]
        else:
            rows = conn.execute(sa_text(
                "SELECT %s AS opp_id, opp.team_abbrev AS opp_abbrev, %s %s "
                "JOIN teams opp ON opp.id = %s WHERE %s "
                "GROUP BY %s, opp.team_abbrev ORDER BY opp.team_abbrev"
                % (_OPPONENT, select, base, _OPPONENT, " AND ".join(where), _OPPONENT)),
                params).mappings().all()
            result["rows"] = [
                {"key": int(row["opp_id"]), "label": row["opp_abbrev"], **line(dict(row))}
                for row in rows
            ]
        return result

    # The players of one month, or against one opponent.
    limit = max(1, min(int(limit or 100), 500))
    order_sql = orders[sort]
    volume = ("SUM(gl.at_bats) + SUM(gl.walks) + SUM(gl.hbp)" if batting
              else "SUM(gl.innings_pitched_outs)")
    params["minimum"] = float(minimum) if batting else float(minimum) * 3.0
    sql = (
        "SELECT gl.player_id, gl.team_id, p.firstName AS first_name, p.lastName AS last_name, "
        "tm.team_abbrev AS team_abbrev, %s %s "
        "JOIN simbbPlayers p ON p.id = gl.player_id JOIN teams tm ON tm.id = gl.team_id "
        "WHERE %s GROUP BY gl.player_id, gl.team_id, p.firstName, p.lastName, tm.team_abbrev "
        "HAVING %s >= :minimum AND %s > 0"
        % (select, base, " AND ".join(where), volume, volume))
    if order_sql:
        sql += " ORDER BY %s DESC LIMIT %d" % (order_sql, limit)
    rows = conn.execute(sa_text(sql), params).mappings().all()
    players = [
        {"player_id": int(row["player_id"]), "team_id": int(row["team_id"]),
         "name": ("%s %s" % (row["first_name"] or "", row["last_name"] or "")).strip(),
         "team_abbrev": row["team_abbrev"], **line(dict(row))}
        for row in rows
    ]
    if not order_sql:
        # A rate: ordered here, where it has been worked out.
        players.sort(key=lambda entry: float(entry[sort]), reverse=sort not in _LOWER_IS_BETTER)
        players = players[:limit]
    result["rows"] = players
    result["sort"] = sort
    result["minimum"] = minimum
    return result


def batting_splits(conn, league_year_id: int, league_level: int, by: str = "month",
                   slice_value: Optional[int] = None, team_id: Optional[int] = None,
                   game_type: str = "regular", min_pa: float = 0, sort: str = "ops",
                   limit: int = 100) -> Dict[str, Any]:
    return _splits(conn, "batting", league_year_id, league_level, by, slice_value,
                   team_id, game_type, min_pa, sort, limit)


def pitching_splits(conn, league_year_id: int, league_level: int, by: str = "month",
                    slice_value: Optional[int] = None, team_id: Optional[int] = None,
                    game_type: str = "regular", min_ip: float = 0, sort: str = "era",
                    limit: int = 100) -> Dict[str, Any]:
    return _splits(conn, "pitching", league_year_id, league_level, by, slice_value,
                   team_id, game_type, min_ip, sort, limit)


# ---------------------------------------------------------------------------
# Who qualifies
# ---------------------------------------------------------------------------

PA_PER_TEAM_GAME = 3.1
IP_PER_TEAM_GAME = 1.0
# A fielder qualifies at a position he has played about half of his club's innings at.
INNINGS_PER_TEAM_GAME = 4.5
# The pool a club's players are measured against is wider than the title
# race: regulars and part-timers, starters and relievers.
POOL_PA_PER_TEAM_GAME = 1.5
POOL_IP_PER_TEAM_GAME = 0.3


def team_games(conn, league_year_id: int, league_level: int) -> float:
    """The average number of regular-season games a team at the level has played."""
    row = conn.execute(sa_text("""
        SELECT COUNT(*) AS games,
               COUNT(DISTINCT gr.home_team_id) AS homes
        FROM game_results gr
        WHERE gr.season = :sid AND gr.league_level = :ll
          AND gr.game_type = 'regular' AND gr.game_outcome <> 'CANCELLED'
    """), {"sid": _season_id(conn, league_year_id), "ll": league_level}).mappings().first()
    games, teams = int(row["games"] or 0), int(row["homes"] or 0)
    return (2.0 * games / teams) if teams else 0.0


def qualifying(conn, league_year_id: int, league_level: int) -> Dict[str, Any]:
    played = team_games(conn, league_year_id, league_level)
    return {
        "team_games": round(played, 1),
        "min_pa": int(round(PA_PER_TEAM_GAME * played)),
        "min_ip": int(round(IP_PER_TEAM_GAME * played)),
        "min_inn": int(round(INNINGS_PER_TEAM_GAME * played)),
    }


# ---------------------------------------------------------------------------
# A club against the league
# ---------------------------------------------------------------------------

# (key, lower is better)
CLUB_BATTING_STATS = (("avg", False), ("obp", False), ("slg", False), ("ops", False),
                      ("iso", False), ("hr", False), ("rbi", False), ("r", False),
                      ("sb", False), ("bb_pct", False), ("k_pct", True))
CLUB_PITCHING_STATS = (("era", True), ("whip", True), ("k9", False), ("bb9", True),
                       ("hr9", True), ("k_bb", False), ("so", False), ("w", False),
                       ("sv", False), ("ipo", False))

_SEASON_TABLES = {
    "regular": ("player_batting_stats", "player_pitching_stats"),
    "playoff": ("player_batting_stats_playoff", "player_pitching_stats_playoff"),
}


def percentile(pool: List[float], value: float, lower_is_better: bool = False) -> float:
    """The share of the pool a value is at least as good as, 0-100."""
    if not pool:
        return 0.0
    if lower_is_better:
        beaten = sum(1 for other in pool if other >= value)
    else:
        beaten = sum(1 for other in pool if other <= value)
    return round(100.0 * beaten / len(pool), 1)


def rank_in(pool: List[float], value: float, lower_is_better: bool = False) -> int:
    """1 for the best: one more than the number of pool values that are better."""
    if lower_is_better:
        return 1 + sum(1 for other in pool if other < value)
    return 1 + sum(1 for other in pool if other > value)


def measure(players: List[Dict[str, Any]], stats, volume_key: str, pool_minimum: float,
            team_id: int) -> Dict[str, Any]:
    """
    A club's players against a pool. `players` are every player's line at the
    level, each with `team_id`; the pool is those with at least `pool_minimum`
    of `volume_key` (plate appearances, or outs).
    """
    pool = [entry for entry in players if float(entry[volume_key]) >= pool_minimum
            and float(entry[volume_key]) > 0]
    values = {key: [float(entry[key]) for entry in pool] for key, _ in stats}
    club = []
    for entry in players:
        if entry["team_id"] != team_id or float(entry[volume_key]) <= 0:
            continue
        club.append({
            **entry,
            "in_pool": float(entry[volume_key]) >= pool_minimum,
            "percentiles": {key: percentile(values[key], float(entry[key]), lower)
                            for key, lower in stats},
            "ranks": {key: rank_in(values[key], float(entry[key]), lower)
                      for key, lower in stats},
        })
    club.sort(key=lambda entry: float(entry[volume_key]), reverse=True)
    return {"pool": len(pool), "players": club}


def season_lines(conn, league_year_id: int, league_level: int, category: str,
                 stat_type: str = "regular") -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Every player's season line at a level, and the level's line as a whole."""
    if category not in ("batting", "pitching"):
        raise ValueError("category must be 'batting' or 'pitching'")
    if stat_type not in _SEASON_TABLES:
        raise ValueError("stat_type must be 'regular' or 'playoff'")
    bat_table, pit_table = _SEASON_TABLES[stat_type]
    params = {"lyid": league_year_id, "ll": league_level}
    if category == "batting":
        rows = conn.execute(sa_text("""
            SELECT s.player_id, s.team_id, p.firstName AS first_name, p.lastName AS last_name,
                   tm.team_abbrev AS team_abbrev,
                   s.games AS g, s.at_bats AS ab, s.runs AS r, s.hits AS h,
                   s.doubles_hit AS d2, s.triples AS d3, s.home_runs AS hr, s.rbi AS rbi,
                   s.walks AS bb, s.strikeouts AS so, s.stolen_bases AS sb,
                   s.caught_stealing AS cs, s.hbp AS hbp
            FROM %s s
            JOIN teams tm ON tm.id = s.team_id
            JOIN simbbPlayers p ON p.id = s.player_id
            WHERE s.league_year_id = :lyid AND tm.team_level = :ll
        """ % bat_table), params).mappings().all()
        line, sums = bat_line, BAT_SUMS
    else:
        rows = conn.execute(sa_text("""
            SELECT s.player_id, s.team_id, p.firstName AS first_name, p.lastName AS last_name,
                   tm.team_abbrev AS team_abbrev,
                   s.games AS g, s.games_started AS gs, s.wins AS w, s.losses AS l,
                   s.saves AS sv, s.innings_pitched_outs AS ipo, s.hits_allowed AS ha,
                   s.runs_allowed AS ra, s.earned_runs AS er, s.walks AS bb,
                   s.strikeouts AS so, s.home_runs_allowed AS hra
            FROM %s s
            JOIN teams tm ON tm.id = s.team_id
            JOIN simbbPlayers p ON p.id = s.player_id
            WHERE s.league_year_id = :lyid AND tm.team_level = :ll
        """ % pit_table), params).mappings().all()
        line, sums = pit_line, PIT_SUMS

    players = []
    league: Dict[str, int] = {}
    for row in rows:
        data = dict(row)
        add_sums(league, data, sums)
        players.append({
            "player_id": int(data["player_id"]), "team_id": int(data["team_id"]),
            "name": ("%s %s" % (data["first_name"] or "", data["last_name"] or "")).strip(),
            "team_abbrev": data["team_abbrev"],
            **line(data),
        })
    league.pop("g", None)
    return players, line(league)


def club_against_league(conn, league_year_id: int, league_level: int, team_id: int,
                        category: str = "batting", stat_type: str = "regular") -> Dict[str, Any]:
    players, league = season_lines(conn, league_year_id, league_level, category, stat_type)
    played = team_games(conn, league_year_id, league_level) if stat_type == "regular" else 0.0
    if category == "batting":
        stats, volume = CLUB_BATTING_STATS, "pa"
        pool_minimum = POOL_PA_PER_TEAM_GAME * played
        shown_minimum = int(round(pool_minimum))
    else:
        stats, volume = CLUB_PITCHING_STATS, "ipo"
        pool_minimum = POOL_IP_PER_TEAM_GAME * played * 3.0     # outs
        shown_minimum = int(round(POOL_IP_PER_TEAM_GAME * played))
    measured = measure(players, stats, volume, pool_minimum, team_id)
    return {
        "category": category, "team_id": team_id, "league_level": league_level,
        "stat_type": stat_type, "team_games": round(played, 1),
        "pool_minimum": shown_minimum,
        "stats": [{"key": key, "lower_is_better": lower} for key, lower in stats],
        "league": league,
        **measured,
    }


# ---------------------------------------------------------------------------
# League leaders
# ---------------------------------------------------------------------------

# (key, label, a rate that needs a qualifying minimum, lower is better)
LEADER_BATTING = (
    ("avg", "Batting average", True, False), ("hr", "Home runs", False, False),
    ("rbi", "Runs batted in", False, False), ("ops", "OPS", True, False),
    ("h", "Hits", False, False), ("r", "Runs", False, False),
    ("sb", "Stolen bases", False, False), ("obp", "On-base percentage", True, False),
)
LEADER_PITCHING = (
    ("era", "Earned run average", True, True), ("w", "Wins", False, False),
    ("so", "Strikeouts", False, False), ("sv", "Saves", False, False),
    ("whip", "WHIP", True, True), ("k9", "Strikeouts per nine", True, False),
)


def top_of(players: List[Dict[str, Any]], key: str, lower: bool, volume_key: str,
           minimum: float, limit: int) -> List[Dict[str, Any]]:
    """The leaders in one stat among players with enough playing time."""
    pool = [entry for entry in players
            if float(entry[volume_key]) >= minimum and float(entry[volume_key]) > 0]
    pool.sort(key=lambda entry: (float(entry[key]) if lower else -float(entry[key]),
                                 -float(entry[volume_key])))
    return [{"player_id": entry["player_id"], "name": entry["name"],
             "team_id": entry["team_id"], "team_abbrev": entry["team_abbrev"],
             "value": entry[key]} for entry in pool[:limit]]


def league_leaders(conn, league_year_id: int, league_level: int,
                   stat_type: str = "regular", limit: int = 5) -> Dict[str, Any]:
    """The top few in each headline stat, in one answer."""
    limit = max(1, min(int(limit or 5), 25))
    minimums = (qualifying(conn, league_year_id, league_level) if stat_type == "regular"
                else {"team_games": 0, "min_pa": 0, "min_ip": 0, "min_inn": 0})
    batters, _ = season_lines(conn, league_year_id, league_level, "batting", stat_type)
    pitchers, _ = season_lines(conn, league_year_id, league_level, "pitching", stat_type)
    categories = []
    for key, label, rate, lower in LEADER_BATTING:
        categories.append({
            "key": key, "label": label, "category": "batting", "qualified": rate,
            "rows": top_of(batters, key, lower, "pa", minimums["min_pa"] if rate else 0, limit)})
    for key, label, rate, lower in LEADER_PITCHING:
        categories.append({
            "key": key, "label": label, "category": "pitching", "qualified": rate,
            "rows": top_of(pitchers, key, lower, "ipo",
                           minimums["min_ip"] * 3 if rate else 0, limit)})
    return {"league_level": league_level, "stat_type": stat_type,
            "qualifying": minimums, "categories": categories}


# ---------------------------------------------------------------------------
# The best single games
# ---------------------------------------------------------------------------

# (key, label, table, the value's SQL)
_HIGHS = (
    ("hits", "Hits", "game_batting_lines", "gl.hits"),
    ("home_runs", "Home runs", "game_batting_lines", "gl.home_runs"),
    ("rbi", "Runs batted in", "game_batting_lines", "gl.rbi"),
    ("total_bases", "Total bases", "game_batting_lines",
     "gl.hits + gl.doubles_hit + 2 * gl.triples + 3 * gl.home_runs"),
    ("stolen_bases", "Stolen bases", "game_batting_lines", "gl.stolen_bases"),
    ("strikeouts", "Strikeouts", "game_pitching_lines", "gl.strikeouts"),
)


def game_highs(conn, league_year_id: int, league_level: int, team_id: Optional[int] = None,
               game_type: str = "regular", limit: int = 5) -> Dict[str, Any]:
    """The best single-game totals of a season at a level, and the highest-scoring teams."""
    limit = max(1, min(int(limit or 5), 25))
    where, params = _split_scope(conn, league_year_id, league_level, game_type, team_id)
    categories = []
    for key, label, table, value in _HIGHS:
        rows = conn.execute(sa_text(
            "SELECT gl.player_id, gl.team_id, gl.game_id, g.season_week AS week, "
            "g.season_subweek AS subweek, p.firstName AS first_name, p.lastName AS last_name, "
            "tm.team_abbrev AS team_abbrev, opp.team_abbrev AS opp_abbrev, %s AS value "
            "FROM gamelist g JOIN %s gl ON gl.game_id = g.id "
            "JOIN simbbPlayers p ON p.id = gl.player_id JOIN teams tm ON tm.id = gl.team_id "
            "JOIN teams opp ON opp.id = %s "
            "WHERE %s AND %s > 0 ORDER BY value DESC, g.season_week, gl.game_id LIMIT %d"
            % (value, table, _OPPONENT, " AND ".join(where), value, limit)),
            params).mappings().all()
        categories.append({"key": key, "label": label, "rows": [{
            "player_id": int(row["player_id"]), "team_id": int(row["team_id"]),
            "name": ("%s %s" % (row["first_name"] or "", row["last_name"] or "")).strip(),
            "team_abbrev": row["team_abbrev"], "opp_abbrev": row["opp_abbrev"],
            "game_id": int(row["game_id"]), "week": int(row["week"]),
            "subweek": row["subweek"], "value": int(row["value"] or 0),
        } for row in rows]})

    # Most runs by a team in a game.
    team_where = ["gr.season = :sid", "gr.league_level = :ll", "gr.game_type = :gt",
                  "gr.game_outcome <> 'CANCELLED'"]
    side = (
        "SELECT gr.game_id, gr.season_week AS week, gr.season_subweek AS subweek, "
        "gr.{mine}_team_id AS team_id, gr.{theirs}_team_id AS opp_id, "
        "gr.{mine}_score AS value, gr.{theirs}_score AS against "
        "FROM game_results gr WHERE %s" % " AND ".join(team_where))
    team_filter = "WHERE x.team_id = :tid" if team_id is not None else ""
    rows = conn.execute(sa_text(
        "SELECT x.game_id, x.week, x.subweek, x.team_id, x.value, x.against, "
        "tm.team_abbrev AS team_abbrev, opp.team_abbrev AS opp_abbrev "
        "FROM (%s UNION ALL %s) x JOIN teams tm ON tm.id = x.team_id "
        "JOIN teams opp ON opp.id = x.opp_id %s "
        "ORDER BY x.value DESC, x.week, x.game_id LIMIT %d"
        % (side.format(mine="home", theirs="away"), side.format(mine="away", theirs="home"),
           team_filter, limit)), params).mappings().all()
    categories.append({"key": "team_runs", "label": "Runs by a team", "rows": [{
        "player_id": None, "team_id": int(row["team_id"]), "name": row["team_abbrev"],
        "team_abbrev": row["team_abbrev"], "opp_abbrev": row["opp_abbrev"],
        "game_id": int(row["game_id"]), "week": int(row["week"]), "subweek": row["subweek"],
        "value": int(row["value"] or 0), "against": int(row["against"] or 0),
    } for row in rows]})
    return {"league_level": league_level, "team_id": team_id, "stat_type": game_type,
            "categories": categories}


# ---------------------------------------------------------------------------
# Public team rankings
# ---------------------------------------------------------------------------

def merge_rankings(elo: List[dict], rpi: List[dict], pyth: List[dict],
                   power: List[dict]) -> List[Dict[str, Any]]:
    """One row a team from the four ranking lists, in power order."""
    by_id: Dict[int, Dict[str, Any]] = {}
    for team in elo:
        by_id[team["team_id"]] = {
            "team_id": team["team_id"], "team_abbrev": team.get("team_abbrev"),
            "conference": team.get("conference"), "division": team.get("division"),
            "wins": team.get("wins", 0), "losses": team.get("losses", 0),
            "elo": team.get("elo"), "elo_rank": team.get("rank"),
            "elo_trend": team.get("trend", 0.0),
        }
    for team in rpi:
        by_id.setdefault(team["team_id"], {"team_id": team["team_id"]}).update(
            rpi=team.get("rpi"), rpi_rank=team.get("rank"), sos=team.get("sos"))
    for team in pyth:
        by_id.setdefault(team["team_id"], {"team_id": team["team_id"]}).update(
            runs_scored=team.get("runs_scored", 0), runs_allowed=team.get("runs_allowed", 0),
            run_diff=team.get("run_diff", 0), r_per_g=team.get("r_per_g", 0.0),
            ra_per_g=team.get("ra_per_g", 0.0), pyth_pct=team.get("pyth_pct"),
            expected_wins=team.get("expected_wins"), expected_losses=team.get("expected_losses"),
            luck=team.get("luck"), pyth_rank=team.get("rank"))
    for team in power:
        recent = (team.get("components") or {}).get("recent") or {}
        by_id.setdefault(team["team_id"], {"team_id": team["team_id"]}).update(
            power=team.get("composite_score"), power_rank=team.get("rank"),
            recent_pct=recent.get("raw"))
    return sorted(by_id.values(), key=lambda team: (team.get("power_rank") or 9999))


def public_rankings(conn, league_year_id: int, league_level: int) -> Dict[str, Any]:
    """
    Elo, RPI, expected record and power for every team at a level. The power
    score here is results only: it leaves out the roster-strength part the
    admin panel's version has, which is built from true player ratings.
    """
    from services.rankings import (compute_elo_ratings, compute_power_rankings,
                                   compute_pythagorean, compute_rpi)
    elo = compute_elo_ratings(conn, league_year_id, league_level)
    rpi = compute_rpi(conn, league_year_id, league_level)
    pyth = compute_pythagorean(conn, league_year_id, league_level)
    power = compute_power_rankings(conn, league_year_id, league_level, include_roster=False)
    return {
        "league_level": league_level,
        "recent_weeks": power.get("recent_weeks"),
        "power_weights": power.get("weights"),
        "teams": merge_rankings(elo["teams"], rpi["teams"], pyth["teams"], power["teams"]),
    }
