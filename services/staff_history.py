# services/staff_history.py
"""
Who ran each organization, season by season.

The seats live as plain usernames on `organizations` (owner_name, gm_name,
manager_name, scout_name for MLB; coach for college). Nothing kept their
history, so this records it:

  - ``record_current``: each week (and whenever an admin changes a seat) the
    seats are compared with each one's latest term this season: the same
    person extends it, someone new opens a new term. An empty seat, or a
    college program run by the computer ("AI"), records nothing.
  - ``backfill``: one term per filled seat for a past season, from the seats
    as they stand now; source 'backfill'. Skips any seat that already has a
    term that season. An admin corrects it where the real holder is known.
  - admin corrections: add, change or delete any term (source 'admin').

Needs migrations/season2_staff_history.sql (``installed``).
Docs: docs/team_pages.md.  Tests: tests/test_team_history.py.
"""

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import text

log = logging.getLogger("app")

# role -> the organizations column holding its username
ROLES: Dict[str, str] = {
    "owner": "owner_name",
    "gm": "gm_name",
    "manager": "manager_name",
    "scout": "scout_name",
    "coach": "coach",
}
ROLE_LABELS = {"owner": "Owner", "gm": "General manager", "manager": "Manager",
               "scout": "Scouting director", "coach": "Head coach"}
MLB_ROLES = ("owner", "gm", "manager", "scout")
COLLEGE_ROLES = ("coach",)
SOURCES = ("recorded", "backfill", "admin")
# A seat held by nobody: never recorded.
VACANT = {"", "ai", "none", "null", "cpu"}

_INSTALLED = False


def installed(conn) -> bool:
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        count = conn.execute(text(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = 'org_staff_terms'")).scalar()
    except Exception:  # noqa: BLE001
        return False
    _INSTALLED = int(count or 0) == 1
    return _INSTALLED


def _require_installed(conn) -> None:
    if not installed(conn):
        raise ValueError("Staff history is not turned on yet (migrations/season2_staff_history.sql)")


def holder(value: Any) -> Optional[str]:
    """A seat's username, or None when nobody holds it."""
    if value is None:
        return None
    name = str(value).strip()
    return None if name.lower() in VACANT else name[:100]


def roles_for(league: str) -> tuple:
    return COLLEGE_ROLES if league == "college" else MLB_ROLES


# ---------------------------------------------------------------------------
# Reading the seats
# ---------------------------------------------------------------------------

def current_seats(conn, org_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every organization's seats now: {org_id, league, seats: {role: username}}."""
    rows = conn.execute(text(
        "SELECT id, league, owner_name, gm_name, manager_name, scout_name, coach "
        "FROM organizations" + (" WHERE id = :o" if org_id is not None else "")),
        {"o": int(org_id)} if org_id is not None else {}).mappings().all()
    out = []
    for row in rows:
        league = "college" if (row["league"] or "").lower() == "college" else "mlb"
        seats = {}
        for role in roles_for(league):
            name = holder(row[ROLES[role]])
            if name:
                seats[role] = name
        out.append({"org_id": int(row["id"]), "league": league, "seats": seats})
    return out


def _latest_terms(conn, league_year_id: int) -> Dict[tuple, Dict[str, Any]]:
    rows = conn.execute(text(
        "SELECT id, org_id, role, username, first_week, last_week FROM org_staff_terms "
        "WHERE league_year_id = :ly ORDER BY id"), {"ly": int(league_year_id)}).mappings().all()
    latest: Dict[tuple, Dict[str, Any]] = {}
    for row in rows:
        latest[(int(row["org_id"]), row["role"])] = dict(row)
    return latest


def plan_recording(seats: List[Dict[str, Any]], latest: Dict[tuple, Dict[str, Any]],
                   week: int) -> Dict[str, List[Dict[str, Any]]]:
    """
    What recording the seats would change (pure): terms to extend to this
    week, and terms to open. A seat whose latest term is the same person is
    extended; a different person opens a new term.
    """
    extend, open_terms = [], []
    for org in seats:
        for role, name in org["seats"].items():
            last = latest.get((org["org_id"], role))
            if last and str(last["username"]).lower() == name.lower():
                if last.get("last_week") is None or int(last["last_week"]) < int(week):
                    extend.append({"id": int(last["id"]), "last_week": int(week)})
            else:
                open_terms.append({"org_id": org["org_id"], "role": role, "username": name,
                                   "first_week": int(week), "last_week": int(week)})
    return {"extend": extend, "open": open_terms}


def record_current(conn, league_year_id: int, week: int,
                   org_id: Optional[int] = None) -> Dict[str, Any]:
    """Record the seats as they stand now against this season's terms."""
    if not installed(conn):
        return {"ran": False, "reason": "not installed"}
    seats = current_seats(conn, org_id)
    plan = plan_recording(seats, _latest_terms(conn, league_year_id), week)
    for change in plan["extend"]:
        conn.execute(text("UPDATE org_staff_terms SET last_week = :w WHERE id = :id"),
                     {"w": change["last_week"], "id": change["id"]})
    for term in plan["open"]:
        conn.execute(text("""
            INSERT INTO org_staff_terms
                (org_id, league_year_id, role, username, first_week, last_week, source)
            VALUES (:org_id, :ly, :role, :username, :first_week, :last_week, 'recorded')
        """), {**term, "ly": int(league_year_id)})
    return {"ran": True, "extended": len(plan["extend"]), "opened": len(plan["open"])}


def record_now(conn, org_id: Optional[int] = None) -> Dict[str, Any]:
    """Record against the league's current season and week (for a seat change)."""
    if not installed(conn):
        return {"ran": False, "reason": "not installed"}
    row = conn.execute(text(
        "SELECT ls.current_league_year_id, ts.week FROM league_state ls "
        "CROSS JOIN timestamp_state ts WHERE ts.id = 1 LIMIT 1")).first()
    if not row or not row[0]:
        return {"ran": False, "reason": "no current season"}
    return record_current(conn, int(row[0]), int(row[1] or 0), org_id)


def backfill(conn, league_year_id: int, *, dry_run: bool = False) -> Dict[str, Any]:
    """
    One term per filled seat for a past season, from the seats as they stand
    now: the best guess until an admin corrects it. A seat that already has
    a term that season is left alone, so running it again changes nothing.
    """
    _require_installed(conn)
    have = {(int(r[0]), r[1]) for r in conn.execute(text(
        "SELECT DISTINCT org_id, role FROM org_staff_terms WHERE league_year_id = :ly"),
        {"ly": int(league_year_id)}).all()}
    added = []
    for org in current_seats(conn):
        for role, name in org["seats"].items():
            if (org["org_id"], role) in have:
                continue
            added.append({"org_id": org["org_id"], "role": role, "username": name})
            if not dry_run:
                conn.execute(text("""
                    INSERT INTO org_staff_terms
                        (org_id, league_year_id, role, username, source, note)
                    VALUES (:o, :ly, :r, :u, 'backfill', 'From the seats when history began')
                """), {"o": org["org_id"], "ly": int(league_year_id), "r": role, "u": name})
    return {"dry_run": dry_run, "league_year_id": int(league_year_id), "added": added}


# ---------------------------------------------------------------------------
# Reading the history
# ---------------------------------------------------------------------------

def _term(row) -> Dict[str, Any]:
    return {"id": int(row["id"]), "org_id": int(row["org_id"]),
            "league_year_id": int(row["league_year_id"]), "league_year": row.get("league_year"),
            "role": row["role"], "role_label": ROLE_LABELS.get(row["role"], row["role"]),
            "username": row["username"],
            "first_week": row["first_week"], "last_week": row["last_week"],
            "source": row["source"], "note": row["note"],
            "updated_by": row["updated_by"]}


def terms_for_org(conn, org_id: int) -> List[Dict[str, Any]]:
    """An organization's terms, newest season first, by role."""
    if not installed(conn):
        return []
    rows = conn.execute(text("""
        SELECT t.*, ly.league_year
        FROM org_staff_terms t
        LEFT JOIN league_years ly ON ly.id = t.league_year_id
        WHERE t.org_id = :o
        ORDER BY ly.league_year DESC, t.league_year_id DESC, t.role, t.first_week, t.id
    """), {"o": int(org_id)}).mappings().all()
    return [_term(dict(r)) for r in rows]


# ---------------------------------------------------------------------------
# Admin corrections
# ---------------------------------------------------------------------------

def _week(value: Any, label: str) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        week = int(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a week number" % label)
    if not 0 <= week <= 80:
        raise ValueError("%s must be between 0 and 80" % label)
    return week


def clean_term(data: Dict[str, Any]) -> Dict[str, Any]:
    """A term as an admin may set it, checked."""
    role = str(data.get("role") or "").strip().lower()
    if role not in ROLES:
        raise ValueError("role must be one of: %s" % ", ".join(ROLES))
    name = holder(data.get("username"))
    if not name:
        raise ValueError("username is required")
    first, last = _week(data.get("first_week"), "first_week"), _week(data.get("last_week"), "last_week")
    if first is not None and last is not None and last < first:
        raise ValueError("last_week cannot be before first_week")
    note = data.get("note")
    note = " ".join(str(note).split())[:200] or None if note is not None else None
    return {"role": role, "username": name, "first_week": first, "last_week": last, "note": note}


def add_term(conn, org_id: int, league_year_id: int, data: Dict[str, Any],
             updated_by: Optional[str]) -> Dict[str, Any]:
    _require_installed(conn)
    term = clean_term(data)
    result = conn.execute(text("""
        INSERT INTO org_staff_terms
            (org_id, league_year_id, role, username, first_week, last_week, source, note, updated_by)
        VALUES (:o, :ly, :role, :username, :first_week, :last_week, 'admin', :note, :by)
    """), {**term, "o": int(org_id), "ly": int(league_year_id), "by": updated_by})
    return {"id": result.lastrowid, **term, "org_id": int(org_id),
            "league_year_id": int(league_year_id), "source": "admin"}


def update_term(conn, term_id: int, data: Dict[str, Any], updated_by: Optional[str]) -> Dict[str, Any]:
    _require_installed(conn)
    term = clean_term(data)
    done = conn.execute(text("""
        UPDATE org_staff_terms
        SET role = :role, username = :username, first_week = :first_week, last_week = :last_week,
            note = :note, source = 'admin', updated_by = :by
        WHERE id = :id
    """), {**term, "id": int(term_id), "by": updated_by}).rowcount
    if not done:
        raise ValueError("No staff term %s" % term_id)
    return {"id": int(term_id), **term, "source": "admin"}


def delete_term(conn, term_id: int) -> bool:
    _require_installed(conn)
    return bool(conn.execute(text("DELETE FROM org_staff_terms WHERE id = :id"),
                             {"id": int(term_id)}).rowcount)


def list_terms(conn, league_year_id: Optional[int] = None,
               org_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every term, for the admin panel, filtered by season or organization."""
    if not installed(conn):
        return []
    where, params = [], {}
    if league_year_id is not None:
        where.append("t.league_year_id = :ly")
        params["ly"] = int(league_year_id)
    if org_id is not None:
        where.append("t.org_id = :o")
        params["o"] = int(org_id)
    rows = conn.execute(text("""
        SELECT t.*, ly.league_year, o.org_abbrev
        FROM org_staff_terms t
        LEFT JOIN league_years ly ON ly.id = t.league_year_id
        LEFT JOIN organizations o ON o.id = t.org_id
        %s
        ORDER BY ly.league_year DESC, o.org_abbrev, t.role, t.first_week, t.id
    """ % ("WHERE " + " AND ".join(where) if where else "")), params).mappings().all()
    return [{**_term(dict(r)), "org_abbrev": r["org_abbrev"]} for r in rows]


def choices(conn) -> Dict[str, Any]:
    """The seasons and organizations an admin picks from."""
    seasons = conn.execute(text(
        "SELECT id, league_year FROM league_years ORDER BY league_year DESC, id DESC"
    )).mappings().all()
    orgs = conn.execute(text(
        "SELECT id, org_abbrev, league FROM organizations ORDER BY league DESC, org_abbrev"
    )).mappings().all()
    return {
        "seasons": [{"id": int(s["id"]), "year": s["league_year"]} for s in seasons],
        "orgs": [{"id": int(o["id"]), "abbrev": o["org_abbrev"], "league": o["league"],
                  "roles": list(roles_for(o["league"]))} for o in orgs],
    }
