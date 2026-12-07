# services/discord_config.py
"""
What the bot posts and where: the message catalogue, and the routing and
settings an admin edits at /admin (Discord). Stored in three small tables,
created on first use:

  discord_routes    one row per message: on/off and the channel or thread
  discord_settings  the mode and the thresholds
  discord_posts     what was posted (or failed), so nothing posts twice
"""

import json
from typing import Any, Dict, List, Optional

from sqlalchemy import text as sa_text

from services import discord_client

# level -> (key prefix, name shown on posts)
LEAGUES: Dict[int, Dict[str, str]] = {
    9: {"prefix": "mlb", "name": "MLB", "label": "MLB", "game_path": "/mlb/game"},
    3: {"prefix": "college", "name": "CBL", "label": "College", "game_path": "/collegebaseball/game"},
}

# kind -> (label, when it posts, what it is, levels)
_KINDS: List[Dict[str, Any]] = [
    {"kind": "home_runs", "label": "Home runs", "when": "After each subweek", "levels": (9, 3),
     "description": "A clip of the subweek's best home runs."},
    {"kind": "weekly_reel", "label": "Plays of the week", "when": "After each week", "levels": (9, 3),
     "description": "A highlight reel of the week's biggest plays, at most two from one game."},
    {"kind": "leaders", "label": "Hitters and pitchers of the week", "when": "After each week", "levels": (9, 3),
     "description": "Two cards: the five best hitters (OPS, regulars only) and the five best pitchers (summed game score)."},
    {"kind": "slumps", "label": "Slumping hitters and pitchers", "when": "After each week", "levels": (9, 3),
     "description": "Two cards: the five regulars who cost their teams the most runs at the plate, and the five roughest weeks on the mound."},
    {"kind": "hot_cold", "label": "Hot and cold teams", "when": "After each week", "levels": (9, 3),
     "description": "The five hottest and five coldest teams over their last ten games."},
    {"kind": "standings", "label": "Standings and playoff odds", "when": "After each regular-season week", "levels": (9,),
     "description": "Division standings with each team's chance of making the playoffs."},
    {"kind": "signings", "label": "Free-agent signings", "when": "When signings happen", "levels": (9,),
     "description": "A card for each signing at or above the value threshold; the rest go on one round-up card."},
    {"kind": "commits", "label": "Recruiting commitments", "when": "After each recruiting week", "levels": (3,),
     "description": "A card for each recruit at or above the star threshold; the rest go on a commitments-this-week card."},
    {"kind": "classes", "label": "Recruiting class rankings", "when": "After each recruiting week", "levels": (3,),
     "description": "The top eight classes, ranked by the average of each school's five best recruits."},
    {"kind": "draft_picks", "label": "Draft picks", "when": "As each pick of the first rounds is made", "levels": (9,),
     "description": "A card for each pick of the announced rounds (the first two unless the draft's settings say otherwise)."},
    {"kind": "draft_rounds", "label": "Draft round round-ups", "when": "When each later round finishes", "levels": (9,),
     "description": "Every pick of a finished round, for the rounds that are not announced pick by pick."},
    {"kind": "draft_classes", "label": "Draft classes", "when": "When the last pick is made", "levels": (9,),
     "description": "Each club's whole draft class, one message a club."},
]


def message_key(kind: str, level: int) -> str:
    return f"{LEAGUES[int(level)]['prefix']}_{kind}"


def catalogue() -> List[Dict[str, Any]]:
    """Every message the bot can post, in the order the admin page lists them."""
    out = []
    for level in (9, 3):
        for k in _KINDS:
            if level in k["levels"]:
                out.append({"key": message_key(k["kind"], level), "kind": k["kind"], "level": level,
                            "league": LEAGUES[level]["label"], "label": k["label"], "when": k["when"],
                            "description": k["description"]})
    return out


MESSAGE_KEYS = tuple(m["key"] for m in catalogue())

SETTING_DEFAULTS: Dict[str, Any] = {
    "mode": None,                       # None = follow DISCORD_MODE
    "signing_min_value": 20_000_000,    # total contract value that earns a signing its own card
    "commit_min_stars": 4,              # stars that earn a commitment its own card
    "home_run_limit": 10,
    "reel_limit": 10,
    "reel_per_game": 2,
}
_SETTING_RANGES = {"signing_min_value": (0, 10**10), "commit_min_stars": (1, 5), "home_run_limit": (1, 15),
                   "reel_limit": (1, 15), "reel_per_game": (1, 5)}

_TABLES = (
    """
    CREATE TABLE IF NOT EXISTS discord_routes (
        message_key  VARCHAR(40) NOT NULL,
        enabled      TINYINT(1) NOT NULL DEFAULT 1,
        guild_id     VARCHAR(32) NULL,
        channel_id   VARCHAR(32) NULL,
        channel_name VARCHAR(160) NULL,
        updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (message_key)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS discord_settings (
        setting_key   VARCHAR(40) NOT NULL,
        setting_value TEXT NULL,
        updated_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (setting_key)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS discord_posts (
        id             INT NOT NULL AUTO_INCREMENT,
        kind           VARCHAR(32) NOT NULL,
        league_level   INT NOT NULL,
        season         INT NOT NULL,
        season_week    INT NOT NULL,
        season_subweek VARCHAR(4) NOT NULL DEFAULT '',
        ref            VARCHAR(64) NOT NULL DEFAULT '',
        status         VARCHAR(16) NOT NULL,
        channel_id     VARCHAR(32) NULL,
        message_id     VARCHAR(32) NULL,
        detail         TEXT NULL,
        created_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at     TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        PRIMARY KEY (id),
        UNIQUE KEY uq_discord_posts (kind, league_level, season, season_week, season_subweek, ref)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
)


_ensured = False


def ensure_tables(conn) -> None:
    """Create the tables if they are missing. Runs once per process: DDL commits the caller's transaction."""
    global _ensured
    if _ensured:
        return
    for ddl in _TABLES:
        conn.execute(sa_text(ddl))
    _ensured = True


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #

def settings(conn) -> Dict[str, Any]:
    out = dict(SETTING_DEFAULTS)
    for key, value in conn.execute(sa_text("SELECT setting_key, setting_value FROM discord_settings")).all():
        if key in out:
            try:
                out[key] = json.loads(value) if value is not None else None
            except ValueError:
                pass
    return out


def clean_settings(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a settings patch. Raises ValueError naming the first bad value."""
    out: Dict[str, Any] = {}
    for key, value in (patch or {}).items():
        if key not in SETTING_DEFAULTS:
            raise ValueError(f"unknown setting '{key}'")
        if key == "mode":
            if value in ("", None, "env"):
                out[key] = None
            elif value in discord_client.MODES:
                out[key] = value
            else:
                raise ValueError("mode must be off, dry_run, live, or blank to follow DISCORD_MODE")
            continue
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a whole number") from None
        low, high = _SETTING_RANGES[key]
        if not low <= number <= high:
            raise ValueError(f"{key} must be between {low} and {high}")
        out[key] = number
    return out


def save_settings(conn, patch: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in clean_settings(patch).items():
        conn.execute(sa_text("""
            INSERT INTO discord_settings (setting_key, setting_value) VALUES (:k, :v)
            AS new_row ON DUPLICATE KEY UPDATE setting_value = new_row.setting_value
        """), {"k": key, "v": json.dumps(value)})
    conn.commit()
    return settings(conn)


def mode(conn) -> str:
    """The mode in force: the admin panel's choice, else DISCORD_MODE."""
    chosen = settings(conn).get("mode")
    return chosen if chosen in discord_client.MODES else discord_client.env_mode()


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

def routes(conn) -> Dict[str, Dict[str, Any]]:
    """Every message's route. A message with no saved row is on, with no channel."""
    out = {key: {"enabled": True, "guild_id": None, "channel_id": None, "channel_name": None, "updated_at": None}
           for key in MESSAGE_KEYS}
    rows = conn.execute(sa_text(
        "SELECT message_key, enabled, guild_id, channel_id, channel_name, updated_at FROM discord_routes")).mappings().all()
    for r in rows:
        if r["message_key"] in out:
            out[r["message_key"]] = {"enabled": bool(r["enabled"]), "guild_id": r["guild_id"],
                                     "channel_id": r["channel_id"], "channel_name": r["channel_name"],
                                     "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None}
    return out


def route(conn, key: str) -> Dict[str, Any]:
    return routes(conn)[key]


def save_route(conn, key: str, *, enabled: bool, channel_id: Optional[str],
               channel_name: Optional[str] = None, guild_id: Optional[str] = None) -> Dict[str, Any]:
    if key not in MESSAGE_KEYS:
        raise ValueError(f"unknown message '{key}'")
    channel_id = (str(channel_id).strip() if channel_id else None) or None
    if channel_id and not (channel_id.isdigit() and 15 <= len(channel_id) <= 22):
        raise ValueError("a channel id is 15 to 22 digits")
    conn.execute(sa_text("""
        INSERT INTO discord_routes (message_key, enabled, guild_id, channel_id, channel_name)
        VALUES (:k, :e, :g, :c, :n)
        AS new_row ON DUPLICATE KEY UPDATE enabled = new_row.enabled, guild_id = new_row.guild_id,
            channel_id = new_row.channel_id, channel_name = new_row.channel_name
    """), {"k": key, "e": 1 if enabled else 0, "g": guild_id if channel_id else None, "c": channel_id,
           "n": (channel_name or "")[:160] or None if channel_id else None})
    conn.commit()
    return route(conn, key)


# --------------------------------------------------------------------------- #
# The post log
# --------------------------------------------------------------------------- #

def recent_posts(conn, limit: int = 50, kind: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = [], {"n": max(1, min(int(limit), 200))}
    if kind:
        where.append("kind = :kind")
        params["kind"] = kind
    if status:
        where.append("status = :status")
        params["status"] = status
    rows = conn.execute(sa_text(f"""
        SELECT id, kind, league_level, season, season_week, season_subweek, ref, status, channel_id,
               message_id, detail, created_at, updated_at
        FROM discord_posts {('WHERE ' + ' AND '.join(where)) if where else ''}
        ORDER BY updated_at DESC, id DESC LIMIT :n
    """), params).mappings().all()
    out = []
    for r in rows:
        level = int(r["league_level"])
        out.append({**{k: r[k] for k in ("id", "kind", "season", "season_week", "season_subweek", "ref", "status",
                                         "channel_id", "message_id", "detail")},
                    "league_level": level,
                    "message_key": message_key(r["kind"], level) if level in LEAGUES else r["kind"],
                    "created_at": r["created_at"].isoformat() if r["created_at"] else None,
                    "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None})
    return out


def last_posts(conn) -> Dict[str, Dict[str, Any]]:
    """The most recent log row for each message, keyed by message key."""
    out: Dict[str, Dict[str, Any]] = {}
    for post in recent_posts(conn, 200):
        out.setdefault(post["message_key"], post)
    return out
