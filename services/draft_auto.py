# services/draft_auto.py
"""
The draft's automation: what a club's automatic pick is, how long each pick
has, and when the draft stops for the day.

A club's automatic pick is, in order:

  1. its board   the first player still available on its ordered list
                 (``draft_player_queue``). The board overrides everything.
  2. its plan    the best player who fills a need the plan still has open
                 ("2 middle infielders, 1 corner outfielder, 4 starters").
  3. the best player available.

"Best" is always the club's own scouts' view: the ratings and potentials it
is shown, never the true ones. A need is ranked by the rating for that need,
so a reliever is ranked by his relief rating and a starter by his starting
rating.

An automatic pick is made at once for a club on autopilot (its own switch,
an owner-less club, or the admin's "automate all"), and when the clock runs
out for anyone else.

The clock depends on the round (5 minutes in round 1, 3 minutes in rounds 2
and 3, 90 seconds after), and the draft pauses at the end of each draft day
(rounds 1-2, 3-5, 6-20) until the calendar or an admin starts the next.

Tables (migrations/season2_draft_autopilot.sql): ``draft_plans`` and
``draft_settings``. Without them the draft runs as it did before.
"""

import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from services.scouting_board import shown_number

log = logging.getLogger("app")


# ---------------------------------------------------------------------------
# Settings: the clock and the draft days (pure)
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS: Dict[str, Any] = {
    "clock": {"1": 300, "2": 180, "3": 180},   # seconds per pick, by round
    "clock_default": 90,                        # every other round
    "days": [[1, 2], [3, 5], [6, 20]],          # first and last round of each day
    "announce_rounds": 2,                       # rounds whose picks are posted one by one
    "automate_all": False,
    "day_break": False,                         # paused between two draft days
}
MIN_CLOCK, MAX_CLOCK = 10, 3600


def normalize_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Settings with every key present and every value in range."""
    raw = raw if isinstance(raw, dict) else {}
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    clock = raw.get("clock")
    if isinstance(clock, dict):
        out["clock"] = {}
        for rnd, seconds in clock.items():
            try:
                out["clock"][str(int(rnd))] = max(MIN_CLOCK, min(MAX_CLOCK, int(seconds)))
            except (TypeError, ValueError):
                raise ValueError("clock must map a round number to seconds")
    if raw.get("clock_default") is not None:
        out["clock_default"] = max(MIN_CLOCK, min(MAX_CLOCK, int(raw["clock_default"])))
    days = raw.get("days")
    if days is not None:
        cleaned, expected = [], 1
        for day in days:
            if (not isinstance(day, (list, tuple)) or len(day) != 2
                    or int(day[0]) != expected or int(day[1]) < int(day[0])):
                raise ValueError("days must be consecutive [first round, last round] pairs starting at round 1")
            cleaned.append([int(day[0]), int(day[1])])
            expected = int(day[1]) + 1
        if not cleaned:
            raise ValueError("days cannot be empty")
        out["days"] = cleaned
    if raw.get("announce_rounds") is not None:
        out["announce_rounds"] = max(0, int(raw["announce_rounds"]))
    out["automate_all"] = bool(raw.get("automate_all", False))
    out["day_break"] = bool(raw.get("day_break", False))
    return out


def clock_seconds(settings: Dict[str, Any], round_num: int) -> int:
    """How long a club has for a pick in this round."""
    return int(settings["clock"].get(str(int(round_num)), settings["clock_default"]))


def day_of_round(settings: Dict[str, Any], round_num: int) -> int:
    """The draft day (1-based) a round belongs to. Rounds past the last day's
    end stay on the last day."""
    for index, (_first, last) in enumerate(settings["days"]):
        if int(round_num) <= last:
            return index + 1
    return len(settings["days"])


def starts_new_day(settings: Dict[str, Any], round_num: int) -> bool:
    """Whether the draft stops before this round until the next day begins."""
    return any(int(round_num) == first and index > 0
               for index, (first, _last) in enumerate(settings["days"]))


# ---------------------------------------------------------------------------
# Plans (pure)
# ---------------------------------------------------------------------------

FIELD = ("c", "fb", "sb", "tb", "ss", "lf", "cf", "rf")

# need -> (label, positions it is rated at, whether it is a pitching need)
GROUPS: Dict[str, Tuple[str, Tuple[str, ...], bool]] = {
    "SP":  ("Starting pitcher", ("sp",), True),
    "RP":  ("Relief pitcher", ("rp",), True),
    "P":   ("Any pitcher", ("sp", "rp"), True),
    "C":   ("Catcher", ("c",), False),
    "1B":  ("First base", ("fb",), False),
    "2B":  ("Second base", ("sb",), False),
    "3B":  ("Third base", ("tb",), False),
    "SS":  ("Shortstop", ("ss",), False),
    "LF":  ("Left field", ("lf",), False),
    "CF":  ("Center field", ("cf",), False),
    "RF":  ("Right field", ("rf",), False),
    "MI":  ("Middle infield", ("sb", "ss"), False),
    "CI":  ("Corner infield", ("fb", "tb"), False),
    "IF":  ("Any infield", ("fb", "sb", "tb", "ss"), False),
    "COF": ("Corner outfield", ("lf", "rf"), False),
    "OF":  ("Any outfield", ("lf", "cf", "rf"), False),
    "BAT": ("Any position player", FIELD + ("dh",), False),
}
AGE_LEANS = ("any", "younger", "older")
SOURCES = ("any", "college", "hs")
MAX_TARGETS = 24
MAX_AVOID = 200
MAX_BOARD = 300
FIT_MARGIN = 5.0      # a position player plays a spot rated within this of his best
AGE_POINTS = 1.5      # rating points a year of age is worth under an age lean

# The potentials that say how good a prospect could become, by player type.
# A position player's pitching potentials (and the reverse) say nothing.
POSITION_POTENTIALS = ("contact", "power", "eye", "discipline", "speed", "fieldreact", "fieldcatch",
                       "fieldspot", "throwacc", "throwpower", "baserunning", "basereaction")
PITCHER_POTENTIALS = ("pthrowpower", "pgencontrol", "psequencing", "pendurance", "pickoff")


def potential_keys(pitcher: bool, potentials: Dict[str, Any]) -> List[str]:
    """The potentials that count for a player: his type's abilities, and
    for a pitcher every pitch he throws."""
    if not pitcher:
        return [f"{name}_pot" for name in POSITION_POTENTIALS]
    return ([f"{name}_pot" for name in PITCHER_POTENTIALS]
            + sorted(k for k in potentials if k.startswith("pitch") and k.endswith("_pot")))


DEFAULT_PLAN: Dict[str, Any] = {"targets": [], "lean": 0, "age": "any", "source": "any", "avoid": []}


def normalize_plan(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A plan with every key present. Raises ValueError on a bad one."""
    raw = raw if isinstance(raw, dict) else {}
    targets = []
    for target in raw.get("targets") or []:
        if not isinstance(target, dict) or target.get("group") not in GROUPS:
            raise ValueError(f"unknown need '{(target or {}).get('group') if isinstance(target, dict) else target}'")
        count = int(target.get("count") or 0)
        if count < 0 or count > 40:
            raise ValueError("a need's count must be between 0 and 40")
        if count:
            targets.append({"group": target["group"], "count": count, "ready": bool(target.get("ready"))})
    if len(targets) > MAX_TARGETS:
        raise ValueError(f"a plan holds at most {MAX_TARGETS} needs")
    lean = int(raw.get("lean") or 0)
    if lean < -2 or lean > 2:
        raise ValueError("lean runs from -2 (ready now) to 2 (ceiling)")
    age = raw.get("age") or "any"
    if age not in AGE_LEANS:
        raise ValueError(f"age must be one of {', '.join(AGE_LEANS)}")
    source = raw.get("source") or "any"
    if source not in SOURCES:
        raise ValueError(f"source must be one of {', '.join(SOURCES)}")
    avoid = sorted({int(pid) for pid in raw.get("avoid") or []})
    if len(avoid) > MAX_AVOID:
        raise ValueError(f"a plan avoids at most {MAX_AVOID} players")
    return {"targets": targets, "lean": lean, "age": age, "source": source, "avoid": avoid}


def score_row(player: Dict[str, Any], ready: Optional[List[str]] = None) -> Dict[str, Any]:
    """The few things a club's view of a prospect is ranked on, taken from
    what the club is shown: a rating per position, and one potential figure."""
    bio = player.get("bio") or {}
    pitcher = bio.get("ptype") == "Pitcher"
    shown = player.get("ratings") or {}
    spots = ("sp", "rp") if pitcher else FIELD + ("dh",)
    ratings = {}
    for spot in spots:
        value = shown_number(shown.get(f"{spot}_rating"))
        if value is not None:
            ratings[spot] = value
    shown_potentials = player.get("potentials") or {}
    potentials = [shown_number(shown_potentials.get(key)) for key in potential_keys(pitcher, shown_potentials)]
    potentials = [v for v in potentials if v is not None]
    age = bio.get("age") if bio.get("age") is not None else player.get("age")
    return {
        "player_id": int(player.get("player_id") or player.get("id")),
        "pitcher": pitcher,
        "age": int(age) if age is not None else None,
        "source": player.get("source"),
        "rank": player.get("draft_rank"),
        "ratings": ratings,
        "potential": round(sum(potentials) / len(potentials), 2) if potentials else None,
        "ready": list(ready or []),
    }


def group_rating(row: Dict[str, Any], group: str) -> Optional[float]:
    """A prospect's shown rating for a need: his best at any of its spots."""
    _label, spots, pitching = GROUPS[group]
    if bool(row["pitcher"]) != pitching:
        return None
    values = [row["ratings"][spot] for spot in spots if spot in row["ratings"]]
    return max(values) if values else None


def best_rating(row: Dict[str, Any]) -> Optional[float]:
    return max(row["ratings"].values()) if row["ratings"] else None


def fits(row: Dict[str, Any], target: Dict[str, Any]) -> bool:
    """Whether a prospect fills a need. Any pitcher fills a pitching need (he
    is ranked by that role's rating). A position player fills a need he rates
    within a few points of his best spot at, and a "ready now" need only if
    he already has the experience to play one of its spots."""
    rating = group_rating(row, target["group"])
    if rating is None:
        return False
    if row["pitcher"]:
        return True
    if rating < (best_rating(row) or 0) - FIT_MARGIN:
        return False
    if target.get("ready"):
        return any(spot in row["ready"] for spot in GROUPS[target["group"]][1])
    return True


def plan_score(row: Dict[str, Any], rating: Optional[float], plan: Dict[str, Any]) -> Optional[float]:
    """One number for a prospect at a rating: the rating and the potential
    blended by the plan's lean, moved by its age lean."""
    if rating is None:
        return None
    weight = 0.5 + 0.15 * plan["lean"]
    value = rating if row["potential"] is None else rating * (1 - weight) + row["potential"] * weight
    age = row["age"]
    if age is not None and plan["age"] != "any":
        years = max(17, min(23, age)) - 20
        value += AGE_POINTS * (-years if plan["age"] == "younger" else years)
    return value


def needs_filled(drafted: List[Dict[str, Any]], targets: List[Dict[str, Any]]) -> List[int]:
    """How many of each need the club's picks so far have filled. A pick
    counts once, toward the first need in the plan's order it fills."""
    filled = [0] * len(targets)
    for row in drafted:
        for index, target in enumerate(targets):
            if filled[index] < target["count"] and fits(row, target):
                filled[index] += 1
                break
    return filled


def _order(item: Tuple[float, Dict[str, Any]]):
    score, row = item
    return (-score, row["rank"] if row["rank"] is not None else 10 ** 9, row["player_id"])


def choose(rows: List[Dict[str, Any]], plan: Dict[str, Any], drafted: List[Dict[str, Any]],
           board: List[int], taken: set) -> Optional[Dict[str, Any]]:
    """
    The automatic pick. ``rows`` is the club's view of the pool, ``drafted``
    its own picks so far (same shape, in pick order), ``board`` its ordered
    list, ``taken`` every player already drafted.

    Returns {"player_id", "reason": "board" | "plan" | "best", "group"} or
    None when nobody is left.
    """
    for player_id in board:
        if int(player_id) not in taken:
            return {"player_id": int(player_id), "reason": "board", "group": None}

    avoid = set(plan["avoid"])
    open_rows = [row for row in rows if row["player_id"] not in taken and row["player_id"] not in avoid]
    if plan["source"] != "any":
        from_source = [row for row in open_rows if row["source"] == plan["source"]]
        open_rows = from_source or open_rows
    if not open_rows:
        return None

    filled = needs_filled(drafted, plan["targets"])
    best: Optional[Tuple[Tuple, Dict[str, Any], str]] = None
    for index, target in enumerate(plan["targets"]):
        if filled[index] >= target["count"]:
            continue
        scored = [(plan_score(row, group_rating(row, target["group"]), plan), row)
                  for row in open_rows if fits(row, target)]
        scored = [item for item in scored if item[0] is not None]
        if not scored:
            continue
        top = min(scored, key=_order)
        key = _order(top)
        if best is None or key < best[0]:
            best = (key, top[1], target["group"])
    if best:
        return {"player_id": best[1]["player_id"], "reason": "plan", "group": best[2]}

    scored = [(plan_score(row, best_rating(row), plan), row) for row in open_rows]
    scored = [item for item in scored if item[0] is not None]
    if not scored:
        return None
    return {"player_id": min(scored, key=_order)[1]["player_id"], "reason": "best", "group": None}


def preview(rows: List[Dict[str, Any]], plan: Dict[str, Any], drafted: List[Dict[str, Any]],
            board: List[int], taken: set, count: int) -> List[Dict[str, Any]]:
    """The club's next ``count`` automatic picks if nobody else picked in
    between: what its board and plan would do from here."""
    by_id = {row["player_id"]: row for row in rows}
    drafted, taken, out = list(drafted), set(taken), []
    for _ in range(max(0, count)):
        pick = choose(rows, plan, drafted, board, taken)
        if not pick:
            break
        out.append(pick)
        taken.add(pick["player_id"])
        if pick["player_id"] in by_id:
            drafted.append(by_id[pick["player_id"]])
    return out


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

_INSTALLED = False


def installed(conn) -> bool:
    """Whether the plan and settings tables exist (cached once they do)."""
    global _INSTALLED
    if _INSTALLED:
        return True
    count = conn.execute(text("""
        SELECT COUNT(*) FROM information_schema.tables
        WHERE table_schema = DATABASE() AND table_name IN ('draft_plans', 'draft_settings')
    """)).scalar()
    _INSTALLED = int(count or 0) == 2
    return _INSTALLED


def _require_installed(conn) -> None:
    if not installed(conn):
        raise ValueError("Draft plans are not installed yet (migrations/season2_draft_autopilot.sql)")


def get_settings(conn, league_year_id: int) -> Dict[str, Any]:
    if not installed(conn):
        return normalize_settings(None)
    raw = conn.execute(text(
        "SELECT settings_json FROM draft_settings WHERE league_year_id = :ly"
    ), {"ly": int(league_year_id)}).scalar()
    try:
        return normalize_settings(json.loads(raw) if raw else None)
    except (ValueError, TypeError):
        log.warning("draft settings for year %s are unreadable; using the defaults", league_year_id)
        return normalize_settings(None)


def save_settings(conn, league_year_id: int, changes: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``changes`` into the draft's settings and store them."""
    _require_installed(conn)
    merged = normalize_settings({**get_settings(conn, league_year_id), **(changes or {})})
    conn.execute(text("""
        INSERT INTO draft_settings (league_year_id, settings_json) VALUES (:ly, :js)
        AS new_row ON DUPLICATE KEY UPDATE settings_json = new_row.settings_json
    """), {"ly": int(league_year_id), "js": json.dumps(merged)})
    return merged


def _board_ids(conn, league_year_id: int, org_id: int) -> List[int]:
    return [int(pid) for (pid,) in conn.execute(text("""
        SELECT player_id FROM draft_player_queue
        WHERE league_year_id = :ly AND org_id = :org ORDER BY priority ASC
    """), {"ly": int(league_year_id), "org": int(org_id)}).all()]


def get_plan(conn, league_year_id: int, org_id: int) -> Dict[str, Any]:
    """A club's autopilot switch, plan and board."""
    row = None
    if installed(conn):
        row = conn.execute(text("""
            SELECT autopilot, plan_json, updated_by, updated_at FROM draft_plans
            WHERE league_year_id = :ly AND org_id = :org
        """), {"ly": int(league_year_id), "org": int(org_id)}).mappings().first()
    plan = dict(DEFAULT_PLAN)
    if row and row["plan_json"]:
        try:
            plan = normalize_plan(json.loads(row["plan_json"]))
        except (ValueError, TypeError):
            log.warning("draft plan for org %s year %s is unreadable; using an empty plan", org_id, league_year_id)
    return {
        "org_id": int(org_id),
        "league_year_id": int(league_year_id),
        "installed": installed(conn),
        "autopilot": bool(row["autopilot"]) if row else False,
        "plan": plan,
        "board": _board_ids(conn, league_year_id, org_id),
        "updated_by": row["updated_by"] if row else None,
        "updated_at": (row["updated_at"].isoformat() + "Z") if row and row["updated_at"] else None,
    }


def set_plan(conn, league_year_id: int, org_id: int, *, plan: Optional[Dict[str, Any]] = None,
             autopilot: Optional[bool] = None, board: Optional[List[int]] = None,
             updated_by: Optional[str] = None) -> Dict[str, Any]:
    """Change any of a club's plan, autopilot switch and board. Each is left
    alone when not given. Allowed at any time before the draft is over."""
    _require_installed(conn)
    phase = conn.execute(text(
        "SELECT phase FROM draft_state WHERE league_year_id = :ly"
    ), {"ly": int(league_year_id)}).scalar()
    if phase in ("SIGNING", "COMPLETE"):
        raise ValueError("The picks are over: the draft plan can no longer change")
    current = get_plan(conn, league_year_id, org_id)
    new_plan = normalize_plan(plan) if plan is not None else current["plan"]
    new_autopilot = bool(autopilot) if autopilot is not None else current["autopilot"]
    conn.execute(text("""
        INSERT INTO draft_plans (league_year_id, org_id, autopilot, plan_json, updated_by)
        VALUES (:ly, :org, :auto, :js, :by)
        AS new_row ON DUPLICATE KEY UPDATE autopilot = new_row.autopilot,
            plan_json = new_row.plan_json, updated_by = new_row.updated_by
    """), {"ly": int(league_year_id), "org": int(org_id), "auto": 1 if new_autopilot else 0,
           "js": json.dumps(new_plan), "by": (updated_by or "")[:64] or None})

    if board is not None:
        ordered: List[int] = []
        for pid in board:
            if int(pid) not in ordered:
                ordered.append(int(pid))
        if len(ordered) > MAX_BOARD:
            raise ValueError(f"A board holds at most {MAX_BOARD} players")
        if ordered:
            eligible = set(conn.execute(text(f"""
                SELECT player_id FROM draft_eligible_players
                WHERE league_year_id = :ly AND player_id IN ({', '.join(str(i) for i in ordered)})
            """), {"ly": int(league_year_id)}).scalars().all())
            missing = [pid for pid in ordered if pid not in eligible]
            if missing:
                raise ValueError(f"Not in this draft: {missing}")
        conn.execute(text(
            "DELETE FROM draft_player_queue WHERE league_year_id = :ly AND org_id = :org"
        ), {"ly": int(league_year_id), "org": int(org_id)})
        if ordered:
            conn.execute(text("""
                INSERT INTO draft_player_queue (league_year_id, org_id, player_id, priority)
                VALUES (:ly, :org, :pid, :pri)
            """), [{"ly": int(league_year_id), "org": int(org_id), "pid": pid, "pri": index + 1}
                   for index, pid in enumerate(ordered)])

    if new_autopilot and not current["autopilot"]:
        put_on_clock_now(conn, league_year_id, only_org=int(org_id))
    return get_plan(conn, league_year_id, org_id)


def autopilot_orgs(conn, league_year_id: int) -> List[int]:
    if not installed(conn):
        return []
    return [int(org) for (org,) in conn.execute(text(
        "SELECT org_id FROM draft_plans WHERE league_year_id = :ly AND autopilot = 1"
    ), {"ly": int(league_year_id)}).all()]


def _is_cpu_org(conn, org_id: int) -> bool:
    row = conn.execute(text(
        "SELECT owner_name, gm_name FROM organizations WHERE id = :o"
    ), {"o": int(org_id)}).first()
    return bool(row) and not ((row[0] or "").strip() or (row[1] or "").strip())


def on_autopilot(conn, league_year_id: int, org_id: int,
                 settings: Optional[Dict[str, Any]] = None) -> bool:
    """Whether this club's picks are made for it at once."""
    if _is_cpu_org(conn, org_id):
        return True
    if not installed(conn):
        return False
    settings = settings or get_settings(conn, league_year_id)
    if settings["automate_all"]:
        return True
    return bool(conn.execute(text("""
        SELECT autopilot FROM draft_plans WHERE league_year_id = :ly AND org_id = :org
    """), {"ly": int(league_year_id), "org": int(org_id)}).scalar())


def pick_seconds(conn, league_year_id: int, round_num: int, pick_in_round: int,
                 fallback: int) -> int:
    """Seconds on the clock for one pick: none for a club on autopilot,
    else the round's clock. ``fallback`` is the draft's single clock length,
    used while the settings table does not exist."""
    org_id = conn.execute(text("""
        SELECT current_org_id FROM draft_picks
        WHERE league_year_id = :ly AND `round` = :rnd AND pick_in_round = :pir
    """), {"ly": int(league_year_id), "rnd": int(round_num), "pir": int(pick_in_round)}).scalar()
    if not installed(conn):
        return int(fallback)
    settings = get_settings(conn, league_year_id)
    if org_id is not None and on_autopilot(conn, league_year_id, int(org_id), settings):
        return 0
    return clock_seconds(settings, round_num)


def put_on_clock_now(conn, league_year_id: int, only_org: Optional[int] = None) -> bool:
    """End the wait for the pick on the clock when its club is on autopilot
    (or is ``only_org``, just switched on): the clock then picks for it."""
    state = conn.execute(text("""
        SELECT phase, current_round, current_pick, pick_deadline_at FROM draft_state
        WHERE league_year_id = :ly
    """), {"ly": int(league_year_id)}).mappings().first()
    if not state or state["phase"] != "IN_PROGRESS" or state["pick_deadline_at"] is None:
        return False
    org_id = conn.execute(text("""
        SELECT current_org_id FROM draft_picks
        WHERE league_year_id = :ly AND `round` = :rnd AND pick_in_round = :pir AND player_id IS NULL
    """), {"ly": int(league_year_id), "rnd": state["current_round"], "pir": state["current_pick"]}).scalar()
    if org_id is None or (only_org is not None and int(org_id) != int(only_org)):
        return False
    if only_org is None and not on_autopilot(conn, league_year_id, int(org_id)):
        return False
    conn.execute(text(
        "UPDATE draft_state SET pick_deadline_at = :now WHERE league_year_id = :ly"
    ), {"now": datetime.utcnow(), "ly": int(league_year_id)})
    return True


def set_automate_all(conn, league_year_id: int, on: bool) -> Dict[str, Any]:
    """The admin's switch: every club's picks are made for it from here."""
    settings = save_settings(conn, league_year_id, {"automate_all": bool(on)})
    if on:
        put_on_clock_now(conn, league_year_id)
    return settings


# ---------------------------------------------------------------------------
# A club's view of the pool
# ---------------------------------------------------------------------------

POOL_LIMIT = 1500          # prospects in a club's view, by consensus rank
_VIEW_SECONDS, _VIEW_MAX = 120, 8
_SCORE_SECONDS, _SCORE_MAX = 900, 64
_views: Dict[Tuple, Tuple[float, List[Dict[str, Any]]]] = {}
_scores: Dict[Tuple, Tuple[float, List[Dict[str, Any]]]] = {}


def clear_caches() -> None:
    _views.clear()
    _scores.clear()


def _cache_key(conn, league_year_id: int, org_id: int) -> Tuple:
    from services.scouting_board import _last_scouting_action
    return (int(league_year_id), int(org_id), _last_scouting_action(conn, org_id))


def _put(cache: Dict, key: Tuple, value, seconds: int, most: int) -> None:
    now = time.monotonic()
    for stale in [k for k, (at, _v) in cache.items() if now - at >= seconds]:
        cache.pop(stale, None)
    while len(cache) >= most:
        cache.pop(min(cache, key=lambda k: cache[k][0]), None)
    cache[key] = (now, value)


def _ready_spots(conn, player_ids: List[int], level: int = 5) -> Dict[int, List[str]]:
    """Positions each prospect could play at once at the level draftees
    start at: effective familiarity at or over that level's ready line."""
    try:
        from services import familiarity
        if not familiarity.is_installed(conn):
            return {}
        settings = familiarity.load_settings(conn)
        line = settings.level(level).line
        own = familiarity.load_own(conn, player_ids)
    except Exception:  # noqa: BLE001 - experience is an extra; the view stands without it
        log.exception("draft view: positional experience could not be read")
        return {}
    out = {}
    for pid, scores in own.items():
        eff = familiarity.effective(scores, settings.transfer)
        out[pid] = [spot for spot in FIELD if eff.get(spot, 0.0) >= line]
    return out


def build_view(conn, league_year_id: int, org_id: int, *, player_ids: Optional[List[int]] = None,
               limit: int = POOL_LIMIT) -> List[Dict[str, Any]]:
    """The pool as one club's scouts see it: the top ``limit`` by consensus
    rank plus the club's board and everyone it has scouted, or just
    ``player_ids``. Uncached."""
    from services.player_display import load_display_context, build_player_display
    from services.attribute_visibility import get_visible_players_batch

    params = {"ly": int(league_year_id), "org": int(org_id), "lim": int(limit)}
    if player_ids is not None:
        if not player_ids:
            return []
        pick = f"dep.player_id IN ({', '.join(str(int(i)) for i in player_ids)})"
    else:
        pick = """(dep.draft_rank <= :lim
                   OR dep.player_id IN (SELECT player_id FROM draft_player_queue
                                        WHERE league_year_id = :ly AND org_id = :org)
                   OR dep.player_id IN (SELECT player_id FROM scouting_actions WHERE org_id = :org))"""
    rows = conn.execute(text(f"""
        SELECT p.*, dep.source, dep.draft_rank, dep.class_year,
               rr.composite_score, rr.star_rating,
               cts.orgID AS holding_org_id, c.current_level, o.org_abbrev AS school_abbrev
        FROM draft_eligible_players dep
        JOIN simbbPlayers p ON p.id = dep.player_id
        LEFT JOIN recruiting_rankings rr
            ON rr.player_id = dep.player_id AND rr.league_year_id = dep.league_year_id
        LEFT JOIN contracts c ON c.playerID = p.id AND c.isFinished = 0 AND c.current_level <= 3
        LEFT JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = 1
        LEFT JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        LEFT JOIN organizations o ON o.id = cts.orgID
        WHERE dep.league_year_id = :ly AND {pick}
        ORDER BY dep.draft_rank ASC, dep.player_id ASC
    """), params).mappings().all()

    from services.draft import _SOURCE_LEVEL_MAP, _SOURCE_ORG_MAP
    ctx = load_display_context(conn)
    displays, holders, levels, extra = [], {}, {}, {}
    for r in rows:
        m = dict(r)
        pid = int(m["id"])
        if pid in extra:
            continue
        level = m.get("current_level")
        if level is None:
            level = _SOURCE_LEVEL_MAP.get(m.get("source"), 3)
        m["current_level"] = level
        holder = m.get("holding_org_id")
        if holder is None:
            holder = _SOURCE_ORG_MAP.get(m.get("source"))
        if holder is not None:
            holders[pid] = int(holder)
        levels[pid] = int(level)
        extra[pid] = {
            "player_id": pid, "source": m.get("source"), "draft_rank": m.get("draft_rank"),
            "class_year": m.get("class_year"),
            "star_rating": m.get("star_rating"),
            "school": m.get("school_abbrev") if m.get("source") == "college" else None,
            "first_name": m.get("firstName") or m.get("firstname"),
            "last_name": m.get("lastName") or m.get("lastname"),
            "age": m.get("age"),
        }
        displays.append(build_player_display(m, ctx))

    # The club's fog of war. A failure here fails the request: the true
    # ratings are never a fallback.
    visible = get_visible_players_batch(
        conn, displays, int(org_id), holders, levels,
        ctx["dist_by_level"], ctx["col_cats"], position_weights=ctx["position_weights"])

    ready = _ready_spots(conn, list(extra))
    out = []
    for player in visible:
        pid = int(player.get("id"))
        context = player.get("visibility_context") or {}
        player.update(extra[pid])
        player["scouted"] = {"ratings": bool(context.get("attributes_precise")),
                             "potentials": bool(context.get("potentials_precise"))}
        player["ready"] = ready.get(pid, [])
        row = score_row(player, player["ready"])
        player["needs"] = {group: group_rating(row, group) for group in GROUPS
                           if group_rating(row, group) is not None}
        player["best"] = best_rating(row)
        player["potential"] = row["potential"]
        out.append(player)
    return out


def club_view(conn, league_year_id: int, org_id: int) -> List[Dict[str, Any]]:
    """``build_view`` cached for a short while, and until the club scouts."""
    key = _cache_key(conn, league_year_id, org_id) + (_board_version(conn, league_year_id, org_id),)
    hit = _views.get(key)
    if hit and time.monotonic() - hit[0] < _VIEW_SECONDS:
        return hit[1]
    view = build_view(conn, league_year_id, org_id)
    _put(_views, key, view, _VIEW_SECONDS, _VIEW_MAX)
    _put(_scores, _cache_key(conn, league_year_id, org_id),
         [score_row(p, p["ready"]) for p in view], _SCORE_SECONDS, _SCORE_MAX)
    return view


def _board_version(conn, league_year_id: int, org_id: int) -> int:
    """Changes when the club's board gains a player the view may lack."""
    return int(conn.execute(text("""
        SELECT COALESCE(SUM(player_id), 0) FROM draft_player_queue
        WHERE league_year_id = :ly AND org_id = :org
    """), {"ly": int(league_year_id), "org": int(org_id)}).scalar() or 0)


def club_scores(conn, league_year_id: int, org_id: int) -> List[Dict[str, Any]]:
    """The club's view reduced to what picks are ranked on. Kept longer than
    the full view: thirty clubs' worth is small."""
    key = _cache_key(conn, league_year_id, org_id)
    hit = _scores.get(key)
    if hit and time.monotonic() - hit[0] < _SCORE_SECONDS:
        return hit[1]
    rows = [score_row(p, p["ready"]) for p in build_view(conn, league_year_id, org_id)]
    _put(_scores, key, rows, _SCORE_SECONDS, _SCORE_MAX)
    return rows


# ---------------------------------------------------------------------------
# Picking
# ---------------------------------------------------------------------------

def _taken(conn, league_year_id: int) -> Dict[int, Dict[str, Any]]:
    return {int(r["player_id"]): dict(r) for r in conn.execute(text("""
        SELECT player_id, current_org_id AS org_id, overall_pick, `round`, pick_in_round
        FROM draft_picks WHERE league_year_id = :ly AND player_id IS NOT NULL
    """), {"ly": int(league_year_id)}).mappings().all()}


def _club_state(conn, league_year_id: int, org_id: int):
    """(score rows, plan, the club's drafted rows in pick order, board, taken ids)"""
    rows = club_scores(conn, league_year_id, org_id)
    taken = _taken(conn, league_year_id)
    by_id = {row["player_id"]: row for row in rows}
    mine = sorted((info["overall_pick"], pid) for pid, info in taken.items()
                  if int(info["org_id"]) == int(org_id))
    missing = [pid for _n, pid in mine if pid not in by_id]
    if missing:   # a pick from outside the cached view (deep in the pool)
        for player in build_view(conn, league_year_id, org_id, player_ids=missing):
            by_id[player["player_id"]] = score_row(player, player["ready"])
    drafted = [by_id[pid] for _n, pid in mine if pid in by_id]
    plan = get_plan(conn, league_year_id, org_id)
    return rows, plan["plan"], drafted, plan["board"], set(taken)


def choose_for(conn, league_year_id: int, org_id: int) -> Dict[str, Any]:
    """The club's automatic pick right now. Raises ValueError when nobody
    in its view is left."""
    rows, plan, drafted, board, taken = _club_state(conn, league_year_id, org_id)
    pick = choose(rows, plan, drafted, board, taken)
    if not pick:
        # The cached view can run dry late in a long draft: look again.
        _scores.pop(_cache_key(conn, league_year_id, org_id), None)
        rows = _rows_beyond(conn, league_year_id, org_id, taken)
        pick = choose(rows, plan, drafted, board, taken)
    if not pick:
        raise ValueError("No eligible players remaining for auto-pick")
    return pick


def _rows_beyond(conn, league_year_id: int, org_id: int, taken: set) -> List[Dict[str, Any]]:
    """The next few hundred undrafted prospects by consensus rank, for when
    the club's usual view has none left."""
    ids = [int(pid) for (pid,) in conn.execute(text("""
        SELECT dep.player_id FROM draft_eligible_players dep
        LEFT JOIN draft_picks dp ON dp.player_id = dep.player_id AND dp.league_year_id = dep.league_year_id
        WHERE dep.league_year_id = :ly AND dp.id IS NULL
        ORDER BY dep.draft_rank ASC, dep.player_id ASC LIMIT 300
    """), {"ly": int(league_year_id)}).all()]
    return [score_row(p, p["ready"]) for p in build_view(conn, league_year_id, org_id, player_ids=ids)]


def preview_for(conn, league_year_id: int, org_id: int, count: int = 5) -> Dict[str, Any]:
    """The club's next automatic picks as things stand, each with its reason."""
    rows, plan, drafted, board, taken = _club_state(conn, league_year_id, org_id)
    picks = preview(rows, plan, drafted, board, taken, max(1, min(20, int(count))))
    names = _names(conn, [pick["player_id"] for pick in picks])
    filled = needs_filled(drafted, plan["targets"])
    return {
        "picks": [{**pick, "player_name": names.get(pick["player_id"]),
                   "group_label": GROUPS[pick["group"]][0] if pick["group"] else None} for pick in picks],
        "needs": [{**target, "label": GROUPS[target["group"]][0], "filled": filled[index]}
                  for index, target in enumerate(plan["targets"])],
        "drafted": len(drafted),
    }


def _names(conn, player_ids: List[int]) -> Dict[int, str]:
    if not player_ids:
        return {}
    return {int(pid): name for pid, name in conn.execute(text(f"""
        SELECT id, CONCAT(firstName, ' ', lastName) FROM simbbPlayers
        WHERE id IN ({', '.join(str(int(i)) for i in player_ids)})
    """)).all()}


# ---------------------------------------------------------------------------
# The prospects list
# ---------------------------------------------------------------------------

PROSPECT_SORTS = ("rank", "name", "age", "best", "potential")
PROSPECTS_MAX_PER_PAGE = 100


def prospect_sort_value(player: Dict[str, Any], key: str):
    """What a prospect is ordered by. Ratings come from the club's view."""
    if key == "rank":
        return player.get("draft_rank")
    if key == "name":
        return f"{player.get('last_name') or ''} {player.get('first_name') or ''}".strip().lower() or None
    if key == "age":
        return player.get("age")
    if key in ("best", "potential"):
        return player.get(key)
    if key.startswith("need:"):
        return (player.get("needs") or {}).get(key[5:])
    if key.endswith("_pot"):
        return shown_number((player.get("potentials") or {}).get(key))
    return shown_number((player.get("ratings") or {}).get(key))


def valid_prospect_sort(key: str) -> bool:
    if key in PROSPECT_SORTS:
        return True
    if key.startswith("need:"):
        return key[5:] in GROUPS
    return key.endswith(("_display", "_pot", "_rating", "_ovr")) and key.replace("_", "").isalnum()


def sort_prospects(players: List[Dict[str, Any]], key: str,
                   direction: Optional[str] = None) -> List[Dict[str, Any]]:
    """Order prospects; one with no value for the key goes last either way."""
    low_first = key in ("rank", "name", "age")
    descending = (direction == "desc") if direction in ("asc", "desc") else not low_first
    have = [(prospect_sort_value(p, key), p) for p in players]
    lack = [p for value, p in have if value is None]
    have = [(value, p) for value, p in have if value is not None]

    def tie(player):
        return (player.get("draft_rank") if player.get("draft_rank") is not None else 10 ** 9,
                player.get("player_id") or 0)

    have.sort(key=lambda item: tie(item[1]))
    have.sort(key=lambda item: item[0], reverse=descending)
    lack.sort(key=tie)
    return [p for _value, p in have] + lack


def filter_prospects(players: List[Dict[str, Any]], *, source: str = None, ptype: str = None,
                     need: str = None, ready: bool = False, status: str = None,
                     board: Optional[set] = None, taken: Optional[set] = None,
                     available_only: bool = True) -> List[Dict[str, Any]]:
    out = []
    for player in players:
        pid = player["player_id"]
        if available_only and taken and pid in taken:
            continue
        if source and player.get("source") != source:
            continue
        pitcher = (player.get("bio") or {}).get("ptype") == "Pitcher"
        if ptype == "Pitcher" and not pitcher:
            continue
        if ptype == "Position" and pitcher:
            continue
        if need:
            row = {"pitcher": pitcher, "ratings": _spot_ratings(player), "ready": player.get("ready") or []}
            if not fits(row, {"group": need, "ready": ready}):
                continue
        if status == "board" and pid not in (board or set()):
            continue
        if status == "scouted" and not (player["scouted"]["ratings"] or player["scouted"]["potentials"]):
            continue
        if status == "unscouted" and (player["scouted"]["ratings"] or player["scouted"]["potentials"]):
            continue
        out.append(player)
    return out


def _spot_ratings(player: Dict[str, Any]) -> Dict[str, float]:
    return score_row(player)["ratings"]


def _search_ids(conn, league_year_id: int, search: str) -> List[int]:
    return [int(pid) for (pid,) in conn.execute(text("""
        SELECT dep.player_id FROM draft_eligible_players dep
        JOIN simbbPlayers p ON p.id = dep.player_id
        WHERE dep.league_year_id = :ly
          AND (p.firstName LIKE :q OR p.lastName LIKE :q
               OR CONCAT(p.firstName, ' ', p.lastName) LIKE :q)
        ORDER BY dep.draft_rank ASC, dep.player_id ASC LIMIT 200
    """), {"ly": int(league_year_id), "q": f"%{search.strip()}%"}).all()]


def get_prospects(conn, league_year_id: int, viewing_org_id: int, *, page: int = 1,
                  per_page: int = 50, sort: str = "rank", direction: str = None,
                  search: str = None, source: str = None, ptype: str = None, need: str = None,
                  ready: bool = False, status: str = None, available_only: bool = True) -> Dict[str, Any]:
    """
    One page of the pool as the viewing club's scouts see it, ordered by
    what they see. The list covers the top of the consensus ranking plus the
    club's board and everyone it has scouted; a name search reaches the
    whole pool.
    """
    if not valid_prospect_sort(sort):
        raise ValueError(f"Unknown sort '{sort}'")
    if need and need not in GROUPS:
        raise ValueError(f"Unknown need '{need}'")
    if source and source not in ("college", "hs"):
        raise ValueError("source must be college or hs")
    per_page = max(1, min(PROSPECTS_MAX_PER_PAGE, int(per_page or 50)))
    page = max(1, int(page or 1))

    if search and search.strip():
        players = build_view(conn, league_year_id, viewing_org_id,
                             player_ids=_search_ids(conn, league_year_id, search))
    else:
        players = club_view(conn, league_year_id, viewing_org_id)

    taken = _taken(conn, league_year_id)
    board = _board_ids(conn, league_year_id, viewing_org_id)
    rows = filter_prospects(players, source=source, ptype=ptype, need=need, ready=ready,
                            status=status, board=set(board), taken=set(taken),
                            available_only=available_only)
    rows = sort_prospects(rows, sort, direction)
    start = (page - 1) * per_page
    place = {pid: index + 1 for index, pid in enumerate(board)}
    out = []
    for player in rows[start:start + per_page]:
        pid = player["player_id"]
        out.append({**player, "board_place": place.get(pid),
                    "drafted": ({"org_id": int(taken[pid]["org_id"]), "overall_pick": int(taken[pid]["overall_pick"])}
                                if pid in taken else None)})
    return {"players": out, "total": len(rows), "page": page, "per_page": per_page,
            "sort": sort, "pool_limit": POOL_LIMIT, "searched": bool(search and search.strip())}


def get_prospects_by_id(conn, league_year_id: int, viewing_org_id: int,
                        player_ids: List[int]) -> List[Dict[str, Any]]:
    """Named prospects as the club sees them, in the order asked (a board)."""
    ids = [int(i) for i in player_ids][:MAX_BOARD]
    cached = {p["player_id"]: p for p in club_view(conn, league_year_id, viewing_org_id)}
    missing = [pid for pid in ids if pid not in cached]
    if missing:
        for player in build_view(conn, league_year_id, viewing_org_id, player_ids=missing):
            cached[player["player_id"]] = player
    taken = _taken(conn, league_year_id)
    return [{**cached[pid], "drafted": ({"org_id": int(taken[pid]["org_id"]),
                                         "overall_pick": int(taken[pid]["overall_pick"])}
                                        if pid in taken else None)}
            for pid in ids if pid in cached]
