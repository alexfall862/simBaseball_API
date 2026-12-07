# services/jersey_numbers.py
"""
Jersey numbers (docs/game_replay_plan.md section 9).

Table ``player_jersey``: one row per player.

- ``jersey_number``     the number worn, shown to users. A string, because
                        "0" and "00" are different numbers.
- ``preferred_number``  hidden from users. A number the player always wants.
                        NULL for players with no preference.
- ``org_id``/``level_id``  the roster the worn number was assigned for.

Rules:

- A number is unique within a roster (one organisation at one level) whenever
  the roster is small enough for that to be possible.
- Every roster move gives the player a number automatically, the first of
  these that is free on the new roster:
    1. the number he wears now, if a user chose it for him;
    2. his preferred number;
    3. the number he wears now;
    4. a random free number.
- The organisation's user may change the worn number to any free one. That
  never changes the hidden preference, and the choice follows the player to
  later rosters while it is free there (``user_chosen``).

Roster moves are written from many places (trades, promotions, the draft,
free agency, waivers, graduation, season rollover ...). Hooking each one
would miss some, so this module reconciles instead:
``reconcile_jersey_numbers`` finds every rostered player whose stored roster
differs from their current one, or who has no number, and assigns one. It is
idempotent and cheap when nothing moved. It runs after the transaction
endpoints and before each batch of games is built, so numbers are always
correct by the time a game is played.

Nothing here uses the global ``random`` module: assignments are seeded per
player and roster, so they are repeatable and never disturb other seeded code.
"""

import logging
import random
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import text as sa_text

logger = logging.getLogger("app")

# Share of players who have a number they always want.
PREFERRED_SHARE = 0.75

# Numbers 1-99 plus "0" and "00".
ALL_NUMBERS: Tuple[str, ...] = ("0", "00") + tuple(str(n) for n in range(1, 100))
_VALID = frozenset(ALL_NUMBERS)
# Random assignment (no preference, or preference taken) draws from 1-99.
_RANDOM_POOL: Tuple[str, ...] = tuple(str(n) for n in range(1, 100))


def _preference_weight(label: str) -> float:
    """
    How likely a number is to be a player's preferred number. Favours low
    numbers (1-5 most), round tens (10, 20, 30 ...), doubles (11, 22, 33 ...)
    and 0 / 00. Everything else is possible but less common, and high numbers
    are rarer than low ones.
    """
    if label in ("0", "00"):
        return 3.0
    n = int(label)
    if n <= 5:
        base = 7.0
    elif n <= 9:
        base = 4.0
    elif n % 10 == 0:
        base = 5.0
    elif n % 11 == 0:
        base = 5.0
    else:
        base = 1.0
    if n >= 60:
        base *= 0.4
    elif n >= 36:
        base *= 0.7
    return base


_PREF_WEIGHTS: Tuple[float, ...] = tuple(_preference_weight(x) for x in ALL_NUMBERS)


def normalize_number(value: Any) -> Optional[str]:
    """Canonical label for a jersey number, or None when it is not valid."""
    if value is None:
        return None
    s = str(value).strip()
    if s == "00":
        return "00"
    if not s.isdigit():
        return None
    s = str(int(s))
    return s if s in _VALID else None


def generate_preferred_number(player_id: int) -> Optional[str]:
    """
    The hidden preferred number for a player, decided once from the player id.
    None for the share of players with no preference.
    """
    rng = random.Random(f"jersey-pref:{int(player_id)}")
    if rng.random() >= PREFERRED_SHARE:
        return None
    return rng.choices(ALL_NUMBERS, weights=_PREF_WEIGHTS, k=1)[0]


def pick_number(player_id: int, org_id: int, level_id: int,
                preferred: Optional[str], taken: Set[str],
                current: Optional[str] = None, user_chosen: bool = False) -> str:
    """
    The number a player takes on joining a roster. In order, the first that
    is free: his current number if a user chose it, his preferred number, his
    current number, then a random free number. When the roster already uses
    every number (the amateur pools hold thousands of players), a duplicate
    is unavoidable and a random number is returned.
    """
    if user_chosen and current and current not in taken:
        return current
    if preferred and preferred not in taken:
        return preferred
    if current and current not in taken:
        return current
    rng = random.Random(f"jersey:{int(player_id)}:{int(org_id)}:{int(level_id)}")
    free = [n for n in _RANDOM_POOL if n not in taken]
    if not free:
        free = [n for n in ALL_NUMBERS if n not in taken]
    return rng.choice(free) if free else rng.choice(_RANDOM_POOL)


# --------------------------------------------------------------------------- #
# Reconciliation
# --------------------------------------------------------------------------- #

_ROSTER_FROM = """
    FROM contracts c
    JOIN contractDetails d
      ON d.contractID = c.id AND d.year = c.current_year
    JOIN contractTeamShare s
      ON s.contractDetailsID = d.id AND s.isHolder = 1
"""


def _in_clause(prefix: str, values: Iterable[int]) -> Tuple[str, Dict[str, int]]:
    vals = [int(v) for v in values]
    return (", ".join(f":{prefix}{i}" for i in range(len(vals))),
            {f"{prefix}{i}": v for i, v in enumerate(vals)})


def reconcile_jersey_numbers(conn, org_ids: Optional[Iterable[int]] = None) -> Dict[str, int]:
    """
    Give a number to every rostered player who needs one: no row yet, no
    number, or a roster (organisation + level) different from the one the
    number was assigned for. Restrict to ``org_ids`` when given.

    A player with more than one active contract counts as settled while the
    stored roster matches any of them, so such players are not reassigned on
    every run.

    Runs inside the caller's transaction. Returns counts.
    """
    org_filter = ""
    params: Dict[str, Any] = {}
    if org_ids is not None:
        org_ids = sorted({int(o) for o in org_ids})
        if not org_ids:
            return {"checked_orgs": 0, "assigned": 0}
        ph, p = _in_clause("o", org_ids)
        org_filter = f" AND s.orgID IN ({ph})"
        params.update(p)

    movers = conn.execute(sa_text(f"""
        SELECT c.playerID AS player_id, s.orgID AS org_id,
               c.current_level AS level_id,
               j.player_id AS has_row, j.preferred_number,
               j.jersey_number AS current_number, j.user_chosen
        {_ROSTER_FROM}
        LEFT JOIN player_jersey j ON j.player_id = c.playerID
        WHERE c.isActive = 1{org_filter}
          AND (j.player_id IS NULL
               OR j.jersey_number IS NULL
               OR NOT EXISTS (
                    SELECT 1
                    FROM contracts c2
                    JOIN contractDetails d2
                      ON d2.contractID = c2.id AND d2.year = c2.current_year
                    JOIN contractTeamShare s2
                      ON s2.contractDetailsID = d2.id AND s2.isHolder = 1
                    WHERE c2.playerID = c.playerID AND c2.isActive = 1
                      AND s2.orgID = j.org_id
                      AND c2.current_level = j.level_id))
        ORDER BY c.playerID, c.id
    """), params).mappings().all()

    if not movers:
        return {"checked_orgs": len(org_ids) if org_ids is not None else -1,
                "assigned": 0}

    # One entry per player (a player with duplicate active contracts keeps
    # the first roster found).
    by_player: Dict[int, Dict[str, Any]] = {}
    for m in movers:
        by_player.setdefault(int(m["player_id"]), dict(m))

    # Numbers already worn on each affected roster, by players who are staying.
    rosters = sorted({(int(m["org_id"]), int(m["level_id"])) for m in by_player.values()})
    taken: Dict[Tuple[int, int], Set[str]] = {r: set() for r in rosters}
    affected_orgs = sorted({o for o, _ in rosters})
    ph, p = _in_clause("a", affected_orgs)
    worn = conn.execute(sa_text(f"""
        SELECT s.orgID AS org_id, c.current_level AS level_id,
               c.playerID AS player_id, j.jersey_number
        {_ROSTER_FROM}
        JOIN player_jersey j
          ON j.player_id = c.playerID
         AND j.org_id = s.orgID AND j.level_id = c.current_level
        WHERE c.isActive = 1 AND s.orgID IN ({ph})
          AND j.jersey_number IS NOT NULL
    """), p).mappings().all()
    for w in worn:
        key = (int(w["org_id"]), int(w["level_id"]))
        if key in taken and int(w["player_id"]) not in by_player:
            taken[key].add(str(w["jersey_number"]))

    rows: List[Dict[str, Any]] = []
    reset_choice: List[int] = []
    for pid in sorted(by_player):
        m = by_player[pid]
        org_id, level_id = int(m["org_id"]), int(m["level_id"])
        preferred = (m["preferred_number"] if m["has_row"] is not None
                     else generate_preferred_number(pid))
        current = str(m["current_number"]) if m["current_number"] is not None else None
        number = pick_number(pid, org_id, level_id, preferred, taken[(org_id, level_id)],
                             current=current, user_chosen=bool(m["user_chosen"]))
        taken[(org_id, level_id)].add(number)
        if number != current:
            # A choice that could not follow the player is over.
            reset_choice.append(pid)
        rows.append({"pid": pid, "num": number, "pref": preferred,
                     "org": org_id, "lvl": level_id})

    upsert = sa_text("""
        INSERT INTO player_jersey
            (player_id, jersey_number, preferred_number, org_id, level_id)
        VALUES (:pid, :num, :pref, :org, :lvl)
        AS new_row ON DUPLICATE KEY UPDATE
            jersey_number = new_row.jersey_number,
            org_id        = new_row.org_id,
            level_id      = new_row.level_id
    """)
    for i in range(0, len(rows), 1000):
        conn.execute(upsert, rows[i:i + 1000])
    for i in range(0, len(reset_choice), 1000):
        ph, p = _in_clause("r", reset_choice[i:i + 1000])
        conn.execute(sa_text(
            f"UPDATE player_jersey SET user_chosen = 0 "
            f"WHERE user_chosen = 1 AND player_id IN ({ph})"), p)

    return {"checked_orgs": len(org_ids) if org_ids is not None else -1,
            "assigned": len(rows)}


def reconcile_safely(conn, org_ids: Optional[Iterable[int]] = None) -> Optional[Dict[str, int]]:
    """
    reconcile_jersey_numbers inside a savepoint, for callers where a jersey
    problem must never fail the surrounding work (roster moves, game builds).
    Returns None on failure (e.g. the player_jersey table is not migrated yet).
    """
    try:
        with conn.begin_nested():
            return reconcile_jersey_numbers(conn, org_ids)
    except Exception:
        logger.exception("jersey_numbers: reconcile failed (org_ids=%s)", org_ids)
        return None


# --------------------------------------------------------------------------- #
# User choice and reads
# --------------------------------------------------------------------------- #

def _current_roster(conn, player_id: int) -> Optional[Tuple[int, int]]:
    row = conn.execute(sa_text(f"""
        SELECT s.orgID, c.current_level
        {_ROSTER_FROM}
        WHERE c.isActive = 1 AND c.playerID = :pid
        ORDER BY c.id DESC LIMIT 1
    """), {"pid": int(player_id)}).first()
    return (int(row[0]), int(row[1])) if row else None


def set_jersey_number(conn, player_id: int, org_id: int, number: Any) -> Dict[str, Any]:
    """
    An organisation's user chooses the number one of their players wears.
    Raises ValueError when the number is invalid, the player is not on that
    organisation's roster, or a teammate at the same level already wears it.
    The hidden preferred number is left alone.
    """
    label = normalize_number(number)
    if label is None:
        raise ValueError("Jersey number must be 0, 00 or 1-99")

    roster = _current_roster(conn, player_id)
    if roster is None or roster[0] != int(org_id):
        raise ValueError("Player is not on this organization's roster")
    org_id, level_id = roster

    # Make sure the player and their teammates have current rows first.
    reconcile_jersey_numbers(conn, [org_id])

    clash = conn.execute(sa_text(f"""
        SELECT c.playerID
        {_ROSTER_FROM}
        JOIN player_jersey j
          ON j.player_id = c.playerID
         AND j.org_id = s.orgID AND j.level_id = c.current_level
        WHERE c.isActive = 1 AND s.orgID = :org AND c.current_level = :lvl
          AND j.jersey_number = :num AND c.playerID <> :pid
        LIMIT 1
    """), {"org": org_id, "lvl": level_id, "num": label, "pid": int(player_id)}).first()
    if clash:
        raise ValueError(f"Number {label} is already worn by a teammate")

    conn.execute(sa_text("""
        UPDATE player_jersey SET jersey_number = :num, user_chosen = 1
        WHERE player_id = :pid
    """), {"num": label, "pid": int(player_id)})
    return {"player_id": int(player_id), "org_id": org_id,
            "level_id": level_id, "jersey_number": label}


def get_jersey_numbers(conn, player_ids: Iterable[int]) -> Dict[int, str]:
    """Worn numbers for the given players. Never returns the preference."""
    ids = sorted({int(p) for p in player_ids if p is not None})
    out: Dict[int, str] = {}
    for i in range(0, len(ids), 2000):
        ph, p = _in_clause("p", ids[i:i + 2000])
        for pid, num in conn.execute(sa_text(
            f"SELECT player_id, jersey_number FROM player_jersey "
            f"WHERE player_id IN ({ph}) AND jersey_number IS NOT NULL"
        ), p).all():
            out[int(pid)] = str(num)
    return out


def attach_jersey_numbers(conn, players: List[Dict[str, Any]]) -> None:
    """Set ``jersey_number`` on each player dict (None when unassigned)."""
    numbers = get_jersey_numbers(conn, [p.get("id") for p in players])
    for p in players:
        p["jersey_number"] = numbers.get(p.get("id"))
