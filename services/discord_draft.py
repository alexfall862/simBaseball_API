# services/discord_draft.py
"""
What the draft posts to Discord.

  draft_picks    a card for each pick of the announced rounds (the first two
                 by default), as it is made
  draft_rounds   a round-up of each later round, once the round is complete
  draft_classes  every club's class, club by club, once the picks are over

Each is a message in the Discord catalogue (services/discord_config.py), so
an admin routes and switches each one like any other. Everything here is safe
to run again: what has gone out is in ``discord_posts`` (season = league year
id, week = round, ref = the pick, "round", or the club).

The draft clock calls ``post_draft_due`` while a draft is live; the
``draft_post_discord`` job does the same by hand.
"""

import logging
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import text as sa_text

from services import discord_cards, discord_client, discord_config
from services.discord_posts import Post, _files

logger = logging.getLogger("app")

LEVEL = 9
LIST_ROWS = discord_cards.LIST_ROWS
PICKS_PER_RUN = 10        # single-pick cards posted in one pass
CLASSES_PER_RUN = 6       # club classes posted in one pass

CLASS_LABELS = {"hs_senior": "High school", "freshman": "College FR", "sophomore": "College SO",
                "junior": "College JR", "senior": "College SR", "graduate": "College GR"}


# --------------------------------------------------------------------------- #
# What to say (pure)
# --------------------------------------------------------------------------- #

def role(player: Dict[str, Any]) -> str:
    if player.get("ptype") == "Pitcher":
        return f"{player.get('pitch_hand') or ''}HP"
    return "Position player"


def origin(pick: Dict[str, Any]) -> str:
    """Where a draftee comes from: his class, and his school when he has one."""
    label = CLASS_LABELS.get(pick.get("class_year") or "",
                             "High school" if pick.get("source") == "hs" else "College")
    school = pick.get("school")
    return f"{school} · {label.replace('College ', '')}" if school and pick.get("source") == "college" else label


def pick_line(pick: Dict[str, Any], player: Dict[str, Any], team: Dict[str, Any]) -> str:
    return (f"**Round {pick['round']}, pick {pick['pick_in_round']}** ({pick['overall_pick']} overall): "
            f"the {team.get('city') or ''} {team.get('nick') or team.get('abbrev')} select "
            f"**{player['name']}**, {role(player)}, {origin(pick)}").replace("  ", " ")


def pick_card(pick: Dict[str, Any], player: Dict[str, Any], team: Dict[str, Any], year: int) -> Dict[str, Any]:
    return {"league": "MLB", "year": int(year), "player": player, "team": team,
            "round": int(pick["round"]), "pick": int(pick["pick_in_round"]),
            "overall": int(pick["overall_pick"]), "origin": origin(pick), "role": role(player),
            "slot": float(pick["slot_value"] or 0)}


def list_cards(rows: List[Dict[str, Any]], *, kicker: str, title: str,
               chips: List[List[str]], tone: str = "info") -> List[Dict[str, Any]]:
    """Every row, twelve to a card (a round is three cards, a class two)."""
    return [{"league": "MLB", "kicker": kicker, "title": title, "tone": tone,
             "chips": chips if start == 0 else [], "rows": rows[start:start + LIST_ROWS], "footer": ""}
            for start in range(0, len(rows), LIST_ROWS)]


def round_rows(picks: List[Dict[str, Any]], people: Dict[int, Dict[str, Any]],
               teams: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows = []
    for pick in picks:
        player, team = people.get(int(pick["player_id"])), teams.get(int(pick["team_id"] or 0))
        if player and team:
            rows.append({"player": player, "team": team, "sub": f"{role(player)} · {origin(pick)}",
                         "value": f"#{pick['overall_pick']}", "value_sub": f"pick {pick['pick_in_round']}"})
    return rows


def class_rows(picks: List[Dict[str, Any]], people: Dict[int, Dict[str, Any]],
               team: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for pick in picks:
        player = people.get(int(pick["player_id"]))
        if player:
            rows.append({"player": player, "team": team, "sub": f"{role(player)} · {origin(pick)}",
                         "value": f"R{pick['round']}", "value_sub": f"#{pick['overall_pick']}"})
    return rows


def class_chips(picks: List[Dict[str, Any]], people: Dict[int, Dict[str, Any]]) -> List[List[str]]:
    pitchers = sum(1 for p in picks if (people.get(int(p["player_id"])) or {}).get("ptype") == "Pitcher")
    college = sum(1 for p in picks if p.get("source") == "college")
    return [["Picks", str(len(picks))], ["Pitchers", str(pitchers)],
            ["Position players", str(len(picks) - pitchers)],
            ["College", str(college)], ["High school", str(len(picks) - college)]]


def complete_rounds(picks_made: Dict[int, int], picks_total: Dict[int, int]) -> List[int]:
    """Rounds in which every pick has been made."""
    return sorted(rnd for rnd, total in picks_total.items() if total and picks_made.get(rnd, 0) >= total)


# --------------------------------------------------------------------------- #
# Reading the draft
# --------------------------------------------------------------------------- #

def current_draft(conn) -> Optional[int]:
    """The draft that is live or signing, newest first."""
    return conn.execute(sa_text("""
        SELECT league_year_id FROM draft_state
        WHERE phase IN ('IN_PROGRESS', 'PAUSED', 'SIGNING')
        ORDER BY league_year_id DESC LIMIT 1
    """)).scalar()


def _year(conn, league_year_id: int) -> int:
    return int(conn.execute(sa_text(
        "SELECT league_year FROM league_years WHERE id = :id"), {"id": int(league_year_id)}).scalar() or 0)


def made_picks(conn, league_year_id: int, *, rounds_through: Optional[int] = None,
               round_num: Optional[int] = None, org_id: Optional[int] = None) -> List[Dict[str, Any]]:
    where, params = ["dp.league_year_id = :ly", "dp.player_id IS NOT NULL"], {"ly": int(league_year_id)}
    if rounds_through is not None:
        where.append("dp.`round` <= :through")
        params["through"] = int(rounds_through)
    if round_num is not None:
        where.append("dp.`round` = :rnd")
        params["rnd"] = int(round_num)
    if org_id is not None:
        where.append("dp.current_org_id = :org")
        params["org"] = int(org_id)
    rows = conn.execute(sa_text(f"""
        SELECT dp.`round`, dp.pick_in_round, dp.overall_pick, dp.player_id,
               dp.current_org_id AS org_id, ds.slot_value, dep.source, dep.class_year,
               t.id AS team_id, so.org_abbrev AS school
        FROM draft_picks dp
        LEFT JOIN draft_signing ds ON ds.draft_pick_id = dp.id
        LEFT JOIN draft_eligible_players dep
            ON dep.player_id = dp.player_id AND dep.league_year_id = dp.league_year_id
        LEFT JOIN teams t ON t.orgID = dp.current_org_id AND t.team_level = 9
        LEFT JOIN contracts c ON c.playerID = dp.player_id AND c.current_level = 3
            AND c.id = (SELECT MAX(c2.id) FROM contracts c2
                        WHERE c2.playerID = dp.player_id AND c2.current_level = 3)
        LEFT JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = 1
        LEFT JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        LEFT JOIN organizations so ON so.id = cts.orgID
        WHERE {' AND '.join(where)}
        ORDER BY dp.overall_pick
    """), params).mappings().all()
    return [dict(r) for r in rows]


def _people(conn, picks: List[Dict[str, Any]], teams: Dict[int, Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    return discord_cards.load_players(
        conn, [p["player_id"] for p in picks],
        {int(p["player_id"]): teams.get(int(p["team_id"] or 0), {}) for p in picks})


def _open(conn, kind: str, force: bool):
    post = Post(conn, kind, LEVEL, force)
    return post, post.blocked()


# --------------------------------------------------------------------------- #
# The three messages
# --------------------------------------------------------------------------- #

def post_draft_picks(conn, level: int = LEVEL, *, league_year_id: Optional[int] = None,
                     force: bool = False, **_) -> Dict[str, Any]:
    """A card for each pick of the announced rounds that has not gone out."""
    from services import draft_auto
    post, stop = _open(conn, "draft_picks", force)
    if stop:
        return stop
    lyid = league_year_id or current_draft(conn)
    if not lyid:
        return {"status": "skipped", "reason": "no draft is running"}
    through = draft_auto.get_settings(conn, lyid)["announce_rounds"]
    if through <= 0:
        return {"status": "skipped", "reason": "no rounds are announced pick by pick"}
    fresh = [p for p in made_picks(conn, lyid, rounds_through=through)
             if not post.at(lyid, p["round"]).done(f"pick:{p['overall_pick']}")][:PICKS_PER_RUN]
    if not fresh:
        return {"status": "skipped", "reason": "no new picks"}
    teams = discord_cards.load_teams(conn, LEVEL)
    people, year, sent, posted = _people(conn, fresh, teams), _year(conn, lyid), False, 0
    for pick in fresh:
        player, team = people.get(int(pick["player_id"])), teams.get(int(pick["team_id"] or 0))
        if not player or not team:
            continue
        post.at(lyid, pick["round"])
        files = _files(post.card("draft_pick", pick_card(pick, player, team, year),
                                 f"draft-{year}-pick-{pick['overall_pick']}"))
        sent = post.send(pick_line(pick, player, team), files,
                         ref=f"pick:{pick['overall_pick']}", detail=player["name"]) or sent
        posted += 1
    return {"status": "posted" if sent else post.mode, "picks": posted}


def post_draft_rounds(conn, level: int = LEVEL, *, league_year_id: Optional[int] = None,
                      force: bool = False, **_) -> Dict[str, Any]:
    """A round-up of each complete round past the announced ones."""
    from services import draft_auto
    post, stop = _open(conn, "draft_rounds", force)
    if stop:
        return stop
    lyid = league_year_id or current_draft(conn)
    if not lyid:
        return {"status": "skipped", "reason": "no draft is running"}
    through = draft_auto.get_settings(conn, lyid)["announce_rounds"]
    counts = conn.execute(sa_text("""
        SELECT `round`, COUNT(*) AS total, SUM(player_id IS NOT NULL) AS made
        FROM draft_picks WHERE league_year_id = :ly GROUP BY `round`
    """), {"ly": int(lyid)}).mappings().all()
    done = complete_rounds({int(r["round"]): int(r["made"] or 0) for r in counts},
                           {int(r["round"]): int(r["total"] or 0) for r in counts})
    due = [rnd for rnd in done if rnd > through and not post.at(lyid, rnd).done("round")]
    if not due:
        return {"status": "skipped", "reason": "no finished round to post"}
    teams = discord_cards.load_teams(conn, LEVEL)
    year, sent = _year(conn, lyid), False
    for rnd in due:
        picks = made_picks(conn, lyid, round_num=rnd)
        people = _people(conn, picks, teams)
        rows = round_rows(picks, people, teams)
        cards = list_cards(rows, kicker=f"MLB · {year} draft", title=f"Round {rnd}",
                           chips=class_chips(picks, people)[:3])
        post.at(lyid, rnd)
        files = _files(*(post.card("list", data, f"draft-{year}-round-{rnd}-{i + 1}")
                         for i, data in enumerate(cards)))
        sent = post.send(f"**{year} draft · Round {rnd}**", files, ref="round",
                         detail=f"{len(rows)} picks") or sent
    return {"status": "posted" if sent else post.mode, "rounds": due}


def post_draft_classes(conn, level: int = LEVEL, *, league_year_id: Optional[int] = None,
                       force: bool = False, **_) -> Dict[str, Any]:
    """Every club's class, a message a club, once no pick is left to make."""
    post, stop = _open(conn, "draft_classes", force)
    if stop:
        return stop
    lyid = league_year_id or current_draft(conn)
    if not lyid:
        return {"status": "skipped", "reason": "no draft is running"}
    phase = conn.execute(sa_text(
        "SELECT phase FROM draft_state WHERE league_year_id = :ly"), {"ly": int(lyid)}).scalar()
    open_picks = conn.execute(sa_text(
        "SELECT COUNT(*) FROM draft_picks WHERE league_year_id = :ly AND player_id IS NULL"
    ), {"ly": int(lyid)}).scalar() or 0
    if open_picks and phase not in ("SIGNING", "COMPLETE"):
        return {"status": "skipped", "reason": "picks are still being made"}
    post.at(lyid, 0)
    picks = made_picks(conn, lyid)
    by_org: Dict[int, List[Dict[str, Any]]] = {}
    for pick in picks:
        by_org.setdefault(int(pick["org_id"]), []).append(pick)
    teams = discord_cards.load_teams(conn, LEVEL)
    year, sent, posted = _year(conn, lyid), False, []
    order = sorted(by_org, key=lambda org: min(p["overall_pick"] for p in by_org[org]))
    for org in [o for o in order if not post.done(f"class:{o}")][:CLASSES_PER_RUN]:
        mine = by_org[org]
        team = teams.get(int(mine[0]["team_id"] or 0))
        if not team:
            continue
        people = _people(conn, mine, teams)
        cards = list_cards(class_rows(mine, people, team), kicker=f"MLB · {year} draft class",
                           title=f"{team.get('city') or ''} {team.get('nick') or team['abbrev']}".strip(),
                           chips=class_chips(mine, people), tone="warn")
        files = _files(*(post.card("list", data, f"draft-{year}-class-{team['abbrev']}-{i + 1}")
                         for i, data in enumerate(cards)))
        sent = post.send(f"**{year} draft class · {team.get('city') or ''} {team.get('nick') or team['abbrev']}**"
                         .replace("  ", " "), files, ref=f"class:{org}", detail=f"{len(mine)} picks") or sent
        posted.append(team["abbrev"])
    if not posted:
        return {"status": "skipped", "reason": "every class has been posted"}
    return {"status": "posted" if sent else post.mode, "classes": posted}


DRAFT_POSTERS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "draft_picks": post_draft_picks, "draft_rounds": post_draft_rounds, "draft_classes": post_draft_classes,
}


def post_draft_due(engine, league_year_id: Optional[int] = None, *, force: bool = False,
                   live_only: bool = False) -> Dict[str, Any]:
    """
    Post everything the draft owes. One message failing does not stop the
    others. ``live_only`` does nothing unless posting is live: the clock
    uses it so a dry run is not redrawn every few seconds.
    """
    out: Dict[str, Any] = {"results": {}, "failed": []}
    if live_only:
        with engine.connect() as conn:
            discord_config.ensure_tables(conn)
            if discord_config.mode(conn) != "live":
                return out
    for kind, poster in DRAFT_POSTERS.items():
        try:
            with engine.connect() as conn:
                out["results"][kind] = poster(conn, league_year_id=league_year_id, force=force)
        except Exception as e:  # noqa: BLE001 - reported per message
            out["results"][kind] = {"status": "failed", "error": str(e)}
            out["failed"].append(kind)
            logger.warning("discord: %s failed: %s", kind, e)
    return out


# MAX_FILES bounds a message's cards: a round is three and a class two.
assert discord_client.MAX_FILES >= 3
