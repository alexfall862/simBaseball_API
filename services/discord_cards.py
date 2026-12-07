# services/discord_cards.py
"""
The data behind the still cards posted to Discord (drawn by the clip
service, viewer/service/cards.ts). Each builder returns the dict its card
takes, or None when there is nothing worth a card.

Rules, in one place:

  Hitters of the week    regulars only (plate appearances >= 2.7 per team game,
                         at least 8), ranked by OPS.
  Slumping hitters       the same regulars, ranked by batting runs against an
                         average hitter (linear weights; a strikeout, a double
                         play and a caught stealing cost extra). Playing time
                         is required and counts: an everyday hitter who went
                         2-for-22 ranks below a bench bat who went 0-for-3.
  Pitchers of the week   summed game score above its base, per appearance:
                         2 per out, +1 per strikeout, -2 per walk, -2 per hit,
                         -3 per run, -6 per home run.
  Rough weeks            the same score, lowest first, with a blown save
                         costing 5 more. At least five batters faced.
  Hot and cold           record over the last ten games, then run difference.
  Playoff odds           the remaining schedule played 3,000 times; a team's
                         strength is its record pulled toward .500.
  Recruiting classes     the average ranking score of each school's five
                         best recruits (a class of three counts two zeros).
"""

import random
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text as sa_text

# Exhibitions never count.
_REAL_GAMES = "gr.game_type NOT IN ('allstar', 'wbc')"
LEADER_ROWS = 5
PA_PER_TEAM_GAME = 2.7
MIN_PA = 8
MIN_BATTERS_FACED = 5
ODDS_SIMULATIONS = 3000
CLASS_DEPTH = 5
LIST_ROWS = 12          # rows on one round-up card
LIST_CARDS = 2          # round-up cards per post


# --------------------------------------------------------------------------- #
# People and teams
# --------------------------------------------------------------------------- #

def _fix_name(value: Any) -> str:
    return str(value or "").replace("''", "'").strip()


def card_team(row: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": int(row["id"]), "abbrev": row["team_abbrev"], "city": row["team_city"],
            "nick": row["team_nickname"], "name": row["team_name"], "c1": row["color_one"],
            "c2": row["color_two"], "c3": row["color_three"], "logo": row["logo_url"],
            "conf": row["conference"], "division": row["division"],
            "jersey_key": int(row["orgID"] or 0) * 100 + int(row["team_level"] or 0)}


def load_teams(conn, level: int) -> Dict[int, Dict[str, Any]]:
    rows = conn.execute(sa_text("""
        SELECT id, team_abbrev, team_city, team_nickname, team_name, color_one, color_two, color_three,
               logo_url, conference, division, team_level, orgID
        FROM teams WHERE team_level = :lvl
    """), {"lvl": int(level)}).mappings().all()
    return {int(r["id"]): card_team(dict(r)) for r in rows}


def load_players(conn, ids: List[int], team_of: Dict[int, Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """Card people by id: name, the few facts a card shows, and the face the site shows."""
    ids = sorted({int(i) for i in ids})
    if not ids:
        return {}
    from services.face_generator import generate_face, get_team_jersey, load_face_config
    try:
        config = load_face_config(conn)
    except Exception:  # noqa: BLE001 - a missing config table must not stop a post
        config = None
    marks = ", ".join(f":p{i}" for i in range(len(ids)))
    rows = conn.execute(sa_text(f"""
        SELECT id, firstname, lastname, ptype, age, bat_hand, pitch_hand, city, area, height
        FROM simbbPlayers WHERE id IN ({marks})
    """), {f"p{i}": pid for i, pid in enumerate(ids)}).mappings().all()
    out = {}
    for r in rows:
        pid = int(r["id"])
        team = team_of.get(pid) or {}
        jersey = get_team_jersey(team.get("jersey_key") or 0, config)
        out[pid] = {"id": pid, "name": _fix_name(f"{r['firstname']} {r['lastname']}"), "ptype": r["ptype"],
                    "age": r["age"], "bat_hand": r["bat_hand"], "pitch_hand": r["pitch_hand"],
                    "city": r["city"], "area": r["area"], "height": r["height"],
                    "face": generate_face(pid, config, jersey=jersey)}
    return out


# --------------------------------------------------------------------------- #
# Hitters and pitchers of the week, and the slumps
# --------------------------------------------------------------------------- #

def _rate(value: float) -> str:
    text = f"{value:.3f}"
    return text[1:] if text.startswith("0") else text


def batting_runs(r: Dict[str, Any]) -> float:
    """Runs against an average hitter, from linear weights."""
    singles = r["h"] - r["d"] - r["t"] - r["hr"]
    outs = r["ab"] - r["h"] + r["sf"]
    return (0.47 * singles + 0.77 * r["d"] + 1.04 * r["t"] + 1.40 * r["hr"]
            + 0.31 * r["bb"] + 0.34 * r["hbp"] - 0.27 * outs - 0.02 * r["k"]
            - 0.37 * r["gidp"] + 0.20 * r["sb"] - 0.42 * r["cs"])


def ops(r: Dict[str, Any]) -> float:
    reached = r["ab"] + r["bb"] + r["hbp"] + r["sf"]
    obp = (r["h"] + r["bb"] + r["hbp"]) / reached if reached else 0.0
    total = r["h"] + r["d"] + 2 * r["t"] + 3 * r["hr"]
    return obp + (total / r["ab"] if r["ab"] else 0.0)


def is_regular(r: Dict[str, Any], team_games: Dict[int, int]) -> bool:
    return r["pa"] >= max(MIN_PA, PA_PER_TEAM_GAME * team_games.get(r["team_id"], 0))


def rank_hitters(rows: List[Dict[str, Any]], team_games: Dict[int, int], worst: bool = False,
                 limit: int = LEADER_ROWS) -> List[Dict[str, Any]]:
    """The week's best (by OPS) or most costly (by batting runs) regulars, with their card stats."""
    regulars = [dict(r, ops=ops(r), runs=batting_runs(r)) for r in rows if is_regular(r, team_games)]
    if worst:
        regulars = [r for r in regulars if r["runs"] < 0]
        regulars.sort(key=lambda r: (r["runs"], -r["pa"], r["player_id"]))
    else:
        regulars.sort(key=lambda r: (-r["ops"], -r["pa"], r["player_id"]))
    out = []
    for r in regulars[:limit]:
        avg = r["h"] / r["ab"] if r["ab"] else 0.0
        if worst:
            stats = [["AVG", _rate(avg)], ["OPS", _rate(r["ops"])], ["K", str(r["k"])],
                     ["GIDP", str(r["gidp"])], ["RUNS", f"{r['runs']:+.1f}"]]
        else:
            stats = [["AVG", _rate(avg)], ["HR", str(r["hr"])], ["RBI", str(r["rbi"])],
                     ["R", str(r["r"])], ["OPS", _rate(r["ops"])]]
        out.append({"player_id": r["player_id"], "team_id": r["team_id"], "stats": stats,
                    "line": f"{r['h']}-for-{r['ab']}"})
    return out


def pitching_score(r: Dict[str, Any], worst: bool = False) -> float:
    score = 2 * r["outs"] + r["k"] - 2 * r["bb"] - 2 * r["h"] - 3 * r["r"] - 6 * r["hr"]
    return score - 5 * r["bs"] if worst else score


def _innings(outs: int) -> str:
    return f"{outs // 3}.{outs % 3}"


def _pitcher_line(r: Dict[str, Any]) -> str:
    parts = []
    if r["w"] or r["l"]:
        parts.append(f"{r['w']}-{r['l']}")
    if r["sv"]:
        parts.append(f"{r['sv']} SV")
    if r["bs"]:
        parts.append(f"{r['bs']} BS")
    return ", ".join(parts) or f"{r['g']} G"


def rank_pitchers(rows: List[Dict[str, Any]], worst: bool = False, limit: int = LEADER_ROWS) -> List[Dict[str, Any]]:
    scored = [dict(r, score=pitching_score(r, worst)) for r in rows if r["bf"] >= MIN_BATTERS_FACED]
    if worst:
        scored = [r for r in scored if r["score"] < 0]
        scored.sort(key=lambda r: (r["score"], r["player_id"]))
    else:
        scored.sort(key=lambda r: (-r["score"], r["player_id"]))
    out = []
    for r in scored[:limit]:
        last = ["HR", str(r["hr"])] if worst else ["K", str(r["k"])]
        stats = [["IP", _innings(r["outs"])], ["H", str(r["h"])], ["ER", str(r["er"])], ["BB", str(r["bb"])], last]
        out.append({"player_id": r["player_id"], "team_id": r["team_id"], "stats": stats, "line": _pitcher_line(r)})
    return out


def week_batting(conn, level: int, season: int, week: int) -> List[Dict[str, Any]]:
    rows = conn.execute(sa_text(f"""
        SELECT bl.player_id, MAX(bl.team_id) AS team_id, SUM(bl.plate_appearances) AS pa, SUM(bl.at_bats) AS ab,
               SUM(bl.hits) AS h, SUM(bl.doubles_hit) AS d, SUM(bl.triples) AS t, SUM(bl.home_runs) AS hr,
               SUM(bl.rbi) AS rbi, SUM(bl.runs) AS r, SUM(bl.walks) AS bb, SUM(bl.strikeouts) AS k,
               SUM(bl.hbp) AS hbp, SUM(bl.sacrifice_flies) AS sf, SUM(bl.gidp) AS gidp,
               SUM(bl.stolen_bases) AS sb, SUM(bl.caught_stealing) AS cs
        FROM game_batting_lines bl JOIN game_results gr ON gr.game_id = bl.game_id
        WHERE gr.league_level = :lvl AND gr.season = :season AND gr.season_week = :week AND {_REAL_GAMES}
        GROUP BY bl.player_id
    """), {"lvl": int(level), "season": int(season), "week": int(week)}).mappings().all()
    return [{k: int(v or 0) for k, v in r.items()} for r in rows]


def week_pitching(conn, level: int, season: int, week: int) -> List[Dict[str, Any]]:
    rows = conn.execute(sa_text(f"""
        SELECT pl.player_id, MAX(pl.team_id) AS team_id, COUNT(*) AS g, SUM(pl.innings_pitched_outs) AS outs,
               SUM(pl.hits_allowed) AS h, SUM(pl.runs_allowed) AS r, SUM(pl.earned_runs) AS er,
               SUM(pl.walks) AS bb, SUM(pl.strikeouts) AS k, SUM(pl.home_runs_allowed) AS hr,
               SUM(pl.batters_faced) AS bf, SUM(pl.win) AS w, SUM(pl.loss) AS l,
               SUM(pl.save_recorded) AS sv, SUM(pl.blown_save) AS bs
        FROM game_pitching_lines pl JOIN game_results gr ON gr.game_id = pl.game_id
        WHERE gr.league_level = :lvl AND gr.season = :season AND gr.season_week = :week AND {_REAL_GAMES}
        GROUP BY pl.player_id
    """), {"lvl": int(level), "season": int(season), "week": int(week)}).mappings().all()
    return [{k: int(v or 0) for k, v in r.items()} for r in rows]


def week_team_games(conn, level: int, season: int, week: int) -> Dict[int, int]:
    rows = conn.execute(sa_text(f"""
        SELECT team_id, COUNT(*) FROM (
            SELECT gr.home_team_id AS team_id FROM game_results gr
            WHERE gr.league_level = :lvl AND gr.season = :season AND gr.season_week = :week AND {_REAL_GAMES}
            UNION ALL
            SELECT gr.away_team_id FROM game_results gr
            WHERE gr.league_level = :lvl AND gr.season = :season AND gr.season_week = :week AND {_REAL_GAMES}
        ) g GROUP BY team_id
    """), {"lvl": int(level), "season": int(season), "week": int(week)}).all()
    return {int(t): int(n) for t, n in rows}


def _leader_card(conn, picks: List[Dict[str, Any]], teams: Dict[int, Dict[str, Any]], *, league: str,
                 week: int, title: str, tone: str) -> Optional[Dict[str, Any]]:
    picks = [p for p in picks if p["team_id"] in teams]
    if len(picks) < 3:
        return None
    people = load_players(conn, [p["player_id"] for p in picks], {p["player_id"]: teams[p["team_id"]] for p in picks})
    rows = [{"player": people[p["player_id"]], "team": teams[p["team_id"]], "stats": p["stats"], "line": p["line"]}
            for p in picks if p["player_id"] in people]
    return {"league": league, "week": week, "title": title, "tone": tone, "rows": rows} if len(rows) >= 3 else None


def leader_cards(conn, level: int, season: int, week: int, league: str, worst: bool = False) -> List[Tuple[str, Dict[str, Any]]]:
    """[(name, card data)] for the week's hitters and pitchers: the best, or with ``worst`` the slumps."""
    teams = load_teams(conn, level)
    games = week_team_games(conn, level, season, week)
    tone = "cold" if worst else "hot"
    hitters = _leader_card(conn, rank_hitters(week_batting(conn, level, season, week), games, worst), teams,
                           league=league, week=week, tone=tone,
                           title="Slumping hitters" if worst else "Hitters of the week")
    pitchers = _leader_card(conn, rank_pitchers(week_pitching(conn, level, season, week), worst), teams,
                            league=league, week=week, tone=tone,
                            title="Rough weeks on the mound" if worst else "Pitchers of the week")
    return [(name, card) for name, card in (("hitters", hitters), ("pitchers", pitchers)) if card]


# --------------------------------------------------------------------------- #
# Hot and cold, standings
# --------------------------------------------------------------------------- #

def _results(conn, level: int, season: int, week: int, regular_only: bool = False) -> List[Dict[str, Any]]:
    kind = "gr.game_type = 'regular'" if regular_only else _REAL_GAMES
    rows = conn.execute(sa_text(f"""
        SELECT gr.home_team_id AS h, gr.away_team_id AS a, gr.home_score AS hs, gr.away_score AS aws
        FROM game_results gr
        WHERE gr.league_level = :lvl AND gr.season = :season AND gr.season_week <= :week AND {kind}
        ORDER BY gr.season_week, gr.season_subweek, gr.game_id
    """), {"lvl": int(level), "season": int(season), "week": int(week)}).mappings().all()
    return [dict(r) for r in rows]


def team_logs(games: List[Dict[str, Any]]) -> Dict[int, List[Tuple[bool, int]]]:
    """Per team, in order: (won, run difference) for each game."""
    logs: Dict[int, List[Tuple[bool, int]]] = defaultdict(list)
    for g in games:
        hs, aws = int(g["hs"] or 0), int(g["aws"] or 0)
        logs[int(g["h"])].append((hs > aws, hs - aws))
        logs[int(g["a"])].append((aws > hs, aws - hs))
    return logs


def form_row(log: List[Tuple[bool, int]]) -> Dict[str, Any]:
    last = log[-10:]
    wins = sum(1 for won, _ in last if won)
    streak, kind = 0, log[-1][0]
    for won, _ in reversed(log):
        if won != kind:
            break
        streak += 1
    season_wins = sum(1 for won, _ in log if won)
    return {"w": wins, "l": len(last) - wins, "diff": sum(d for _, d in last),
            "streak": f"{'W' if kind else 'L'}{streak}", "season": f"{season_wins}-{len(log) - season_wins}"}


def hot_cold(conn, level: int, season: int, week: int, league: str) -> Optional[Dict[str, Any]]:
    teams = load_teams(conn, level)
    logs = team_logs(_results(conn, level, season, week))
    rows = [dict(form_row(log), team=teams[tid]) for tid, log in logs.items() if tid in teams and len(log) >= 5]
    if len(rows) < 10:
        return None
    rows.sort(key=lambda r: (-(r["w"] - r["l"]), -r["diff"], r["team"]["abbrev"]))
    return {"league": league, "week": week, "hot": rows[:5], "cold": list(reversed(rows[-5:]))}


def playoff_odds(records: Dict[int, Tuple[int, int]], remaining: List[Tuple[int, int]],
                 groups: Dict[int, Tuple[str, str]], seed: int, runs: int = ODDS_SIMULATIONS) -> Dict[int, float]:
    """
    Each team's chance of a playoff place: three division winners and three
    wild cards per league. ``records`` is team -> (wins, losses), ``remaining``
    is (home, away) pairs, ``groups`` is team -> (league, division).
    """
    strength = {t: (w + 10) / (w + l + 20) for t, (w, l) in records.items()}
    odds = []
    for home, away in remaining:
        if home in strength and away in strength:
            ph, pa = strength[home], strength[away]
            odds.append((home, away, min(0.97, ph * (1 - pa) / (ph * (1 - pa) + pa * (1 - ph)) + 0.03)))
    leagues: Dict[str, Dict[str, List[int]]] = defaultdict(lambda: defaultdict(list))
    for t in records:
        if t in groups:
            leagues[groups[t][0]][groups[t][1]].append(t)
    rng = random.Random(seed)
    made: Dict[int, int] = defaultdict(int)
    for _ in range(runs):
        wins = {t: w for t, (w, _) in records.items()}
        for home, away, p in odds:
            wins[home if rng.random() < p else away] += 1
        for divisions in leagues.values():
            winners = [max(members, key=lambda t: (wins[t], rng.random())) for members in divisions.values()]
            rest = sorted((t for members in divisions.values() for t in members if t not in winners),
                          key=lambda t: (-wins[t], rng.random()))
            for t in winners + rest[:3]:
                made[t] += 1
    return {t: made[t] / runs for t in records}


def standings(conn, season: int, week: int, league: str = "MLB") -> Optional[Dict[str, Any]]:
    """MLB standings through a week with playoff odds. None outside the regular season."""
    teams = load_teams(conn, 9)
    games = _results(conn, 9, season, week, regular_only=True)
    this_week = conn.execute(sa_text("""
        SELECT COUNT(*) FROM game_results gr WHERE gr.league_level = 9 AND gr.season = :season
          AND gr.season_week = :week AND gr.game_type = 'regular'
    """), {"season": int(season), "week": int(week)}).scalar()
    if not games or not this_week:
        return None
    logs = team_logs(games)
    records = {t: (sum(1 for won, _ in log if won), sum(1 for won, _ in log if not won))
               for t, log in logs.items() if t in teams}
    left = conn.execute(sa_text("""
        SELECT gl.home_team, gl.away_team FROM gamelist gl
        LEFT JOIN game_results gr ON gr.game_id = gl.id
        WHERE gl.league_level = 9 AND gl.season = :season AND gl.game_type = 'regular' AND gr.game_id IS NULL
    """), {"season": int(season)}).all()
    remaining = [(int(h), int(a)) for h, a in left]
    groups = {t: (teams[t]["conf"] or "", teams[t]["division"] or "") for t in records}
    odds = playoff_odds(records, remaining, groups, seed=int(season) * 1000 + int(week))
    conferences: Dict[str, List[Dict[str, Any]]] = {}
    for conf in sorted({g[0] for g in groups.values()}):
        conferences[conf] = []
        for division in ("East", "Central", "West"):
            members = sorted((t for t in records if groups[t] == (conf, division)),
                             key=lambda t: (-(records[t][0] - records[t][1]), -records[t][0]))
            if not members:
                continue
            lead = records[members[0]]
            conferences[conf].append({"division": division, "teams": [
                {"team": teams[t], "w": records[t][0], "l": records[t][1],
                 "gb": ((lead[0] - records[t][0]) + (records[t][1] - lead[1])) / 2, "playoff": odds[t]}
                for t in members]})
    return {"league": league, "week": week, "games_left": len(remaining), "runs": ODDS_SIMULATIONS,
            "conferences": conferences}


# --------------------------------------------------------------------------- #
# Signings
# --------------------------------------------------------------------------- #

def _money(value: float) -> str:
    if value >= 1e6:
        return f"${value / 1e6:.0f}M" if value >= 1e8 else f"${value / 1e6:.1f}M"
    return f"${value / 1e3:.0f}K"


def recent_signings(conn, days: int = 7) -> List[Dict[str, Any]]:
    """Free-agent auctions won in the last ``days`` days, biggest first, with the MLB club that won."""
    rows = conn.execute(sa_text("""
        SELECT a.id AS auction_id, a.player_id, a.league_year_id, a.closed_week, a.age_at_entry,
               a.service_years, a.war_at_entry, a.bidder_count,
               o.org_id, o.years, o.total_value, o.aav, o.bonus, t.id AS team_id
        FROM fa_auction a
        JOIN fa_auction_offers o ON o.id = a.winning_offer_id
        JOIN teams t ON t.orgID = o.org_id AND t.team_level = 9
        WHERE a.outcome = 'signed' AND a.closed_at >= NOW() - INTERVAL :days DAY
        ORDER BY o.total_value DESC, a.id
    """), {"days": int(days)}).mappings().all()
    return [dict(r) for r in rows]


def signing_card(s: Dict[str, Any], player: Dict[str, Any], team: Dict[str, Any], league: str = "MLB") -> Dict[str, Any]:
    return {"league": league, "player": player, "team": team, "years": int(s["years"] or 0),
            "total": float(s["total_value"] or 0), "aav": float(s["aav"] or 0), "bonus": float(s["bonus"] or 0),
            "age": int(s["age_at_entry"] or player.get("age") or 0), "service": float(s["service_years"] or 0),
            "war": float(s["war_at_entry"] or 0), "bidders": int(s["bidder_count"] or 0)}


def _role(player: Dict[str, Any]) -> str:
    if player.get("ptype") == "Pitcher":
        return f"{player.get('pitch_hand') or ''}HP"
    return f"Bats {player.get('bat_hand') or '?'}"


def signing_list_cards(signings: List[Dict[str, Any]], people: Dict[int, Dict[str, Any]],
                       teams: Dict[int, Dict[str, Any]], league: str = "MLB") -> List[Dict[str, Any]]:
    rows = []
    for s in signings:
        player, team = people.get(int(s["player_id"])), teams.get(int(s["team_id"]))
        if player and team:
            years = int(s["years"] or 0)
            rows.append({"player": player, "team": team, "sub": f"{_role(player)} · age {int(s['age_at_entry'] or player.get('age') or 0)}",
                         "value": _money(float(s["total_value"] or 0)), "value_sub": f"{years} yr{'' if years == 1 else 's'}"})
    total = sum(float(s["total_value"] or 0) for s in signings)
    return _list_cards(rows, league=league, kicker=f"{league} · Free agency", title="More signings", tone="info",
                       chips=[["Signings", str(len(signings))], ["Total value", _money(total)]])


def _list_cards(rows: List[Dict[str, Any]], *, league: str, kicker: str, title: str, tone: str,
                chips: List[List[str]]) -> List[Dict[str, Any]]:
    shown = rows[:LIST_ROWS * LIST_CARDS]
    more = len(rows) - len(shown)
    cards = []
    for i in range(0, len(shown), LIST_ROWS):
        last = i + LIST_ROWS >= len(shown)
        cards.append({"league": league, "kicker": kicker, "title": title, "tone": tone, "chips": chips,
                      "rows": shown[i:i + LIST_ROWS], "footer": f"and {more} more" if last and more > 0 else ""})
    return cards


# --------------------------------------------------------------------------- #
# Recruiting
# --------------------------------------------------------------------------- #

def latest_recruiting_week(conn) -> Optional[Dict[str, int]]:
    """The most recent finished recruiting week that produced commitments."""
    row = conn.execute(sa_text("""
        SELECT c.league_year_id, MAX(c.week_committed) AS week
        FROM recruiting_commitments c
        JOIN recruiting_state s ON s.league_year_id = c.league_year_id
        WHERE c.league_year_id = (SELECT MAX(league_year_id) FROM recruiting_commitments)
          AND (s.status = 'complete' OR c.week_committed < s.current_week)
        GROUP BY c.league_year_id
    """)).mappings().first()
    if not row or row["week"] is None:
        return None
    year = conn.execute(sa_text("SELECT league_year FROM league_years WHERE id = :i"),
                        {"i": row["league_year_id"]}).scalar()
    return {"league_year_id": int(row["league_year_id"]), "week": int(row["week"]), "year": int(year or 0)}


def week_commitments(conn, league_year_id: int, week: int) -> List[Dict[str, Any]]:
    """A week's commitments, best recruit first, each with his school's college team."""
    rows = conn.execute(sa_text("""
        SELECT c.player_id, c.org_id, c.star_rating, t.id AS team_id,
               r.rank_overall, r.rank_by_ptype, r.composite_score
        FROM recruiting_commitments c
        JOIN teams t ON t.orgID = c.org_id AND t.team_level = 3
        LEFT JOIN recruiting_rankings r ON r.player_id = c.player_id
        WHERE c.league_year_id = :ly AND c.week_committed = :week
        ORDER BY c.star_rating DESC, (r.rank_overall IS NULL), r.rank_overall, c.player_id
    """), {"ly": int(league_year_id), "week": int(week)}).mappings().all()
    return [dict(r) for r in rows]


def commit_card(c: Dict[str, Any], player: Dict[str, Any], team: Dict[str, Any], year: int) -> Dict[str, Any]:
    return {"league": "CBL", "player": player, "team": team, "stars": int(c["star_rating"] or 0),
            "rank": int(c["rank_overall"]) if c["rank_overall"] else None,
            "ptype_rank": int(c["rank_by_ptype"]) if c["rank_by_ptype"] else None, "year": year}


def commit_list_cards(commits: List[Dict[str, Any]], everyone: List[Dict[str, Any]], people: Dict[int, Dict[str, Any]],
                      teams: Dict[int, Dict[str, Any]], week: int, year: int) -> List[Dict[str, Any]]:
    """The week's other commitments: counts by stars for the whole week, then the best of the rest."""
    rows = []
    for c in commits[:LIST_ROWS * LIST_CARDS]:
        player, team = people.get(int(c["player_id"])), teams.get(int(c["team_id"]))
        if player and team:
            home = ", ".join(x for x in (player.get("city"), player.get("area")) if x)
            rows.append({"player": player, "team": team, "sub": f"{_role(player)} · {home}" if home else _role(player),
                         "stars": int(c["star_rating"] or 0),
                         "value_sub": f"#{int(c['rank_overall'])}" if c["rank_overall"] else ""})
    counts = defaultdict(int)
    for c in everyone:
        counts[int(c["star_rating"] or 0)] += 1
    chips = [["Commitments", str(len(everyone))]] + [[f"{n}-star", str(counts[n])] for n in (5, 4, 3, 2, 1) if counts[n]]
    cards = _list_cards(rows, league="CBL", kicker=f"College · {year} recruiting · Week {week}",
                        title="Commitments this week", tone="warn", chips=chips)
    more = len(commits) - len(rows)
    if cards and more > 0:
        cards[-1]["footer"] = f"and {more} more"
    return cards


def class_rankings(conn, league_year_id: int, year: int, limit: int = 8) -> Optional[Dict[str, Any]]:
    rows = conn.execute(sa_text("""
        SELECT c.player_id, c.org_id, c.star_rating, t.id AS team_id, r.rank_overall,
               COALESCE(r.composite_score, 0) AS score
        FROM recruiting_commitments c
        JOIN teams t ON t.orgID = c.org_id AND t.team_level = 3
        LEFT JOIN recruiting_rankings r ON r.player_id = c.player_id
        WHERE c.league_year_id = :ly
    """), {"ly": int(league_year_id)}).mappings().all()
    ranked = rank_classes([dict(r) for r in rows], limit)
    if len(ranked) < 3:
        return None
    teams = load_teams(conn, 3)
    people = load_players(conn, [c["top"]["player_id"] for c in ranked],
                          {c["top"]["player_id"]: teams.get(c["team_id"], {}) for c in ranked})
    out = []
    for c in ranked:
        top = people.get(c["top"]["player_id"])
        if c["team_id"] in teams and top:
            out.append({"team": teams[c["team_id"]], "commits": c["commits"], "avg": c["avg_stars"],
                        "score": c["score"], "top": dict(top, rank=c["top"]["rank"])})
    return {"league": "CBL", "year": year, "depth": CLASS_DEPTH, "rows": out} if len(out) >= 3 else None


def rank_classes(commits: List[Dict[str, Any]], limit: int = 8) -> List[Dict[str, Any]]:
    """Classes by the average score of their best CLASS_DEPTH recruits (missing places count zero)."""
    by_team: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for c in commits:
        by_team[int(c["team_id"])].append(c)
    out = []
    for team_id, members in by_team.items():
        members.sort(key=lambda c: -float(c["score"] or 0))
        best = members[:CLASS_DEPTH]
        top = min(members, key=lambda c: (c["rank_overall"] is None, c["rank_overall"] or 0, -float(c["score"] or 0)))
        out.append({"team_id": team_id, "commits": len(members),
                    "score": sum(float(c["score"] or 0) for c in best) / CLASS_DEPTH,
                    "avg_stars": sum(int(c["star_rating"] or 0) for c in best) / len(best),
                    "top": {"player_id": int(top["player_id"]),
                            "rank": int(top["rank_overall"]) if top["rank_overall"] else None}})
    out.sort(key=lambda c: (-c["score"], c["team_id"]))
    return out[:limit]
