# services/game_context.py
"""
Where one game sits in its season: each club's record and place in its
division as of that game, the series it belongs to, the season series
between the two clubs, and each club's games before and after it.

Everything is worked out from results as they stood when the game ended, so
a game from May reads as it did in May, not as the final standings.

All public functions take a SQLAlchemy Core `conn`; the caller manages
commit / rollback.
"""

from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

LAST_N = 10


def _order(game: Dict[str, Any]) -> Tuple[int, str, int]:
    """Games in the order they were played."""
    return (int(game["season_week"]), str(game.get("season_subweek") or ""), int(game["game_id"]))


def _decided(game: Dict[str, Any]) -> bool:
    return game.get("winning_team_id") is not None and game.get("game_outcome") in ("HOME_WIN", "AWAY_WIN")


def _streak(outcomes: List[bool]) -> Optional[str]:
    """'W3' or 'L1' from a club's results, oldest first."""
    if not outcomes:
        return None
    last = outcomes[-1]
    run = 0
    for won in reversed(outcomes):
        if won != last:
            break
        run += 1
    return f"{'W' if last else 'L'}{run}"


def _record(outcomes: List[bool]) -> Dict[str, int]:
    wins = sum(1 for won in outcomes if won)
    return {"wins": wins, "losses": len(outcomes) - wins}


def games_back(leader: Dict[str, int], club: Dict[str, int]) -> float:
    """Games behind the leader: half the difference in wins plus losses."""
    return ((leader["wins"] - club["wins"]) + (club["losses"] - leader["losses"])) / 2.0


def _pct(record: Dict[str, int]) -> float:
    played = record["wins"] + record["losses"]
    return record["wins"] / played if played else 0.0


def build_context(game: Dict[str, Any], results: List[Dict[str, Any]],
                  teams: Dict[int, Dict[str, Any]]) -> Dict[str, Any]:
    """Pure. ``game`` is the result row of the game asked about; ``results``
    are every result of its season and level (itself included); ``teams``
    maps team id to {abbrev, conference, division}."""
    here = _order(game)
    played = sorted(results, key=_order)
    regular = [g for g in played if (g.get("game_type") or "regular") == "regular" and _decided(g)]
    through = [g for g in regular if _order(g) <= here]
    is_regular = (game.get("game_type") or "regular") == "regular"

    # Each club's results, oldest first, through this game.
    outcomes: Dict[int, List[bool]] = {}
    home_outcomes: Dict[int, List[bool]] = {}
    away_outcomes: Dict[int, List[bool]] = {}
    for g in through:
        home, away = int(g["home_team_id"]), int(g["away_team_id"])
        home_won = int(g["winning_team_id"]) == home
        outcomes.setdefault(home, []).append(home_won)
        outcomes.setdefault(away, []).append(not home_won)
        home_outcomes.setdefault(home, []).append(home_won)
        away_outcomes.setdefault(away, []).append(not home_won)

    def group_of(team_id: int) -> Tuple[Optional[str], Optional[str]]:
        info = teams.get(team_id) or {}
        return (info.get("conference"), info.get("division"))

    def standing(team_id: int) -> Optional[Dict[str, Any]]:
        group = group_of(team_id)
        if group == (None, None):
            return None
        members = [tid for tid in teams if group_of(tid) == group]
        records = {tid: _record(outcomes.get(tid, [])) for tid in members}
        ranked = sorted(members, key=lambda tid: (-_pct(records[tid]), -records[tid]["wins"],
                                                  (teams[tid].get("abbrev") or "")))
        leader = records[ranked[0]]
        mine = records[team_id]
        # Clubs level with the one above share its place.
        place = 1
        for index, tid in enumerate(ranked):
            if index and (_pct(records[tid]), records[tid]["wins"]) != (
                    _pct(records[ranked[index - 1]]), records[ranked[index - 1]]["wins"]):
                place = index + 1
            if tid == team_id:
                break
        return {
            "conference": group[0], "division": group[1],
            "rank": place, "teams": len(members),
            "games_back": games_back(leader, mine),
            "leader_abbrev": teams[ranked[0]].get("abbrev"),
        }

    def side(team_id: int, before_game: bool = False) -> Dict[str, Any]:
        mine = outcomes.get(team_id, [])
        # The record going into the game: without this game's own result.
        took_part = is_regular and _decided(game)
        before = mine[:-1] if took_part and mine else mine
        club_games = [g for g in played if team_id in (int(g["home_team_id"]), int(g["away_team_id"]))]
        earlier = [g for g in club_games if _order(g) < here]
        later = [g for g in club_games if _order(g) > here]

        def link(g: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
            if g is None:
                return None
            at_home = int(g["home_team_id"]) == team_id
            other = int(g["away_team_id"]) if at_home else int(g["home_team_id"])
            own, theirs = ((g["home_score"], g["away_score"]) if at_home
                           else (g["away_score"], g["home_score"]))
            return {
                "game_id": int(g["game_id"]), "home": at_home,
                "opponent_id": other, "opponent_abbrev": (teams.get(other) or {}).get("abbrev"),
                "season_week": int(g["season_week"]), "season_subweek": g.get("season_subweek"),
                "won": (int(g["winning_team_id"]) == team_id) if _decided(g) else None,
                "score": int(own), "opponent_score": int(theirs),
            }

        info = teams.get(team_id) or {}
        return {
            "team_id": team_id, "abbrev": info.get("abbrev"),
            "record": _record(mine), "record_before": _record(before),
            "home_record": _record(home_outcomes.get(team_id, [])),
            "away_record": _record(away_outcomes.get(team_id, [])),
            "last": {**_record(mine[-LAST_N:]), "games": len(mine[-LAST_N:])},
            "streak": _streak(mine),
            "standing": standing(team_id),
            "previous_game": link(earlier[-1] if earlier else None),
            "next_game": link(later[0] if later else None),
        }

    home_id, away_id = int(game["home_team_id"]), int(game["away_team_id"])
    pair = {home_id, away_id}
    meetings = [g for g in played if {int(g["home_team_id"]), int(g["away_team_id"])} == pair]

    # The series: the run of games between these two with no other opponent
    # in between for the home club.
    home_games = [g for g in played if home_id in (int(g["home_team_id"]), int(g["away_team_id"]))]
    index = next(i for i, g in enumerate(home_games) if int(g["game_id"]) == int(game["game_id"]))
    start = index
    while start > 0 and {int(home_games[start - 1]["home_team_id"]),
                         int(home_games[start - 1]["away_team_id"])} == pair:
        start -= 1
    end = index
    while end + 1 < len(home_games) and {int(home_games[end + 1]["home_team_id"]),
                                        int(home_games[end + 1]["away_team_id"])} == pair:
        end += 1
    series_games = home_games[start:end + 1]

    def tally(games: List[Dict[str, Any]]) -> Dict[str, int]:
        return {
            "home_wins": sum(1 for g in games if _decided(g) and int(g["winning_team_id"]) == home_id),
            "away_wins": sum(1 for g in games if _decided(g) and int(g["winning_team_id"]) == away_id),
        }

    same_division = group_of(home_id) == group_of(away_id) != (None, None)
    return {
        "game_id": int(game["game_id"]),
        "season_week": int(game["season_week"]), "season_subweek": game.get("season_subweek"),
        "league_level": int(game["league_level"]),
        "game_type": game.get("game_type") or "regular",
        "same_division": same_division,
        "same_conference": (teams.get(home_id) or {}).get("conference") is not None
                           and (teams.get(home_id) or {}).get("conference")
                           == (teams.get(away_id) or {}).get("conference"),
        "home": side(home_id), "away": side(away_id),
        "series": {
            "game_number": index - start + 1, "games": len(series_games),
            # As it stood once this game was over.
            **tally([g for g in series_games if _order(g) <= here]),
            "game_ids": [int(g["game_id"]) for g in series_games],
        },
        "season_series": {
            "games": len([g for g in meetings if _order(g) <= here]),
            **tally([g for g in meetings if _order(g) <= here]),
        },
    }


def get_game_context(conn, game_id: int) -> Optional[Dict[str, Any]]:
    """The context of a played game; None when it has no result."""
    columns = """game_id, season, league_level, season_week, season_subweek,
                 home_team_id, away_team_id, home_score, away_score,
                 winning_team_id, game_outcome, game_type"""
    game = conn.execute(text(f"SELECT {columns} FROM game_results WHERE game_id = :gid"),
                        {"gid": int(game_id)}).mappings().first()
    if not game:
        return None
    results = [dict(r) for r in conn.execute(text(f"""
        SELECT {columns} FROM game_results
        WHERE season = :season AND league_level = :level AND game_outcome <> 'CANCELLED'
    """), {"season": game["season"], "level": game["league_level"]}).mappings().all()]
    teams = {int(r["id"]): {"abbrev": r["team_abbrev"], "conference": r["conference"],
                            "division": r["division"]}
             for r in conn.execute(text("""
                 SELECT id, team_abbrev, conference, division FROM teams WHERE team_level = :level
             """), {"level": game["league_level"]}).mappings().all()}
    return build_context(dict(game), results, teams)
