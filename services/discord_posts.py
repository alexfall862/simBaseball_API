# services/discord_posts.py
"""
What gets posted to Discord, and when (docs/discord_and_clips.md).

Every message in services.discord_config's catalogue has one function here.
Clips: the subweek's home runs, the plays of the week. Cards: hitters and
pitchers of the week, the slumps, hot and cold teams, standings with playoff
odds, signings, recruiting commitments, class rankings.

MLB (level 9) and college (level 3) are treated alike. Where each message
goes, and whether it goes at all, is set in the admin panel. Each post is
made once: the ``discord_posts`` table records it, so ``post_due`` can run as
often as the scheduler likes.

Modes: ``off`` does nothing. ``dry_run`` selects, renders when the clip
service is configured, and logs, but posts and records nothing. ``live``
posts.
"""

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import text as sa_text

from services import clip_client, discord_cards, discord_client, discord_config
from services import replay_view as V
from services.discord_config import LEAGUES

logger = logging.getLogger("app")

HOME_RUN_MAX_SECONDS = 80
# Leave a home run this long after the ball lands: no sitting through the trot.
HOME_RUN_TAIL_MS = 1200
REEL_MAX_SECONDS = 120
# Defaults; the admin panel's settings override them.
HOME_RUN_LIMIT = discord_config.SETTING_DEFAULTS["home_run_limit"]
REEL_LIMIT = discord_config.SETTING_DEFAULTS["reel_limit"]
REEL_PER_GAME = discord_config.SETTING_DEFAULTS["reel_per_game"]
# Without a week named, only post about games finished this recently, so switching
# the bot on in the offseason does not announce last season's final week.
FRESH_HOURS = 72

File = Tuple[str, bytes, str]


# --------------------------------------------------------------------------- #
# Words
# --------------------------------------------------------------------------- #

def _ordinal(n: Any) -> str:
    n = int(n or 0)
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def _last_name(person: Optional[Dict[str, Any]]) -> str:
    name = (person or {}).get("name") or ""
    return name.strip().split(" ")[-1] if name.strip() else "Batter"


def _sides(c: Dict[str, Any]) -> Tuple[str, str]:
    """(batting team abbrev, fielding team abbrev) for a candidate."""
    home = (c["teams"].get("home") or {}).get("abbrev") or "HOME"
    away = (c["teams"].get("away") or {}).get("abbrev") or "AWAY"
    return (away, home) if c["entry"].get("half") == "top" else (home, away)


def _where(c: Dict[str, Any]) -> str:
    e = c["entry"]
    return f"{'Top' if e.get('half') == 'top' else 'Bottom'} {_ordinal(e.get('inning'))}"


def card_for(c: Dict[str, Any]) -> Tuple[str, str]:
    """The card shown before a play in a compilation: who, and where the game stood."""
    e = c["entry"]
    home = (c["teams"].get("home") or {}).get("abbrev") or "HOME"
    away = (c["teams"].get("away") or {}).get("abbrev") or "AWAY"
    before = e.get("score_before") or {}
    bat, _ = _sides(c)
    title = f"{_last_name(e.get('batter'))} · {bat}"
    subtitle = f"{away} {before.get('away', 0)}  ·  {home} {before.get('home', 0)}  ·  {_where(c)}"
    return title, subtitle


def line_for(c: Dict[str, Any], league: Dict[str, str], rank: int, home_run: bool) -> str:
    """One line of the post's text for a play, with a link back when the site is configured."""
    e = c["entry"]
    bat, fld = _sides(c)
    who = f"**{(e.get('batter') or {}).get('name') or 'Batter'}** ({bat})"
    if home_run:
        runs = int(e.get("runs") or 1)
        what = "solo home run" if runs <= 1 else ("grand slam" if runs >= 4 else f"{runs}-run home run")
    else:
        what = e.get("play") or (e.get("result") or "play").replace("_", " ")
        runs = int(e.get("runs") or 0)
        if runs and "home run" not in what.lower():
            what += f", {runs} run{'s' if runs != 1 else ''} score{'' if runs != 1 else 's'}"
    line = f"{rank}. {who}: {what}, {_where(c).lower()} vs {fld}"
    url = discord_client.site_url(f"{league['game_path']}/{c['game_id']}/replay/{e['n']}")
    return f"{line} · [watch]({url})" if url else line


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #

def pick_home_runs(candidates: List[Dict[str, Any]], limit: int = HOME_RUN_LIMIT) -> List[Dict[str, Any]]:
    """The best home runs, biggest first (so a length cap drops the least of them)."""
    homers = [c for c in candidates if "home_run" in (c["entry"].get("tags") or [])]
    homers.sort(key=lambda c: (-(c["entry"].get("highlight_score") or 0), c["game_id"], c["entry"]["n"]))
    return homers[:max(1, int(limit))]


def pick_reel(candidates: List[Dict[str, Any]], limit: int = REEL_LIMIT,
              per_game: int = REEL_PER_GAME) -> List[Dict[str, Any]]:
    """The plays of the week: best first, at most ``per_game`` from any one game."""
    ranked = sorted(candidates,
                    key=lambda c: (-(c["entry"].get("highlight_score") or 0), c["game_id"], c["entry"]["n"]))
    taken: Dict[int, int] = {}
    out: List[Dict[str, Any]] = []
    for c in ranked:
        if (c["entry"].get("highlight_score") or 0) <= 0:
            break
        if taken.get(c["game_id"], 0) >= per_game:
            continue
        taken[c["game_id"]] = taken.get(c["game_id"], 0) + 1
        out.append(c)
        if len(out) >= limit:
            break
    return out


def latest_complete(conn, level: int, weekly: bool) -> Optional[Dict[str, Any]]:
    """
    The most recent subweek (or week) at a level in which every scheduled
    game has a result. None when nothing has been played. ``fresh`` says
    whether its last game finished within FRESH_HOURS.
    """
    group = "gl.season, gl.season_week" + ("" if weekly else ", gl.season_subweek")
    select = "gl.season, gl.season_week" + (", '' AS season_subweek" if weekly else ", gl.season_subweek")
    row = conn.execute(sa_text(f"""
        SELECT {select}, COUNT(*) AS games, SUM(gr.game_id IS NOT NULL) AS played,
               MAX(gr.completed_at) >= NOW() - INTERVAL {int(FRESH_HOURS)} HOUR AS fresh
        FROM gamelist gl
        LEFT JOIN game_results gr ON gr.game_id = gl.id
        WHERE gl.league_level = :lvl
        GROUP BY {group}
        HAVING played = games AND played > 0
        ORDER BY gl.season DESC, gl.season_week DESC{'' if weekly else ', gl.season_subweek DESC'}
        LIMIT 1
    """), {"lvl": int(level)}).mappings().first()
    if not row:
        return None
    return {"season": int(row["season"]), "week": int(row["season_week"]),
            "subweek": str(row["season_subweek"] or ""), "fresh": bool(row["fresh"])}


def games_with_replay(conn, level: int, season: int, week: int, subweek: str = "") -> List[int]:
    sub = " AND gr.season_subweek = :sub" if subweek else ""
    rows = conn.execute(sa_text(f"""
        SELECT gr.game_id FROM game_results gr
        WHERE gr.league_level = :lvl AND gr.season = :season AND gr.season_week = :week{sub}
          AND (gr.play_by_play_z IS NOT NULL OR gr.play_by_play_json IS NOT NULL)
        ORDER BY gr.game_id
    """), {"lvl": int(level), "season": int(season), "week": int(week), "sub": subweek}).all()
    return [int(r[0]) for r in rows]


def collect_candidates(conn, game_ids: List[int]) -> List[Dict[str, Any]]:
    """Every matchup of the given games, as a candidate: its manifest entry, game and teams."""
    out: List[Dict[str, Any]] = []
    for gid in game_ids:
        try:
            game = V.load_game(conn, gid)
        except LookupError:
            continue
        game.pop("jersey_keys", None)
        actions = game.pop("actions")
        teams = {"home": game.get("home"), "away": game.get("away")}
        for entry in V.manifest_entries(V.group_matchups(actions), game):
            out.append({"game_id": gid, "entry": entry, "teams": teams})
    return out


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #

class Post:
    """
    One message type being posted for one league and one moment: knows the
    mode, the route and the log, so the functions below only choose content.
    """

    def __init__(self, conn, kind: str, level: int, force: bool = False):
        discord_config.ensure_tables(conn)
        self.conn, self.kind, self.level, self.force = conn, kind, int(level), bool(force)
        self.key = discord_config.message_key(kind, level)
        self.league = LEAGUES[self.level]
        self.mode = discord_config.mode(conn)
        self.route = discord_config.route(conn, self.key)
        self.settings = discord_config.settings(conn)
        self.when: Dict[str, Any] = {"season": 0, "week": 0, "subweek": ""}

    def blocked(self) -> Optional[Dict[str, Any]]:
        """Why nothing will be posted, before any work is done. None = go ahead."""
        if self.mode == "off":
            return {"status": "off"}
        if not self.route["enabled"]:
            return {"status": "disabled", "reason": "switched off in the admin panel"}
        if self.mode == "live" and not self.route["channel_id"]:
            return {"status": "not_routed", "reason": "no channel chosen in the admin panel"}
        return None

    def at(self, season: int, week: int, subweek: str = "") -> "Post":
        self.when = {"season": int(season), "week": int(week), "subweek": str(subweek or "")}
        return self

    def done(self, ref: str = "") -> bool:
        """Whether this (or this part of it) has already gone out."""
        if self.force:
            return False
        row = self.conn.execute(sa_text("""
            SELECT status FROM discord_posts
            WHERE kind = :kind AND league_level = :lvl AND season = :season
              AND season_week = :week AND season_subweek = :sub AND ref = :ref
        """), {"kind": self.kind, "lvl": self.level, "ref": ref, "season": self.when["season"],
               "week": self.when["week"], "sub": self.when["subweek"]}).first()
        return bool(row) and row[0] in ("posted", "skipped")

    def record(self, status: str, ref: str = "", message_id: Optional[str] = None, detail: str = "") -> None:
        """Write the log. Dry runs leave no trace, so going live afterwards still posts."""
        if self.mode != "live":
            return
        self.conn.execute(sa_text("""
            INSERT INTO discord_posts
                (kind, league_level, season, season_week, season_subweek, ref, status, channel_id, message_id, detail)
            VALUES (:kind, :lvl, :season, :week, :sub, :ref, :status, :cid, :mid, :detail)
            AS new_row ON DUPLICATE KEY UPDATE
                status = new_row.status, channel_id = new_row.channel_id,
                message_id = new_row.message_id, detail = new_row.detail
        """), {"kind": self.kind, "lvl": self.level, "ref": ref[:64], "season": self.when["season"],
               "week": self.when["week"], "sub": self.when["subweek"], "status": status,
               "cid": self.route["channel_id"], "mid": message_id, "detail": (detail or "")[:2000]})
        self.conn.commit()

    def send(self, content: str, files: Optional[List[File]] = None, ref: str = "", detail: str = "") -> bool:
        """Post one message (or log it in a dry run). Returns whether it really went out."""
        if self.mode != "live":
            logger.info("discord dry run -> %s (%s): %s\n%s", self.key,
                        self.route["channel_name"] or self.route["channel_id"] or "NO CHANNEL CHOSEN",
                        discord_client.describe(content, files), content)
            return False
        try:
            message_id = discord_client.send(self.route["channel_id"], content, files)
        except discord_client.DiscordError as e:
            self.record("failed", ref, detail=str(e))
            raise
        logger.info("discord post -> %s: %s, message %s", self.key, discord_client.describe(content, files), message_id)
        self.record("posted", ref, message_id, detail)
        return True

    def skip(self, reason: str, remember: bool = True) -> Dict[str, Any]:
        if remember:
            self.record("skipped", detail=reason)
        return {"status": "skipped", "reason": reason, **self.when}

    def result(self, sent: bool, **extra) -> Dict[str, Any]:
        return {"status": "posted" if sent else self.mode, **extra, **self.when}

    def card(self, kind: str, data: Dict[str, Any], name: str) -> Optional[File]:
        """A drawn card as an attachment. None in a dry run without a clip service."""
        if not clip_client.configured():
            if self.mode == "live":
                raise clip_client.ClipError("CLIP_SERVICE_URL and CLIP_SERVICE_TOKEN must both be set to post cards")
            return None
        return (f"{name}.png", clip_client.render_card(kind, data), "image/png")


def _files(*cards: Optional[File]) -> List[File]:
    return [c for c in cards if c]


def _resolve(conn, level: int, weekly: bool, season: Optional[int], week: Optional[int],
             subweek: Optional[str]) -> Optional[Dict[str, Any]]:
    """The subweek or week to post about: the one named, else the latest complete one."""
    if week:
        if not season:
            season = conn.execute(sa_text(
                "SELECT MAX(season) FROM game_results WHERE league_level = :lvl"), {"lvl": level}).scalar()
        if not season:
            return None
        return {"season": int(season), "week": int(week), "subweek": "" if weekly else str(subweek or "").lower(),
                "fresh": True}
    return latest_complete(conn, level, weekly)


def _open(conn, kind: str, level: int, *, weekly: bool, season: Optional[int], week: Optional[int],
          subweek: Optional[str] = None, force: bool = False) -> Tuple[Optional[Post], Optional[Dict[str, Any]]]:
    """Start a game-calendar post: (post, None) to go ahead, or (None, why not)."""
    if level not in LEAGUES:
        raise ValueError("league level must be 9 (MLB) or 3 (college)")
    post = Post(conn, kind, level, force)
    stop = post.blocked()
    if stop:
        return None, stop
    when = _resolve(conn, level, weekly, season, week, subweek)
    if not when or (not weekly and not when["subweek"]):
        return None, {"status": "skipped", "reason": f"no finished {'week' if weekly else 'subweek'}"}
    post.at(when["season"], when["week"], when["subweek"])
    if not when["fresh"] and not force:
        return None, {"status": "skipped", "reason": f"the latest finished games are over {FRESH_HOURS} hours old", **post.when}
    if post.done():
        return None, {"status": "skipped", "reason": "already posted", **post.when}
    return post, None


# --------------------------------------------------------------------------- #
# Clips
# --------------------------------------------------------------------------- #

def _post_compilation(post: Post, picks: List[Dict[str, Any]], *, heading: str, final_title: str,
                      final_subtitle: str, home_run: bool, max_seconds: int, file_name: str) -> Dict[str, Any]:
    if not picks:
        return post.skip("nothing to show")
    items = []
    for c in picks:
        title, subtitle = card_for(c)
        items.append(clip_client.clip_item(c["game_id"], c["entry"]["n"], title=title, subtitle=subtitle,
                                           field_tail_ms=HOME_RUN_TAIL_MS if home_run else None))
    clip = None
    if clip_client.configured():
        clip = clip_client.render_clip(items, final={"title": final_title, "subtitle": final_subtitle},
                                       max_seconds=max_seconds)
        picks = picks[:clip["items"]]           # the length cap may have dropped the tail
    elif post.mode == "live":
        raise clip_client.ClipError("CLIP_SERVICE_URL and CLIP_SERVICE_TOKEN must both be set to post clips")
    lines = [f"**{heading}**"] + [line_for(c, post.league, i + 1, home_run) for i, c in enumerate(picks)]
    seconds = round(clip["seconds"], 1) if clip else None
    sent = post.send("\n".join(lines), [(file_name, clip["mp4"], "video/mp4")] if clip else [],
                     detail=f"{len(picks)} plays, {seconds} s")
    return post.result(sent, plays=len(picks), clip_seconds=seconds,
                       clip_kb=len(clip["mp4"]) // 1024 if clip else None)


def post_home_runs(conn, level: int, *, season: Optional[int] = None, week: Optional[int] = None,
                   subweek: Optional[str] = None, force: bool = False, limit: Optional[int] = None) -> Dict[str, Any]:
    """The home-run compilation for a subweek."""
    post, stop = _open(conn, "home_runs", level, weekly=False, season=season, week=week, subweek=subweek, force=force)
    if not post:
        return stop
    w = post.when
    picks = pick_home_runs(collect_candidates(conn, games_with_replay(conn, level, w["season"], w["week"], w["subweek"])),
                           limit or post.settings["home_run_limit"])
    name, label = post.league["name"], f"Week {w['week']}{w['subweek'].upper()}"
    return _post_compilation(post, picks, heading=f"{name} home runs · {label}", final_title=f"{name} home runs",
                             final_subtitle=label, home_run=True, max_seconds=HOME_RUN_MAX_SECONDS,
                             file_name=f"{name.lower()}-home-runs-w{w['week']}{w['subweek']}.mp4")


def post_weekly_reel(conn, level: int, *, season: Optional[int] = None, week: Optional[int] = None,
                     force: bool = False, limit: Optional[int] = None, **_) -> Dict[str, Any]:
    """The plays-of-the-week reel."""
    post, stop = _open(conn, "weekly_reel", level, weekly=True, season=season, week=week, force=force)
    if not post:
        return stop
    w = post.when
    picks = pick_reel(collect_candidates(conn, games_with_replay(conn, level, w["season"], w["week"])),
                      limit or post.settings["reel_limit"], post.settings["reel_per_game"])
    name, label = post.league["name"], f"Week {w['week']}"
    return _post_compilation(post, picks, heading=f"{name} plays of the week · {label}",
                             final_title=f"{name} plays of the week", final_subtitle=label, home_run=False,
                             max_seconds=REEL_MAX_SECONDS, file_name=f"{name.lower()}-plays-of-the-week-w{w['week']}.mp4")


# --------------------------------------------------------------------------- #
# Weekly cards
# --------------------------------------------------------------------------- #

def _post_leaders(conn, level: int, worst: bool, season, week, force) -> Dict[str, Any]:
    post, stop = _open(conn, "slumps" if worst else "leaders", level, weekly=True, season=season, week=week, force=force)
    if not post:
        return stop
    w, name = post.when, post.league["name"]
    cards = discord_cards.leader_cards(conn, level, w["season"], w["week"], name, worst)
    if not cards:
        return post.skip("no box scores for that week")
    files = _files(*(post.card("leaders", data, f"{name.lower()}-{'slumping-' if worst else ''}{which}-w{w['week']}")
                     for which, data in cards))
    heading = f"**{name} {'slumps' if worst else 'hitters and pitchers'} of the week · Week {w['week']}**"
    return post.result(post.send(heading, files, detail=f"{len(cards)} cards"), cards=len(cards))


def post_leaders(conn, level: int, *, season=None, week=None, force: bool = False, **_) -> Dict[str, Any]:
    """The week's best hitters and pitchers: two cards in one post."""
    return _post_leaders(conn, level, False, season, week, force)


def post_slumps(conn, level: int, *, season=None, week=None, force: bool = False, **_) -> Dict[str, Any]:
    """The week's slumping hitters and roughest pitchers: two cards in one post."""
    return _post_leaders(conn, level, True, season, week, force)


def post_hot_cold(conn, level: int, *, season=None, week=None, force: bool = False, **_) -> Dict[str, Any]:
    post, stop = _open(conn, "hot_cold", level, weekly=True, season=season, week=week, force=force)
    if not post:
        return stop
    w, name = post.when, post.league["name"]
    data = discord_cards.hot_cold(conn, level, w["season"], w["week"], name)
    if not data:
        return post.skip("too few games played")
    files = _files(post.card("hot_cold", data, f"{name.lower()}-hot-cold-w{w['week']}"))
    return post.result(post.send(f"**{name} hot and cold · Week {w['week']}**", files), cards=1)


def post_standings(conn, level: int = 9, *, season=None, week=None, force: bool = False, **_) -> Dict[str, Any]:
    post, stop = _open(conn, "standings", level, weekly=True, season=season, week=week, force=force)
    if not post:
        return stop
    w, name = post.when, post.league["name"]
    data = discord_cards.standings(conn, w["season"], w["week"], name)
    if not data:
        return post.skip("not a regular-season week")
    files = _files(post.card("standings", data, f"{name.lower()}-standings-w{w['week']}"))
    return post.result(post.send(f"**{name} standings and playoff odds · through week {w['week']}**", files), cards=1)


# --------------------------------------------------------------------------- #
# Signings and recruiting
# --------------------------------------------------------------------------- #

def post_signings(conn, level: int = 9, *, force: bool = False, **_) -> Dict[str, Any]:
    """
    Free-agent signings of the last week that have not been announced: a card
    each for the big ones, one round-up for the rest.
    """
    post = Post(conn, "signings", level, force)
    stop = post.blocked()
    if stop:
        return stop
    fresh = []
    for s in discord_cards.recent_signings(conn):
        post.at(s["league_year_id"], s["closed_week"] or 0)
        if not post.done(str(s["auction_id"])):
            fresh.append(s)
    if not fresh:
        return {"status": "skipped", "reason": "no new signings"}
    teams = discord_cards.load_teams(conn, 9)
    people = discord_cards.load_players(conn, [s["player_id"] for s in fresh],
                                        {int(s["player_id"]): teams.get(int(s["team_id"]), {}) for s in fresh})
    fresh = [s for s in fresh if int(s["player_id"]) in people and int(s["team_id"]) in teams]
    floor = post.settings["signing_min_value"]
    big = [s for s in fresh if float(s["total_value"] or 0) >= floor]
    rest = [s for s in fresh if s not in big]
    sent = False
    for s in big:
        player, team = people[int(s["player_id"])], teams[int(s["team_id"])]
        data = discord_cards.signing_card(s, player, team, post.league["name"])
        post.at(s["league_year_id"], s["closed_week"] or 0)
        years = data["years"]
        text = f"**{player['name']}** signs with the {team['city']} {team['nick']}: " \
               f"{years} year{'' if years == 1 else 's'}, {discord_cards._money(data['total'])}"
        sent = post.send(text, _files(post.card("signing", data, f"signing-{s['auction_id']}")),
                         ref=str(s["auction_id"]), detail=player["name"]) or sent
    if rest:
        cards = discord_cards.signing_list_cards(rest, people, teams, post.league["name"])
        files = _files(*(post.card("list", data, f"signings-{i + 1}") for i, data in enumerate(cards)))
        post.at(rest[0]["league_year_id"], rest[0]["closed_week"] or 0)
        sent = post.send(f"**{post.league['name']} signings**", files, ref=f"roundup:{rest[0]['auction_id']}",
                         detail=f"{len(rest)} signings") or sent
        for s in rest:                           # each is now announced
            post.at(s["league_year_id"], s["closed_week"] or 0).record("posted", str(s["auction_id"]), detail="in the round-up")
    return {"status": "posted" if sent else post.mode, "cards": len(big), "in_roundup": len(rest)}


def _recruiting_week(conn, kind: str, force: bool) -> Tuple[Optional[Post], Any]:
    post = Post(conn, kind, 3, force)
    stop = post.blocked()
    if stop:
        return None, stop
    when = discord_cards.latest_recruiting_week(conn)
    if not when:
        return None, {"status": "skipped", "reason": "no finished recruiting week"}
    post.at(when["league_year_id"], when["week"])
    return post, when


def post_commits(conn, level: int = 3, *, force: bool = False, **_) -> Dict[str, Any]:
    """
    The latest recruiting week's commitments: a card for each headline
    recruit (ten to a message), then the commitments-this-week round-up.
    """
    post, when = _recruiting_week(conn, "commits", force)
    if not post:
        return when
    if post.done("roundup"):
        return {"status": "skipped", "reason": "already posted", **post.when}
    commits = discord_cards.week_commitments(conn, when["league_year_id"], when["week"])
    if not commits:
        return post.skip("no commitments")
    teams = discord_cards.load_teams(conn, 3)
    stars = post.settings["commit_min_stars"]
    heads = [c for c in commits if int(c["star_rating"] or 0) >= stars]
    rest = [c for c in commits if c not in heads]
    shown = heads + rest[:discord_cards.LIST_ROWS * discord_cards.LIST_CARDS]
    people = discord_cards.load_players(conn, [c["player_id"] for c in shown],
                                        {int(c["player_id"]): teams.get(int(c["team_id"]), {}) for c in shown})
    heads = [c for c in heads if int(c["player_id"]) in people and int(c["team_id"]) in teams]
    sent = False
    label = f"{when['year']} recruiting · Week {when['week']}"
    for i in range(0, len(heads), discord_client.MAX_FILES):
        ref = f"heads:{i // discord_client.MAX_FILES}"
        if post.done(ref):
            continue
        chunk = heads[i:i + discord_client.MAX_FILES]
        lines = [f"**College commitments · {label}**"] if i == 0 else []
        lines += [f"{'★' * int(c['star_rating'])} **{people[int(c['player_id'])]['name']}** → "
                  f"{teams[int(c['team_id'])]['name']}" for c in chunk]
        files = _files(*(post.card("commit", discord_cards.commit_card(
            c, people[int(c["player_id"])], teams[int(c["team_id"])], when["year"]), f"commit-{c['player_id']}")
            for c in chunk))
        sent = post.send("\n".join(lines), files, ref=ref, detail=f"{len(chunk)} headline recruits") or sent
    cards = discord_cards.commit_list_cards(rest, commits, people, teams, when["week"], when["year"])
    files = _files(*(post.card("list", data, f"commitments-w{when['week']}-{i + 1}") for i, data in enumerate(cards)))
    text = f"**{len(commits)} commitments this week · {label}**" if rest or not heads else f"**{label}**: no other commitments"
    sent = post.send(text, files, ref="roundup", detail=f"{len(commits)} commitments, {len(heads)} headline") or sent
    return post.result(sent, commitments=len(commits), headline=len(heads))


def post_classes(conn, level: int = 3, *, force: bool = False, **_) -> Dict[str, Any]:
    post, when = _recruiting_week(conn, "classes", force)
    if not post:
        return when
    if post.done():
        return {"status": "skipped", "reason": "already posted", **post.when}
    data = discord_cards.class_rankings(conn, when["league_year_id"], when["year"])
    if not data:
        return post.skip("too few classes", remember=False)
    files = _files(post.card("classes", data, f"recruiting-classes-w{when['week']}"))
    return post.result(post.send(f"**Top recruiting classes · after week {when['week']}**", files), cards=1)


# --------------------------------------------------------------------------- #
# Everything that is due
# --------------------------------------------------------------------------- #

POSTERS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "home_runs": post_home_runs, "weekly_reel": post_weekly_reel, "leaders": post_leaders,
    "slumps": post_slumps, "hot_cold": post_hot_cold, "standings": post_standings,
    "signings": post_signings, "commits": post_commits, "classes": post_classes,
}


def _draft_poster(kind: str) -> Callable[..., Dict[str, Any]]:
    """The draft's messages live in services/discord_draft.py (which imports
    this module), so they are looked up when called."""
    def poster(conn, level: int = 9, *, force: bool = False, **_) -> Dict[str, Any]:
        from services import discord_draft
        return discord_draft.DRAFT_POSTERS[kind](conn, level, force=force)
    return poster


POSTERS.update({kind: _draft_poster(kind) for kind in ("draft_picks", "draft_rounds", "draft_classes")})


def post_one(conn, key: str, *, season: Optional[int] = None, week: Optional[int] = None,
             subweek: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Post one message from the catalogue, by its key (e.g. ``mlb_home_runs``)."""
    entry = next((m for m in discord_config.catalogue() if m["key"] == key), None)
    if not entry:
        raise ValueError(f"unknown message '{key}'")
    return POSTERS[entry["kind"]](conn, entry["level"], season=season, week=week, subweek=subweek, force=force)


def post_due(engine, keys: Optional[List[str]] = None, *, season: Optional[int] = None, week: Optional[int] = None,
             subweek: Optional[str] = None, force: bool = False,
             log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """
    Post every message that is due and has not gone out (or just ``keys``).
    One message failing does not stop the others; the failures are returned
    under ``failed``.
    """
    out: Dict[str, Any] = {"results": {}, "failed": []}
    for entry in discord_config.catalogue():
        if keys and entry["key"] not in keys:
            continue
        try:
            with engine.connect() as conn:
                res = post_one(conn, entry["key"], season=season, week=week, subweek=subweek, force=force)
        except Exception as e:  # noqa: BLE001 - reported per message
            res = {"status": "failed", "error": str(e)}
            out["failed"].append(entry["key"])
            logger.warning("discord: %s failed: %s", entry["key"], e)
        out["results"][entry["key"]] = res
        if log:
            log(f"{entry['key']}: {res}")
    return out
