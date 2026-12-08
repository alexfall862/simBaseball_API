"""
College classes under five seasons of eligibility ("5 for 5"): FR, SO, JR,
SR, GR. There is no redshirt: every player has five seasons.

A player's class comes from the seasons he has left, not from his contract
year, because a transfer signs a new and shorter contract: a player with two
seasons left is a senior whether his contract reads year 4 of 5 or year 1 of 2.

This module also holds the one-time conversion from the old rules (four
seasons, or five with a redshirt): see ``convert_to_five`` and
docs/college_five_for_five.md.
"""

import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import text

log = logging.getLogger(__name__)

COLLEGE_LEVEL = 3
COLLEGE_YEARS = 5
CLASSES = ["FR", "SO", "JR", "SR", "GR"]
CLASS_NAMES = ["Freshman", "Sophomore", "Junior", "Senior", "Graduate"]

# The draft's classes, by college seasons left after this one. The less a
# player has left, the less he can ask for (services/draft.py).
DRAFT_GRADUATE = "graduate"       # none left: his last season
DRAFT_SENIOR = "senior"
DRAFT_JUNIOR = "junior"
DRAFT_SOPHOMORE = "sophomore"
DRAFT_FRESHMAN = "freshman"


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def seasons_left(years: int, current_year: int) -> int:
    """Seasons a contract still covers, this one included."""
    return max(0, int(years) - int(current_year) + 1)


def class_index(years: int, current_year: int) -> int:
    """1 (FR) to 5 (GR) from a college contract."""
    left = min(COLLEGE_YEARS, max(1, seasons_left(years, current_year)))
    return COLLEGE_YEARS - left + 1


def class_abbrev(years: int, current_year: int) -> str:
    return CLASSES[class_index(years, current_year) - 1]


def class_name_for_left(left: int) -> str:
    """ "Freshman" with five seasons left down to "Graduate" with one."""
    return CLASS_NAMES[COLLEGE_YEARS - min(COLLEGE_YEARS, max(1, int(left)))]


def draft_class(left_after: int) -> str:
    """The draft's class from the college seasons left AFTER this one."""
    left_after = int(left_after)
    if left_after <= 0:
        return DRAFT_GRADUATE
    if left_after == 1:
        return DRAFT_SENIOR
    if left_after == 2:
        return DRAFT_JUNIOR
    if left_after == 3:
        return DRAFT_SOPHOMORE
    return DRAFT_FRESHMAN


def draft_class_sql(contract_alias: str = "c") -> str:
    """The same rule as a SQL CASE over a contracts row."""
    left = "%s.years - %s.current_year" % (contract_alias, contract_alias)
    return ("CASE WHEN %(l)s <= 0 THEN '%(g)s' WHEN %(l)s = 1 THEN '%(s)s' "
            "WHEN %(l)s = 2 THEN '%(j)s' WHEN %(l)s = 3 THEN '%(o)s' ELSE '%(f)s' END"
            % {"l": left, "g": DRAFT_GRADUATE, "s": DRAFT_SENIOR, "j": DRAFT_JUNIOR,
               "o": DRAFT_SOPHOMORE, "f": DRAFT_FRESHMAN})


def conversion_plan(contracts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    What the move to five seasons does to each college contract (rows carry
    ``id``, ``years``, ``current_year``, ``isExtension``):

      * a contract that never took a redshirt gains a season;
      * a redshirt contract already has its fifth season: it only loses the
        redshirt mark.
    """
    plan = []
    for c in contracts:
        redshirt = bool(c.get("isExtension"))
        years = int(c["years"])
        new_years = years if redshirt else years + 1
        plan.append({
            "contract_id": int(c["id"]), "player_id": int(c["playerID"]),
            "kind": "redshirt_cleared" if redshirt else "year_added",
            "years_from": years, "years_to": new_years,
            "class_from": ("RS " if redshirt else "") + _old_class(years, int(c["current_year"]), redshirt),
            "class_to": class_abbrev(new_years, int(c["current_year"])),
        })
    return plan


def _old_class(years: int, current_year: int, redshirt: bool) -> str:
    """The class as it read before: the contract year, less a redshirt year."""
    index = max(current_year - 1, 1) if redshirt else current_year
    return ["FR", "SO", "JR", "SR"][min(max(index, 1), 4) - 1]


# ---------------------------------------------------------------------------
# The one-time conversion
# ---------------------------------------------------------------------------

def conversion_installed(conn) -> bool:
    try:
        return bool(conn.execute(text(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() "
            "AND table_name = 'college_five_year_conversion'")).scalar())
    except Exception:  # noqa: BLE001  (a database without information_schema)
        return False


def _unconverted(conn) -> List[Dict[str, Any]]:
    from services.org_constants import COLLEGE_ORG_MIN, COLLEGE_ORG_MAX, INTAM_ORG_ID, USHS_ORG_ID
    rows = conn.execute(text("""
        SELECT c.id, c.playerID, c.years, c.current_year, c.isExtension, cts.orgID AS org_id
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.isFinished = 0 AND c.current_level = :lvl
          AND cts.orgID BETWEEN :lo AND :hi AND cts.orgID NOT IN (:intam, :ushs)
          AND NOT EXISTS (SELECT 1 FROM college_five_year_conversion v WHERE v.contract_id = c.id)
        ORDER BY c.id
    """), {"lvl": COLLEGE_LEVEL, "lo": COLLEGE_ORG_MIN, "hi": COLLEGE_ORG_MAX,
           "intam": INTAM_ORG_ID, "ushs": USHS_ORG_ID}).mappings().all()
    return [dict(r) for r in rows]


def convert_to_five(conn, *, dry_run: bool = True, executed_by: Optional[str] = None) -> Dict[str, Any]:
    """
    Move every college contract to five seasons, once. Each contract handled
    is written to ``college_five_year_conversion``, so running this again
    changes nothing, and what it did can be read back (or undone) from there.
    It then relabels this year's draft pool: a player still in school takes
    the class his seasons left now give him, and one who has already left
    school reads "graduate".
    """
    if not conversion_installed(conn):
        raise ValueError("Run migrations/season2_college_five_for_five.sql first")
    from services.graduation import AMATEUR_SALARY

    contracts = _unconverted(conn)
    plan = conversion_plan(contracts)
    org_of = {int(c["id"]): int(c["org_id"]) for c in contracts}
    summary = {
        "dry_run": dry_run, "contracts": len(plan),
        "year_added": sum(1 for p in plan if p["kind"] == "year_added"),
        "redshirt_cleared": sum(1 for p in plan if p["kind"] == "redshirt_cleared"),
        "by_class": {},
    }
    for p in plan:
        key = "%s -> %s" % (p["class_from"], p["class_to"])
        summary["by_class"][key] = summary["by_class"].get(key, 0) + 1

    if not dry_run:
        for p in plan:
            cid = p["contract_id"]
            if p["kind"] == "year_added":
                detail = conn.execute(text(
                    "INSERT INTO contractDetails (contractID, year, salary) VALUES (:c, :y, :s)"),
                    {"c": cid, "y": p["years_to"], "s": str(AMATEUR_SALARY)})
                conn.execute(text(
                    "INSERT INTO contractTeamShare (contractDetailsID, orgID, isHolder, salary_share) "
                    "VALUES (:d, :o, 1, 1.00)"), {"d": detail.lastrowid, "o": org_of[cid]})
            conn.execute(text("UPDATE contracts SET years = :y, isExtension = 0 WHERE id = :c"),
                         {"y": p["years_to"], "c": cid})
            conn.execute(text(
                "INSERT INTO college_five_year_conversion "
                "(contract_id, player_id, kind, years_from, years_to, converted_by) "
                "VALUES (:c, :p, :k, :f, :t, :by)"),
                {"c": cid, "p": p["player_id"], "k": p["kind"], "f": p["years_from"],
                 "t": p["years_to"], "by": executed_by})

    summary["draft_pool"] = relabel_draft_pool(conn, dry_run=dry_run)
    log.info("college five-for-five conversion (dry_run=%s): %s", dry_run, summary)
    return summary


def relabel_draft_pool(conn, *, dry_run: bool = True) -> Dict[str, Any]:
    """
    Give this year's college players in the draft pool (and any signing
    already opened for them) the class their seasons left now give them.
    Before a dry run's contracts are changed this reports the pool as it
    stands, so read its numbers after the real run.
    """
    ly = conn.execute(text("SELECT current_league_year_id FROM league_state LIMIT 1")).scalar()
    if not ly:
        return {"relabelled": 0, "reason": "no current season"}
    rows = conn.execute(text("""
        SELECT dep.player_id, dep.class_year,
               (SELECT c.years - c.current_year FROM contracts c
                WHERE c.playerID = dep.player_id AND c.isFinished = 0 AND c.current_level = :lvl
                ORDER BY c.id DESC LIMIT 1) AS left_after
        FROM draft_eligible_players dep
        WHERE dep.league_year_id = :ly AND dep.source = 'college'
    """), {"ly": int(ly), "lvl": COLLEGE_LEVEL}).all()
    changes = []
    for player_id, old, left_after in rows:
        # No college contract: he has left school, with nothing to go back to.
        new = DRAFT_GRADUATE if left_after is None else draft_class(int(left_after))
        if new != old:
            changes.append((int(player_id), new))
    if not dry_run:
        for player_id, new in changes:
            conn.execute(text(
                "UPDATE draft_eligible_players SET class_year = :c "
                "WHERE league_year_id = :ly AND player_id = :p"), {"c": new, "ly": int(ly), "p": player_id})
            conn.execute(text("""
                UPDATE draft_signing SET class_year = :c
                WHERE class_year IS NOT NULL AND draft_pick_id IN (
                    SELECT id FROM draft_picks WHERE league_year_id = :ly AND player_id = :p)
            """), {"c": new, "ly": int(ly), "p": player_id})
    return {"league_year_id": int(ly), "college_players": len(rows), "relabelled": len(changes)}
