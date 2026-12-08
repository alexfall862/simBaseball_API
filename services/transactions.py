# services/transactions.py
"""
Transaction system business logic.

Every public function takes a `conn` (caller manages commit/rollback),
validates preconditions, mutates contract tables, writes ledger entries,
and inserts a transaction_log row.
"""

import json
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy import MetaData, Table, and_, func, select, text, update, literal

logger = logging.getLogger("app")


# ---------------------------------------------------------------------------
# Table reflection (cached per-engine)
# ---------------------------------------------------------------------------

_table_cache: Dict[int, Dict[str, Table]] = {}


def _get_tables(engine) -> Dict[str, Table]:
    eid = id(engine)
    if eid not in _table_cache:
        md = MetaData()
        _table_cache[eid] = {
            "contracts": Table("contracts", md, autoload_with=engine),
            "details": Table("contractDetails", md, autoload_with=engine),
            "shares": Table("contractTeamShare", md, autoload_with=engine),
            "players": Table("simbbPlayers", md, autoload_with=engine),
            "organizations": Table("organizations", md, autoload_with=engine),
            "levels": Table("levels", md, autoload_with=engine),
            "teams": Table("teams", md, autoload_with=engine),
            "ledger": Table("org_ledger_entries", md, autoload_with=engine),
            "league_years": Table("league_years", md, autoload_with=engine),
            "game_weeks": Table("game_weeks", md, autoload_with=engine),
            "tx_log": Table("transaction_log", md, autoload_with=engine),
            "trade_proposals": Table("trade_proposals", md, autoload_with=engine),
        }
    return _table_cache[eid]


def _tables_from_conn(conn) -> Dict[str, Table]:
    return _get_tables(conn.engine)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_all_player_contracts(conn, player_id: int) -> List[Dict[str, Any]]:
    """Return all active contracts for a player (original + extensions)."""
    t = _tables_from_conn(conn)
    contracts = t["contracts"]
    rows = conn.execute(
        select(contracts)
        .where(and_(
            contracts.c.playerID == player_id,
            contracts.c.isFinished == 0,
        ))
    ).all()
    return [dict(r._mapping) for r in rows]


def _get_signing_budget(conn, org_id: int, league_year_id: int) -> Decimal:
    """Cash on hand minus sum of already-committed signing bonuses for the year."""
    t = _tables_from_conn(conn)
    orgs = t["organizations"]
    ledger = t["ledger"]
    ly = t["league_years"]

    # Seed capital
    cash = conn.execute(
        select(func.coalesce(orgs.c.cash, 0)).where(orgs.c.id == org_id)
    ).scalar_one()

    # Current league_year value
    ly_row = conn.execute(
        select(ly.c.league_year).where(ly.c.id == league_year_id)
    ).first()
    league_year_val = ly_row._mapping["league_year"] if ly_row else 0

    # Net ledger balance up to this year
    ledger_balance = conn.execute(
        select(func.coalesce(func.sum(ledger.c.amount), 0))
        .select_from(ledger.join(ly, ledger.c.league_year_id == ly.c.id))
        .where(and_(
            ledger.c.org_id == org_id,
            ly.c.league_year <= league_year_val,
        ))
    ).scalar_one()

    # Committed bonuses this year that have NOT yet been debited from the
    # ledger (signing-time bonuses are debited immediately; renewals, draft
    # and IFA bonuses are debited by year-start books). Counting a bonus
    # that is already in ledger_balance would subtract it twice.
    committed = conn.execute(text("""
        SELECT COALESCE(SUM(c.bonus), 0)
        FROM contracts c
        WHERE c.signingOrg = :org
          AND c.leagueYearSigned = :yr
          AND c.bonus > 0
          AND NOT EXISTS (
              SELECT 1 FROM org_ledger_entries l
              WHERE l.contract_id = c.id
                AND l.entry_type IN ('bonus', 'buyout')
          )
    """), {"org": org_id, "yr": league_year_val}).scalar_one()

    total_balance = Decimal(str(cash)) + Decimal(str(ledger_balance))
    return total_balance - Decimal(str(committed))


def _get_roster_count(conn, org_id: int, level_id: int) -> Dict[str, Any]:
    """Return {count, min_roster, max_roster, over_limit, under_limit} for an org at a level."""
    t = _tables_from_conn(conn)
    contracts = t["contracts"]
    details = t["details"]
    shares = t["shares"]
    levels = t["levels"]

    # Count active players held by this org at this level
    league_year_expr = contracts.c.leagueYearSigned + (details.c.year - literal(1))

    count = conn.execute(
        select(func.count(func.distinct(contracts.c.playerID)))
        .select_from(
            contracts
            .join(details, details.c.contractID == contracts.c.id)
            .join(shares, shares.c.contractDetailsID == details.c.id)
        )
        .where(and_(
            contracts.c.current_level == level_id,
            contracts.c.isFinished == 0,
            shares.c.orgID == org_id,
            shares.c.isHolder == 1,
            # IR players don't count against the active roster limit (MLB-07)
            func.coalesce(contracts.c.onIR, 0) == 0,
        ))
    ).scalar_one()

    # Get min/max roster for this level
    row = conn.execute(
        select(levels.c.min_roster, levels.c.max_roster).where(levels.c.id == level_id)
    ).first()

    min_roster = int(row[0]) if row and row[0] is not None else None
    max_roster = int(row[1]) if row and row[1] is not None else None

    return {
        "count": int(count),
        "min_roster": min_roster,
        "max_roster": max_roster,
        "over_limit": max_roster is not None and int(count) > max_roster,
        "under_limit": min_roster is not None and int(count) < min_roster,
    }


def _log_transaction(conn, *, transaction_type: str, league_year_id: int,
                     primary_org_id: int, secondary_org_id: int = None,
                     contract_id: int = None, player_id: int = None,
                     details: dict, executed_by: str = None,
                     notes: str = None) -> int:
    """Insert a row into transaction_log and return its id."""
    t = _tables_from_conn(conn)
    result = conn.execute(
        t["tx_log"].insert().values(
            transaction_type=transaction_type,
            league_year_id=league_year_id,
            primary_org_id=primary_org_id,
            secondary_org_id=secondary_org_id,
            contract_id=contract_id,
            player_id=player_id,
            details=json.dumps(details),
            executed_by=executed_by,
            notes=notes,
        )
    )
    return result.lastrowid


def _get_player_summary(conn, player_id: int) -> Dict[str, Any]:
    """Fetch minimal player bio for enriching transaction responses."""
    row = conn.execute(
        text("SELECT firstName, lastName, ptype FROM simbbPlayers WHERE id = :pid"),
        {"pid": player_id},
    ).first()
    if not row:
        return {}
    m = row._mapping
    return {"firstname": m["firstName"], "lastname": m["lastName"], "ptype": m["ptype"]}


def _get_contract_or_raise(conn, contract_id: int) -> Dict[str, Any]:
    """Fetch a single contract row or raise ValueError."""
    t = _tables_from_conn(conn)
    row = conn.execute(
        select(t["contracts"]).where(t["contracts"].c.id == contract_id)
    ).first()
    if not row:
        raise ValueError(f"Contract {contract_id} not found")
    return dict(row._mapping)


def _get_holder_org(conn, contract_id: int) -> Optional[int]:
    """Find the current holder org for a contract (current year share with isHolder=1)."""
    t = _tables_from_conn(conn)
    contracts = t["contracts"]
    details = t["details"]
    shares = t["shares"]

    c = _get_contract_or_raise(conn, contract_id)
    detail_row = conn.execute(
        select(details.c.id)
        .where(and_(
            details.c.contractID == contract_id,
            details.c.year == c["current_year"],
        ))
    ).first()
    if not detail_row:
        return None

    holder = conn.execute(
        select(shares.c.orgID)
        .where(and_(
            shares.c.contractDetailsID == detail_row._mapping["id"],
            shares.c.isHolder == 1,
        ))
    ).first()
    return holder._mapping["orgID"] if holder else None


# ---------------------------------------------------------------------------
# 2a. Core Roster Moves
# ---------------------------------------------------------------------------

def _assert_valid_level(conn, level_id: int) -> None:
    """Raise ValueError if level_id has no row in the levels table.

    Roster/ratings queries INNER JOIN the levels table, so moving a player to a
    level that doesn't exist (e.g. a frontend "Unassigned" sentinel) silently
    drops them from every roster view — an unrecoverable orphan (MLB-20). All
    level-changing moves validate the target here so an orphan can never form.
    """
    t = _tables_from_conn(conn)
    exists = conn.execute(
        select(func.count()).select_from(t["levels"]).where(t["levels"].c.id == level_id)
    ).scalar_one()
    if not exists:
        raise ValueError(
            f"Invalid roster level {level_id}: not a real level. "
            f"Players cannot be moved to an unassigned/non-existent level."
        )


def promote_player(conn, contract_id: int, target_level_id: int,
                   league_year_id: int, executed_by: str = None) -> Dict[str, Any]:
    """Move player to a higher level."""
    t = _tables_from_conn(conn)
    c = _get_contract_or_raise(conn, contract_id)

    if c["isFinished"]:
        raise ValueError("Cannot promote on a finished contract")
    _assert_valid_level(conn, target_level_id)

    current_level = c["current_level"]
    if target_level_id <= current_level:
        raise ValueError(
            f"Target level {target_level_id} must be higher than current {current_level}"
        )

    org_id = _get_holder_org(conn, contract_id)
    if org_id is None:
        raise ValueError("No holder org found for this contract")

    # Players age 17 and younger cannot be promoted above level 4
    if target_level_id > 4:
        age_row = conn.execute(
            text("SELECT age FROM simbbPlayers WHERE id = :pid"),
            {"pid": c["playerID"]},
        ).first()
        if age_row and int(age_row._mapping["age"]) <= 17:
            raise ValueError(
                f"Players age 17 and younger cannot be promoted above level 4 "
                f"(player age: {age_row._mapping['age']}, target level: {target_level_id})"
            )

    conn.execute(
        update(t["contracts"])
        .where(t["contracts"].c.id == contract_id)
        .values(current_level=target_level_id)
    )

    roster = _get_roster_count(conn, org_id, target_level_id)

    tx_id = _log_transaction(
        conn,
        transaction_type="promote",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=contract_id,
        player_id=c["playerID"],
        details={
            "from_level": current_level,
            "to_level": target_level_id,
        },
        executed_by=executed_by,
    )

    return {
        "transaction_id": tx_id,
        "contract_id": contract_id,
        "player_id": c["playerID"],
        "from_level": current_level,
        "to_level": target_level_id,
        "roster_warning": roster if roster["over_limit"] else None,
        "player": {
            **_get_player_summary(conn, c["playerID"]),
            "current_level": target_level_id,
            "on_ir": bool(c.get("onIR") or 0),
        },
    }


def demote_player(conn, contract_id: int, target_level_id: int,
                  league_year_id: int, executed_by: str = None) -> Dict[str, Any]:
    """Move player to a lower level."""
    t = _tables_from_conn(conn)
    c = _get_contract_or_raise(conn, contract_id)

    if c["isFinished"]:
        raise ValueError("Cannot demote on a finished contract")
    _assert_valid_level(conn, target_level_id)

    current_level = c["current_level"]
    if target_level_id >= current_level:
        raise ValueError(
            f"Target level {target_level_id} must be lower than current {current_level}"
        )

    org_id = _get_holder_org(conn, contract_id)
    if org_id is None:
        raise ValueError("No holder org found for this contract")

    conn.execute(
        update(t["contracts"])
        .where(t["contracts"].c.id == contract_id)
        .values(current_level=target_level_id)
    )

    tx_id = _log_transaction(
        conn,
        transaction_type="demote",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=contract_id,
        player_id=c["playerID"],
        details={
            "from_level": current_level,
            "to_level": target_level_id,
        },
        executed_by=executed_by,
    )

    return {
        "transaction_id": tx_id,
        "contract_id": contract_id,
        "player_id": c["playerID"],
        "from_level": current_level,
        "to_level": target_level_id,
        "player": {
            **_get_player_summary(conn, c["playerID"]),
            "current_level": target_level_id,
            "on_ir": bool(c.get("onIR") or 0),
        },
    }


def place_on_ir(conn, contract_id: int, league_year_id: int,
                executed_by: str = None) -> Dict[str, Any]:
    """Place a player on the injured reserve."""
    t = _tables_from_conn(conn)
    c = _get_contract_or_raise(conn, contract_id)

    if c["isFinished"]:
        raise ValueError("Cannot IR a finished contract")
    if c.get("onIR"):
        raise ValueError("Player is already on IR")

    org_id = _get_holder_org(conn, contract_id)
    if org_id is None:
        raise ValueError("No holder org found for this contract")

    # In season only a player who is hurt may be placed, and his term on the
    # list starts now (services/roster_rules.py; nothing until it is installed).
    from services import roster_rules
    roster_rules.check_il_placement(conn, c["playerID"])

    conn.execute(
        update(t["contracts"])
        .where(t["contracts"].c.id == contract_id)
        .values(onIR=1)
    )
    il_term = roster_rules.record_il_placement(
        conn, contract_id, c["playerID"], org_id, league_year_id)

    tx_id = _log_transaction(
        conn,
        transaction_type="ir_place",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=contract_id,
        player_id=c["playerID"],
        details={"level": c["current_level"]},
        executed_by=executed_by,
    )

    return {
        "transaction_id": tx_id,
        "contract_id": contract_id,
        "player_id": c["playerID"],
        "il_term": il_term,
        "player": {
            **_get_player_summary(conn, c["playerID"]),
            "current_level": c["current_level"],
            "on_ir": True,
        },
    }


def activate_from_ir(conn, contract_id: int, league_year_id: int,
                     executed_by: str = None) -> Dict[str, Any]:
    """Activate a player from the injured reserve."""
    t = _tables_from_conn(conn)
    c = _get_contract_or_raise(conn, contract_id)

    if not c.get("onIR"):
        raise ValueError("Player is not on IR")

    org_id = _get_holder_org(conn, contract_id)
    if org_id is None:
        raise ValueError("No holder org found for this contract")

    # He stays on the list for its minimum term (services/roster_rules.py).
    from services import roster_rules
    roster_rules.check_il_activation(conn, contract_id, league_year_id)

    # Repair orphaned players: if the contract sits at an invalid level (e.g. it
    # was moved to "Unassigned" while on IR), restore the level recorded when it
    # was placed on IR so the player reappears on a roster instead of vanishing
    # (MLB-20). The most recent ir_place transaction carries the prior level.
    restore_values = {"onIR": 0}
    active_level = c["current_level"]
    valid_level = conn.execute(
        select(func.count()).select_from(t["levels"])
        .where(t["levels"].c.id == active_level)
    ).scalar_one()
    if not valid_level:
        ir_row = conn.execute(
            select(t["tx_log"].c.details)
            .where(and_(
                t["tx_log"].c.contract_id == contract_id,
                t["tx_log"].c.transaction_type == "ir_place",
            ))
            .order_by(t["tx_log"].c.id.desc())
            .limit(1)
        ).first()
        prior_level = None
        if ir_row and ir_row[0]:
            details = ir_row[0]
            if isinstance(details, str):
                import json
                try:
                    details = json.loads(details)
                except ValueError:
                    details = {}
            prior_level = (details or {}).get("level")
        if not prior_level or not conn.execute(
            select(func.count()).select_from(t["levels"])
            .where(t["levels"].c.id == prior_level)
        ).scalar_one():
            raise ValueError(
                f"Player is at an invalid roster level ({active_level}) and no "
                f"prior level could be recovered. Assign them to a valid level "
                f"before activating."
            )
        restore_values["current_level"] = prior_level
        active_level = prior_level

    conn.execute(
        update(t["contracts"])
        .where(t["contracts"].c.id == contract_id)
        .values(**restore_values)
    )

    roster_rules.clear_il_term(conn, contract_id)
    roster = _get_roster_count(conn, org_id, active_level)

    tx_id = _log_transaction(
        conn,
        transaction_type="ir_activate",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=contract_id,
        player_id=c["playerID"],
        details={"level": active_level},
        executed_by=executed_by,
    )

    return {
        "transaction_id": tx_id,
        "contract_id": contract_id,
        "player_id": c["playerID"],
        "roster_warning": roster if roster["over_limit"] else None,
        "player": {
            **_get_player_summary(conn, c["playerID"]),
            "current_level": active_level,
            "on_ir": False,
        },
    }


def apply_redshirt(conn, contract_id: int, league_year_id: int,
                   executed_by: str = None) -> Dict[str, Any]:
    """Redshirt a (college) player.

    Mirrors the seeded redshirt model where a redshirt is a contract with
    ``isExtension = 1`` and one extra year of length (CBL-06). Flags the
    contract as a redshirt and extends its remaining length by one year so the
    player preserves a year of eligibility. Rejected if already redshirted.
    """
    t = _tables_from_conn(conn)
    c = _get_contract_or_raise(conn, contract_id)

    if c["isFinished"]:
        raise ValueError("Cannot redshirt a finished contract")
    if c.get("isExtension"):
        raise ValueError("Player is already redshirted")

    org_id = _get_holder_org(conn, contract_id)
    if org_id is None:
        raise ValueError("No holder org found for this contract")

    old_years = int(c.get("years") or 0)
    new_years = old_years + 1

    conn.execute(
        update(t["contracts"])
        .where(t["contracts"].c.id == contract_id)
        .values(isExtension=1, years=new_years)
    )

    tx_id = _log_transaction(
        conn,
        transaction_type="redshirt",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=contract_id,
        player_id=c["playerID"],
        details={"years_from": old_years, "years_to": new_years},
        executed_by=executed_by,
    )

    return {
        "transaction_id": tx_id,
        "contract_id": contract_id,
        "player_id": c["playerID"],
        "is_redshirt": True,
        "years": new_years,
        "player": {
            **_get_player_summary(conn, c["playerID"]),
            "current_level": c["current_level"],
            "on_ir": bool(c.get("onIR") or 0),
        },
    }


# ---------------------------------------------------------------------------
# 2b. Release
# ---------------------------------------------------------------------------

def release_player(conn, contract_id: int, org_id: int,
                   league_year_id: int, executed_by: str = None) -> Dict[str, Any]:
    """
    Release a player. Guaranteed money: contract stays active, salary flows.
    Set isHolder=0 on all remaining year shares for this org.
    """
    t = _tables_from_conn(conn)
    c = _get_contract_or_raise(conn, contract_id)

    if c["isFinished"]:
        raise ValueError("Contract is already finished")

    contracts = t["contracts"]
    details = t["details"]
    shares = t["shares"]

    # End-of-FA fallback deals (unsigned free agents parked on a roster) can
    # be released at no cost during the offseason: the contract simply ends,
    # nothing is owed and the player does not go through waivers.
    if c.get("fa_fallback"):
        from services.league_calendar import is_offseason
        if is_offseason(conn):
            conn.execute(
                update(contracts).where(contracts.c.id == contract_id)
                .values(isFinished=1, isActive=0)
            )
            tx_id = _log_transaction(
                conn,
                transaction_type="release",
                league_year_id=league_year_id,
                primary_org_id=org_id,
                contract_id=contract_id,
                player_id=c["playerID"],
                details={"fa_fallback": True, "years_remaining": 0,
                         "current_level": c["current_level"], "no_cost": True},
                executed_by=executed_by,
                notes="Fallback deal released during the offseason (no cost)",
            )
            return {
                "transaction_id": tx_id,
                "contract_id": contract_id,
                "player_id": c["playerID"],
                "years_remaining_on_books": 0,
                "fa_fallback_released": True,
                "waiver": {},
                "player": {
                    **_get_player_summary(conn, c["playerID"]),
                    "current_level": None,
                    "on_ir": False,
                },
            }

    # Get all detail IDs for remaining years (current_year onward)
    detail_rows = conn.execute(
        select(details.c.id, details.c.year)
        .where(and_(
            details.c.contractID == contract_id,
            details.c.year >= c["current_year"],
        ))
    ).all()

    detail_ids = [r._mapping["id"] for r in detail_rows]

    if detail_ids:
        conn.execute(
            update(shares)
            .where(and_(
                shares.c.contractDetailsID.in_(detail_ids),
                shares.c.orgID == org_id,
            ))
            .values(isHolder=0)
        )

    tx_id = _log_transaction(
        conn,
        transaction_type="release",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=contract_id,
        player_id=c["playerID"],
        details={
            "years_remaining": len(detail_ids),
            "current_level": c["current_level"],
            "affected_detail_ids": detail_ids,
        },
        executed_by=executed_by,
    )

    # Place on waivers (all released players, regardless of service time)
    waiver_info = {}
    try:
        from services.waivers import place_on_waivers
        from sqlalchemy import text as _sa_text

        # Get current week
        ts_row = conn.execute(
            _sa_text("SELECT week FROM timestamp_state WHERE id = 1")
        ).first()
        current_week = int(ts_row[0]) if ts_row else 0

        # Get service time for waiver record
        st_tbl = Table("player_service_time", MetaData(), autoload_with=conn.engine)
        svc_row = conn.execute(
            select(st_tbl.c.mlb_service_years)
            .where(st_tbl.c.player_id == c["playerID"])
        ).first()
        svc = int(svc_row._mapping["mlb_service_years"]) if svc_row else 0

        waiver_info = place_on_waivers(
            conn,
            player_id=c["playerID"],
            contract_id=contract_id,
            releasing_org_id=org_id,
            league_year_id=league_year_id,
            current_week=current_week,
            transaction_id=tx_id,
            last_level=c["current_level"],
            service_years=svc,
        )
    except Exception as e:
        logger.warning("Failed to place released player %d on waivers: %s",
                       c["playerID"], e)

    return {
        "transaction_id": tx_id,
        "contract_id": contract_id,
        "player_id": c["playerID"],
        "years_remaining_on_books": len(detail_ids),
        "waiver": waiver_info,
        "player": {
            **_get_player_summary(conn, c["playerID"]),
            "current_level": None,
            "on_ir": False,
        },
    }


# ---------------------------------------------------------------------------
# 2c. Buyout
# ---------------------------------------------------------------------------

def buyout_player(conn, contract_id: int, org_id: int,
                  buyout_amount: Decimal, league_year_id: int,
                  game_week_id: int, executed_by: str = None) -> Dict[str, Any]:
    """
    Buy out a player's contract.
    Original contract -> isFinished=1. New 1-year buyout contract created.
    Immediate ledger entry for the buyout amount.
    """
    t = _tables_from_conn(conn)
    c = _get_contract_or_raise(conn, contract_id)
    contracts = t["contracts"]
    details = t["details"]
    shares = t["shares"]
    ledger = t["ledger"]
    ly = t["league_years"]

    if c["isFinished"]:
        raise ValueError("Contract is already finished")

    # Check player buyout demand
    try:
        from services.player_demands import get_player_demand, compute_buyout_demand
        demand = get_player_demand(conn, c["playerID"], league_year_id, "buyout")
        if not demand:
            demand = compute_buyout_demand(
                conn, c["playerID"], contract_id, league_year_id, c["current_level"],
            )
        if demand and demand.get("buyout_price"):
            min_price = Decimal(demand["buyout_price"])
            if Decimal(str(buyout_amount)) < min_price:
                raise ValueError(
                    f"Buyout amount ({buyout_amount}) below player's minimum "
                    f"demand ({min_price})"
                )
    except ValueError:
        raise
    except Exception as e:
        logger.warning("Buyout demand check skipped: %s", e)

    # Resolve the year the buyout is booked in (upcoming year if offseason).
    from services.league_calendar import resolve_signing_year, is_offseason
    signing_ly_id, league_year_val = resolve_signing_year(conn, league_year_id)
    league_year_id = signing_ly_id
    if is_offseason(conn):
        game_week_id = None

    # 1. Finish the original contract
    conn.execute(
        update(contracts)
        .where(contracts.c.id == contract_id)
        .values(isFinished=1)
    )

    # 2. Create new buyout contract
    result = conn.execute(
        contracts.insert().values(
            playerID=c["playerID"],
            years=1,
            current_year=1,
            isExtension=0,
            isBuyout=1,
            isActive=1,
            bonus=buyout_amount,
            signingOrg=org_id,
            leagueYearSigned=league_year_val,
            isFinished=0,
            current_level=c["current_level"],
            onIR=0,
        )
    )
    new_contract_id = result.lastrowid

    # 3. Create contractDetails (year=1, salary=0)
    result = conn.execute(
        details.insert().values(
            contractID=new_contract_id,
            year=1,
            salary=Decimal("0.00"),
        )
    )
    new_detail_id = result.lastrowid

    # 4. Create contractTeamShare (isHolder=0 — player is released)
    conn.execute(
        shares.insert().values(
            contractDetailsID=new_detail_id,
            orgID=org_id,
            isHolder=0,
            salary_share=Decimal("1.00"),
        )
    )

    # 5. Immediate ledger entry
    ledger_result = conn.execute(
        ledger.insert().values(
            org_id=org_id,
            league_year_id=league_year_id,
            game_week_id=game_week_id,
            entry_type="buyout",
            amount=-buyout_amount,
            contract_id=new_contract_id,
            player_id=c["playerID"],
            note=f"Buyout of contract {contract_id}",
        )
    )

    tx_id = _log_transaction(
        conn,
        transaction_type="buyout",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=contract_id,
        player_id=c["playerID"],
        details={
            "original_contract_id": contract_id,
            "buyout_contract_id": new_contract_id,
            "buyout_amount": float(buyout_amount),
            "ledger_entry_id": ledger_result.lastrowid,
        },
        executed_by=executed_by,
    )

    return {
        "transaction_id": tx_id,
        "original_contract_id": contract_id,
        "buyout_contract_id": new_contract_id,
        "buyout_amount": float(buyout_amount),
        "player_id": c["playerID"],
        "player": {
            **_get_player_summary(conn, c["playerID"]),
            "current_level": None,
            "on_ir": False,
        },
    }


# ---------------------------------------------------------------------------
# 2d. Free Agents
# ---------------------------------------------------------------------------

def get_free_agents(conn) -> List[Dict[str, Any]]:
    """
    Return players who have no active contract with isHolder=1.
    Includes players with all contracts isFinished=1 and released players.
    """
    t = _tables_from_conn(conn)
    players = t["players"]
    contracts = t["contracts"]
    details = t["details"]
    shares = t["shares"]

    # Subquery: player_ids who have at least one active holder
    held_subq = (
        select(contracts.c.playerID)
        .select_from(
            contracts
            .join(details, details.c.contractID == contracts.c.id)
            .join(shares, shares.c.contractDetailsID == details.c.id)
        )
        .where(and_(
            contracts.c.isFinished == 0,
            shares.c.isHolder == 1,
        ))
        .group_by(contracts.c.playerID)
        .subquery()
    )

    # Players NOT in the held subquery who DO have at least one contract
    has_contract_subq = (
        select(contracts.c.playerID)
        .group_by(contracts.c.playerID)
        .subquery()
    )

    rows = conn.execute(
        select(
            players.c.id,
            players.c.firstname,
            players.c.lastname,
            players.c.age,
            players.c.ptype,
        )
        .where(and_(
            players.c.id.in_(select(has_contract_subq.c.playerID)),
            players.c.id.notin_(select(held_subq.c.playerID)),
        ))
        .order_by(players.c.lastname, players.c.firstname)
    ).all()

    return [
        {
            "player_id": r._mapping["id"],
            "player_name": f"{r._mapping['firstname']} {r._mapping['lastname']}",
            "age": r._mapping["age"],
            "position": r._mapping["ptype"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 2e. Sign Free Agent
# ---------------------------------------------------------------------------

def sign_free_agent(conn, player_id: int, org_id: int, years: int,
                    salaries: List[Decimal], bonus: Decimal,
                    level_id: int, league_year_id: int,
                    game_week_id: int, executed_by: str = None,
                    allow_auction: bool = False) -> Dict[str, Any]:
    """
    Sign a free agent to a new contract.

    Validates: player is actually free, not in an active auction (unless
    ``allow_auction``, used by the auction finalizer itself), years 1-5,
    salaries length matches, bonus within signing budget.
    """
    if not allow_auction:
        active_auction = conn.execute(text("""
            SELECT id, phase FROM fa_auction
            WHERE player_id = :pid AND phase IN ('open', 'listening', 'finalize')
            LIMIT 1
        """), {"pid": player_id}).first()
        if active_auction:
            raise ValueError(
                f"Player is in an active free-agent auction (auction "
                f"{active_auction[0]}, phase {active_auction[1]}); submit an "
                f"offer on the auction instead of signing directly"
            )
    t = _tables_from_conn(conn)
    contracts = t["contracts"]
    details_tbl = t["details"]
    shares_tbl = t["shares"]
    ledger = t["ledger"]
    ly = t["league_years"]

    # Validate years
    if not 1 <= years <= 5:
        raise ValueError("Contract length must be 1-5 years")
    if len(salaries) != years:
        raise ValueError(f"salaries list length ({len(salaries)}) must match years ({years})")
    from services.player_demands import check_veteran_minimum
    check_veteran_minimum(conn, player_id, level_id, salaries)

    # Validate player is a free agent
    held = conn.execute(
        select(func.count())
        .select_from(
            contracts
            .join(details_tbl, details_tbl.c.contractID == contracts.c.id)
            .join(shares_tbl, shares_tbl.c.contractDetailsID == details_tbl.c.id)
        )
        .where(and_(
            contracts.c.playerID == player_id,
            contracts.c.isFinished == 0,
            shares_tbl.c.isHolder == 1,
        ))
    ).scalar_one()
    if held > 0:
        raise ValueError("Player is not a free agent — they have an active holder")

    # Resolve the year this contract belongs to: the requested year in-season,
    # the UPCOMING year during the offseason. Offseason deals stamped with the
    # year that just ended never had their year-1 salary paid.
    from services.league_calendar import resolve_signing_year
    from services.league_calendar import is_offseason
    stats_league_year_id = league_year_id   # season whose stats price the deal
    signing_ly_id, league_year_val = resolve_signing_year(conn, league_year_id)
    league_year_id = signing_ly_id
    if is_offseason(conn):
        game_week_id = None          # offseason: no game week to attach to

    # Validate bonus budget (against the year the bonus is booked in)
    budget = _get_signing_budget(conn, org_id, league_year_id)
    if Decimal(str(bonus)) > budget:
        raise ValueError(
            f"Signing bonus ({bonus}) exceeds available budget ({budget})"
        )

    # Create contract
    result = conn.execute(
        contracts.insert().values(
            playerID=player_id,
            years=years,
            current_year=1,
            isExtension=0,
            isBuyout=0,
            isActive=1,
            bonus=bonus,
            signingOrg=org_id,
            leagueYearSigned=league_year_val,
            isFinished=0,
            current_level=level_id,
            onIR=0,
        )
    )
    new_contract_id = result.lastrowid

    # Create contractDetails + contractTeamShare for each year
    for yr in range(1, years + 1):
        det_result = conn.execute(
            details_tbl.insert().values(
                contractID=new_contract_id,
                year=yr,
                salary=salaries[yr - 1],
            )
        )
        conn.execute(
            shares_tbl.insert().values(
                contractDetailsID=det_result.lastrowid,
                orgID=org_id,
                isHolder=1,
                salary_share=Decimal("1.00"),
            )
        )

    # Immediate ledger entry for signing bonus
    ledger_entry_id = None
    if bonus > 0:
        ledger_result = conn.execute(
            ledger.insert().values(
                org_id=org_id,
                league_year_id=league_year_id,
                game_week_id=game_week_id,
                entry_type="bonus",
                amount=-Decimal(str(bonus)),
                contract_id=new_contract_id,
                player_id=player_id,
                note=f"Signing bonus for FA signing (contract {new_contract_id})",
            )
        )
        ledger_entry_id = ledger_result.lastrowid

    roster = _get_roster_count(conn, org_id, level_id)

    tx_id = _log_transaction(
        conn,
        transaction_type="signing",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=new_contract_id,
        player_id=player_id,
        details={
            "years": years,
            "salaries": [float(s) for s in salaries],
            "bonus": float(bonus),
            "level_id": level_id,
            "ledger_entry_id": ledger_entry_id,
        },
        executed_by=executed_by,
    )

    # Record to market history for pricing engine. WAR is the same blended
    # three-season MLB WAR demands are priced on (both sides of the $/WAR
    # rate must measure the same thing), from the season the caller was in.
    try:
        from services.market_pricing import record_signing_to_market
        from services.player_demands import get_blended_war
        war = get_blended_war(conn, player_id, stats_league_year_id, 9)
        total_value = sum(salaries) + bonus
        aav = total_value / years if years else total_value
        players_tbl = t["players"]
        p_row = conn.execute(
            select(players_tbl.c.age).where(players_tbl.c.id == player_id)
        ).first()
        p_age = int(p_row._mapping["age"]) if p_row else 25
        st_tbl = Table("player_service_time", MetaData(), autoload_with=conn.engine)
        svc_row = conn.execute(
            select(st_tbl.c.mlb_service_years).where(st_tbl.c.player_id == player_id)
        ).first()
        svc = int(svc_row._mapping["mlb_service_years"]) if svc_row else 0
        record_signing_to_market(
            conn, player_id, new_contract_id, war, total_value, aav,
            years, bonus, p_age, svc, league_year_id, "direct_signing",
        )
    except Exception as e:
        logger.warning("Failed to record signing to market history: %s", e)

    return {
        "transaction_id": tx_id,
        "contract_id": new_contract_id,
        "player_id": player_id,
        "years": years,
        "bonus": float(bonus),
        "roster_warning": roster if roster["over_limit"] else None,
    }


# ---------------------------------------------------------------------------
# 2f. Contract Extension
# ---------------------------------------------------------------------------

class ExtensionIneligible(ValueError):
    """Raised when a contract cannot be extended; ``code`` is for the UI."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def extension_eligibility(conn, contract_id: int,
                          org_id: Optional[int] = None) -> Dict[str, Any]:
    """
    Can this contract be extended now (and by ``org_id``)?

    Rule (2026-11-21): an MLB (level 9) contract in force and in its final
    season, whose player is FA-eligible (>= FA_THRESHOLD service years, i.e.
    not a minor-league renewal, pre-arb or arbitration player), with no
    extension already signed for it. Only the org holding the contract may
    extend it. Allowed at any time of year.

    Returns {"eligible", "code", "message", "holder_org_id", "service_years",
    "end_league_year"}; ``code`` is None when eligible.
    """
    from services.contract_ops import FA_THRESHOLD

    out: Dict[str, Any] = {"eligible": False, "code": None, "message": None,
                           "holder_org_id": None, "service_years": None,
                           "end_league_year": None}

    def no(code: str, message: str) -> Dict[str, Any]:
        out.update(code=code, message=message)
        return out

    c = conn.execute(text("""
        SELECT id, playerID, years, current_year, current_level, leagueYearSigned,
               isFinished, isActive, isBuyout
        FROM contracts WHERE id = :cid
    """), {"cid": int(contract_id)}).mappings().first()
    if not c:
        return no("not_found", f"Contract {contract_id} not found")
    if c["isFinished"] or not c["isActive"] or int(c["current_year"] or 0) < 1:
        return no("not_in_force", "Only a contract currently in force can be extended")
    if c["isBuyout"]:
        return no("not_eligible", "A buyout contract cannot be extended")
    if int(c["current_level"] or 0) != 9:
        return no("not_mlb", "Only MLB (level 9) contracts can be extended")
    if int(c["current_year"]) != int(c["years"]):
        return no("not_final_year", "Only a contract in its final season can be extended")

    holder = conn.execute(text("""
        SELECT cts.orgID FROM contractDetails cd
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE cd.contractID = :cid AND cd.year = :yr
        LIMIT 1
    """), {"cid": int(contract_id), "yr": int(c["current_year"])}).scalar()
    out["holder_org_id"] = int(holder) if holder is not None else None
    if holder is None:
        return no("not_holder", "The contract has no holding org (released players cannot be extended)")
    if org_id is not None and int(holder) != int(org_id):
        return no("not_holder", "Only the org holding this contract can extend it")

    svc = conn.execute(text(
        "SELECT mlb_service_years FROM player_service_time WHERE player_id = :p"
    ), {"p": int(c["playerID"])}).scalar()
    svc = int(svc or 0)
    out["service_years"] = svc
    if svc < FA_THRESHOLD:
        return no("not_fa_eligible",
                  f"Only free-agent-eligible players ({FA_THRESHOLD}+ service years) can be "
                  f"extended; this player has {svc}")

    end_year = int(c["leagueYearSigned"]) + int(c["years"])
    out["end_league_year"] = end_year
    pending = conn.execute(text("""
        SELECT 1 FROM contracts
        WHERE playerID = :p AND isExtension = 1 AND isFinished = 0
          AND leagueYearSigned = :ey AND id <> :cid
        LIMIT 1
    """), {"p": int(c["playerID"]), "ey": end_year, "cid": int(contract_id)}).first()
    if pending:
        return no("already_extended", "This contract already has a signed extension")

    out["eligible"] = True
    return out


def extend_contract(conn, contract_id: int, org_id: int, years: int,
                    salaries: List[Decimal], bonus: Decimal,
                    league_year_id: int, game_week_id: Optional[int] = None,
                    executed_by: str = None) -> Dict[str, Any]:
    """
    Extend an existing contract. Creates a new contract row (isExtension=1)
    starting the season after the current contract ends.

    Eligibility and the holder check: ``extension_eligibility``. The new row
    is stored *pending* (isActive=0, current_year=0) so roster, lineup and
    contract views keep listing the player once; End Season activates it
    (isActive=1, current_year=1) when the old contract expires. Salaries are
    paid by contract season, so nothing is paid before it starts.
    """
    t = _tables_from_conn(conn)
    contracts = t["contracts"]
    details_tbl = t["details"]
    shares_tbl = t["shares"]
    ledger = t["ledger"]
    ly = t["league_years"]

    c = _get_contract_or_raise(conn, contract_id)

    elig = extension_eligibility(conn, contract_id, org_id)
    if not elig["eligible"]:
        raise ExtensionIneligible(elig["code"], elig["message"])
    if not 1 <= years <= 5:
        raise ValueError("Extension length must be 1-5 years")
    if len(salaries) != years:
        raise ValueError(f"salaries length ({len(salaries)}) must match years ({years})")

    from services.player_demands import (
        check_veteran_minimum, effective_offer_value, offer_value_settings,
    )
    value_rules = offer_value_settings(conn)
    check_veteran_minimum(conn, c["playerID"], c["current_level"], salaries, value_rules)

    # Check player extension demand. The player values a bonus dollar at
    # (1 + bonus_value_premium), the same as in free agency.
    try:
        from services.player_demands import get_player_demand, compute_extension_demand
        demand = get_player_demand(conn, c["playerID"], league_year_id, "extension")
        if not demand:
            demand = compute_extension_demand(
                conn, c["playerID"], contract_id, league_year_id, c["current_level"],
            )
        if demand:
            if demand.get("min_aav"):
                value = effective_offer_value(sum(salaries), bonus,
                                              value_rules["bonus_value_premium"])
                offer_aav = value / years if years else value
                min_aav = Decimal(demand["min_aav"])
                if offer_aav < min_aav:
                    raise ValueError(
                        f"Extension value per year ({offer_aav:,.2f}, bonus counted at "
                        f"{1 + value_rules['bonus_value_premium']}x) below player's minimum "
                        f"demand ({min_aav:,.2f})"
                    )
            if demand.get("min_years") and years < int(demand["min_years"]):
                raise ValueError(
                    f"Extension years ({years}) below player's minimum "
                    f"demand ({demand['min_years']} years)"
                )
    except ValueError:
        raise
    except Exception as e:
        logger.warning("Extension demand check skipped: %s", e)

    # Validate bonus budget: paid today, out of cash not already promised to
    # the club's active free-agent offers.
    budget = _get_signing_budget(conn, org_id, league_year_id)
    if Decimal(str(bonus)) > budget:
        raise ValueError(
            f"Signing bonus ({bonus}) exceeds available budget ({budget})"
        )
    if Decimal(str(bonus)) > 0:
        from services.fa_auction import _fa_settings, reserved_commitments
        fa_st = _fa_settings(conn)
        if fa_st["reserve"]:
            reserved = reserved_commitments(conn, org_id, include_salary=fa_st["include_salary"])
            if Decimal(str(bonus)) > budget - reserved:
                raise ValueError(
                    f"Signing bonus ({Decimal(str(bonus)):,.2f}) is paid now but only "
                    f"{budget - reserved:,.2f} is available: cash {budget:,.2f} minus "
                    f"{reserved:,.2f} reserved by the club's active free-agent offers"
                )

    # Extension starts the year after original contract ends
    end_year = c["leagueYearSigned"] + c["years"]
    from services.league_calendar import is_offseason
    if is_offseason(conn):
        game_week_id = None          # offseason: no game week to attach to

    # Create extension contract, pending until End Season activates it
    result = conn.execute(
        contracts.insert().values(
            playerID=c["playerID"],
            years=years,
            current_year=0,
            isExtension=1,
            isBuyout=0,
            isActive=0,
            bonus=bonus,
            signingOrg=org_id,
            leagueYearSigned=end_year,
            isFinished=0,
            current_level=c["current_level"],
            onIR=0,
        )
    )
    ext_contract_id = result.lastrowid

    for yr in range(1, years + 1):
        det_result = conn.execute(
            details_tbl.insert().values(
                contractID=ext_contract_id,
                year=yr,
                salary=salaries[yr - 1],
            )
        )
        conn.execute(
            shares_tbl.insert().values(
                contractDetailsID=det_result.lastrowid,
                orgID=org_id,
                isHolder=1,
                salary_share=Decimal("1.00"),
            )
        )

    # Immediate ledger entry for bonus
    ext_ledger_entry_id = None
    if bonus > 0:
        ledger_result = conn.execute(
            ledger.insert().values(
                org_id=org_id,
                league_year_id=league_year_id,
                game_week_id=game_week_id,
                entry_type="bonus",
                amount=-Decimal(str(bonus)),
                contract_id=ext_contract_id,
                player_id=c["playerID"],
                note=f"Extension bonus (extends contract {contract_id})",
            )
        )
        ext_ledger_entry_id = ledger_result.lastrowid

    tx_id = _log_transaction(
        conn,
        transaction_type="extension",
        league_year_id=league_year_id,
        primary_org_id=org_id,
        contract_id=ext_contract_id,
        player_id=c["playerID"],
        details={
            "original_contract_id": contract_id,
            "extension_contract_id": ext_contract_id,
            "years": years,
            "salaries": [float(s) for s in salaries],
            "bonus": float(bonus),
            "starts_league_year": end_year,
            "ledger_entry_id": ext_ledger_entry_id,
        },
        executed_by=executed_by,
    )

    # Record to market history for pricing engine
    try:
        from services.market_pricing import record_signing_to_market
        from services.player_demands import get_blended_war
        war = get_blended_war(conn, c["playerID"], league_year_id, 9)
        total_value = sum(salaries) + bonus
        aav = total_value / years if years else total_value
        players_tbl = t["players"]
        p_row = conn.execute(
            select(players_tbl.c.age).where(players_tbl.c.id == c["playerID"])
        ).first()
        p_age = int(p_row._mapping["age"]) if p_row else 25
        st_tbl = Table("player_service_time", MetaData(), autoload_with=conn.engine)
        svc_row = conn.execute(
            select(st_tbl.c.mlb_service_years)
            .where(st_tbl.c.player_id == c["playerID"])
        ).first()
        svc = int(svc_row._mapping["mlb_service_years"]) if svc_row else 0
        record_signing_to_market(
            conn, c["playerID"], ext_contract_id, war, total_value, aav,
            years, bonus, p_age, svc, league_year_id, "extension",
        )
    except Exception as e:
        logger.warning("Failed to record extension to market history: %s", e)

    return {
        "transaction_id": tx_id,
        "original_contract_id": contract_id,
        "extension_contract_id": ext_contract_id,
        "player_id": c["playerID"],
        "years": years,
        "bonus": float(bonus),
        "starts_league_year": end_year,
    }


# ---------------------------------------------------------------------------
# 2g. Trade Execution
# ---------------------------------------------------------------------------

TRADE_MESSAGE_MAX = 500


def _trade_ids(values) -> List[int]:
    """Player ids from a request body; anything that is not a whole number
    is a malformed trade."""
    try:
        return [int(v) for v in (values or [])]
    except (TypeError, ValueError):
        raise ValueError("Player ids must be numbers")


def trade_shape_problems(org_a: int, org_b: int, players_to_b: List[int],
                         players_to_a: List[int], retention: Dict[str, Any] = None,
                         cash_a_to_b: Any = 0) -> List[str]:
    """What is wrong with a trade on its face, before any roster is read.
    Pure. ``players_to_b`` leave org A; ``players_to_a`` leave org B."""
    problems: List[str] = []
    if int(org_a) == int(org_b):
        problems.append("A club cannot trade with itself")
    if not players_to_b and not players_to_a:
        problems.append("Trade must include at least one player")
    if len(set(players_to_b)) != len(players_to_b) or len(set(players_to_a)) != len(players_to_a):
        problems.append("A player is listed twice")
    if set(players_to_b) & set(players_to_a):
        problems.append("A player cannot be on both sides of a trade")
    sender = {**{int(p): int(org_b) for p in players_to_a},
              **{int(p): int(org_a) for p in players_to_b}}
    for key, info in (retention or {}).items():
        try:
            pid = int(key)
        except (TypeError, ValueError):
            problems.append("Salary retention names something that is not a player")
            continue
        if pid not in sender:
            problems.append(f"Salary retention names player {pid}, who is not in the trade")
            continue
        try:
            pct = float((info or {}).get("retention_pct", 0))
        except (TypeError, ValueError):
            problems.append(f"Salary retention for player {pid} is not a number")
            continue
        if not 0 <= pct <= 1:
            problems.append(f"Salary retention for player {pid} must be between 0 and 100%")
        retaining = (info or {}).get("retaining_org_id")
        if retaining is not None and int(retaining) != sender[pid]:
            problems.append(f"Only the club trading player {pid} away can retain his salary")
    try:
        Decimal(str(cash_a_to_b or 0))
    except Exception:  # noqa: BLE001  (decimal raises its own family)
        problems.append("Cash must be a number")
    return problems


def _trade_holders(conn, player_ids: List[int]) -> Dict[int, int]:
    """The organisation holding each player's live contract."""
    if not player_ids:
        return {}
    ids = ", ".join(str(int(p)) for p in set(player_ids))
    return {int(r[0]): int(r[1]) for r in conn.execute(text(f"""
        SELECT c.playerID, cts.orgID
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.isFinished = 0 AND c.playerID IN ({ids})
    """)).all()}


def trade_roster_problems(holders: Dict[int, int], org_a: int, org_b: int,
                          players_to_b: List[int], players_to_a: List[int],
                          names: Dict[int, str] = None) -> List[str]:
    """Players a club is trading away but does not hold. Pure: ``holders``
    comes from ``_trade_holders``."""
    names = names or {}
    problems = []
    for sender, players in ((int(org_a), players_to_b), (int(org_b), players_to_a)):
        for pid in players:
            who = names.get(int(pid)) or f"Player {pid}"
            holder = holders.get(int(pid))
            if holder is None:
                problems.append(f"{who} has no active contract")
            elif holder != sender:
                problems.append(f"{who} is no longer with the club trading him")
    return problems


def describe_trade_players(conn, player_ids: List[int]) -> Dict[int, Dict[str, Any]]:
    """Who the players in a trade are, as they stand now: enough for a
    proposal to be read without loading either club's roster. No ratings."""
    if not player_ids:
        return {}
    ids = ", ".join(str(int(p)) for p in set(player_ids))
    out: Dict[int, Dict[str, Any]] = {}
    for r in conn.execute(text(f"""
        SELECT p.id, p.firstName, p.lastName, p.ptype, p.age FROM simbbPlayers p
        WHERE p.id IN ({ids})
    """)).mappings().all():
        out[int(r["id"])] = {
            "player_id": int(r["id"]),
            "name": f"{r['firstName']} {r['lastName']}".strip(),
            "ptype": r["ptype"], "age": r["age"],
            "listed_position": None, "level": None,
            "holder_org_id": None, "holder_abbrev": None,
            "salary": None, "years_remaining": None,
            "holder_share": None, "holder_salary": None,
        }
    # The live contract: an extension that has not started yet is not it.
    for r in conn.execute(text(f"""
        SELECT c.playerID, c.current_level, c.years, c.current_year, cd.salary,
               cts.orgID, cts.salary_share, o.org_abbrev
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        JOIN organizations o ON o.id = cts.orgID
        WHERE c.isFinished = 0 AND c.playerID IN ({ids})
        ORDER BY c.id DESC
    """)).mappings().all():
        row = out.get(int(r["playerID"]))
        if row is None:
            continue
        row.update({
            "level": int(r["current_level"]) if r["current_level"] is not None else None,
            "holder_org_id": int(r["orgID"]), "holder_abbrev": r["org_abbrev"],
            "salary": float(r["salary"]),
            "years_remaining": int(r["years"]) - int(r["current_year"]) + 1,
            # Less than 1 when clubs that traded him before still pay part.
            "holder_share": float(r["salary_share"]),
            "holder_salary": round(float(r["salary"]) * float(r["salary_share"]), 2),
        })
    try:
        from services.listed_position import POSITION_DISPLAY
        for pid, code in conn.execute(text(f"""
            SELECT player_id, position_code FROM player_listed_position
            WHERE player_id IN ({ids})
        """)).all():
            if int(pid) in out:
                out[int(pid)]["listed_position"] = POSITION_DISPLAY.get(code, code)
    except Exception as e:  # noqa: BLE001  (positions are a nicety, not the trade)
        logger.warning("trade players: listed positions unavailable: %s", e)
    return out


# contractTeamShare.salary_share is DECIMAL(5,2): shares are kept in
# hundredths, and every split is made so the parts still add to the whole.
SHARE_STEP = Decimal("0.01")


def split_holder_share(holder_share, retention_pct) -> tuple:
    """Split what the club trading a player is paying into what it keeps
    and what it passes on. ``retention_pct`` (0 to 1) is a share of what
    that club pays NOW, not of the whole salary, so it means the same thing
    however many times the player has been traded. Returns (kept, passed);
    they always add back to ``holder_share`` exactly."""
    held = Decimal(str(holder_share))
    pct = Decimal(str(retention_pct or 0))
    if not Decimal("0") <= pct <= Decimal("1"):
        raise ValueError("Salary retention must be between 0 and 100%")
    kept = (held * pct).quantize(SHARE_STEP)
    kept = min(max(kept, Decimal("0")), held)
    return kept, held - kept


def plan_share_transfer(rows: List[Dict[str, Any]], from_org: int, to_org: int,
                        retention_pct=0, released: bool = False) -> Dict[str, Any]:
    """What moving one contract year from its holder to another club does to
    that year's share rows. Pure: ``rows`` are the year's contractTeamShare
    rows ({id, orgID, salary_share, isHolder}), every club's.

    The holder's row stops being the holder and keeps its retained part. The
    rest goes to the receiving club: onto a row it already has for this year
    (a share it retained in an earlier trade) or onto a new one. Shares other
    clubs retained before are not touched, so the year still adds up.

    ``released`` is for a waiver claim: the club that released the player
    is no longer his holder but still pays its share, and that share is
    what the claiming club takes.

    Returns {"holder": {id, share, old_share, old_isHolder}, "receiver":
    {id or None, share, old_share, old_isHolder}}."""
    theirs = [r for r in rows if int(r["orgID"]) == int(from_org)]
    holders = [r for r in theirs if int(r["isHolder"]) == 1]
    if released and not holders and theirs:
        # The share it is still paying: its largest, should it have several.
        holders = [max(theirs, key=lambda r: (Decimal(str(r["salary_share"])), -r["id"]))]
    if len(holders) != 1:
        raise ValueError(
            f"Club {from_org} does not hold this contract year" if not holders
            else f"Club {from_org} holds this contract year more than once")
    holder = holders[0]
    kept, passed = split_holder_share(holder["salary_share"], retention_pct)
    plan = {
        "holder": {"id": holder["id"], "share": kept,
                   "old_share": Decimal(str(holder["salary_share"])),
                   "old_isHolder": int(holder["isHolder"])},
        "receiver": {"id": None, "share": passed, "old_share": None, "old_isHolder": None},
    }
    existing = [r for r in rows if int(r["orgID"]) == int(to_org) and r["id"] != holder["id"]]
    if existing:
        # One row per club and year: lowest id, should old data hold several.
        mine = min(existing, key=lambda r: r["id"])
        old = Decimal(str(mine["salary_share"]))
        plan["receiver"] = {"id": mine["id"], "share": old + passed,
                            "old_share": old, "old_isHolder": int(mine["isHolder"])}
    return plan


def transfer_contract_shares(conn, detail_ids: List[int], from_org: int, to_org: int,
                             retention_pct=0, player_id: int = None,
                             released: bool = False) -> List[Dict[str, Any]]:
    """Move the given contract years from the club holding them to another,
    with the holder keeping ``retention_pct`` of what it pays. Used by trades
    and by waiver claims. Returns what a rollback needs to undo it."""
    if not detail_ids:
        return []
    t = _tables_from_conn(conn)
    shares_tbl = t["shares"]
    by_detail: Dict[int, List[Dict[str, Any]]] = {}
    for r in conn.execute(
        select(shares_tbl.c.id, shares_tbl.c.contractDetailsID, shares_tbl.c.orgID,
               shares_tbl.c.salary_share, shares_tbl.c.isHolder)
        .where(shares_tbl.c.contractDetailsID.in_(detail_ids))
    ).mappings().all():
        by_detail.setdefault(int(r["contractDetailsID"]), []).append(dict(r))

    mutations = []
    for detail_id in detail_ids:
        rows = by_detail.get(int(detail_id), [])
        created_holder_id = None
        if not rows:
            # A year nobody has a row for is the holder's in full: write that
            # down first, so the split below has something to split.
            created_holder_id = conn.execute(shares_tbl.insert().values(
                contractDetailsID=detail_id, orgID=from_org, isHolder=1,
                salary_share=Decimal("1.00"),
            )).lastrowid
            rows = [{"id": created_holder_id, "orgID": from_org,
                     "salary_share": Decimal("1.00"), "isHolder": 1}]
        plan = plan_share_transfer(rows, from_org, to_org, retention_pct, released=released)
        holder, receiver = plan["holder"], plan["receiver"]
        conn.execute(update(shares_tbl).where(shares_tbl.c.id == holder["id"])
                     .values(isHolder=0, salary_share=holder["share"]))
        new_share_id = None
        if receiver["id"] is None:
            new_share_id = conn.execute(shares_tbl.insert().values(
                contractDetailsID=detail_id, orgID=to_org, isHolder=1,
                salary_share=receiver["share"],
            )).lastrowid
        else:
            conn.execute(update(shares_tbl).where(shares_tbl.c.id == receiver["id"])
                         .values(isHolder=1, salary_share=receiver["share"]))
        mutations.append({
            "detail_id": int(detail_id), "player_id": player_id,
            "old_org": int(from_org), "new_org": int(to_org),
            # What the holder's row was, by id: undone exactly on rollback.
            "old_share_id": int(holder["id"]),
            "old_salary_share": float(holder["old_share"]),
            "old_isHolder": holder["old_isHolder"],
            "new_share_id": new_share_id,
            # Set when the receiving club already had a row for this year.
            "merged_share_id": receiver["id"],
            "merged_old_salary_share": (float(receiver["old_share"])
                                        if receiver["old_share"] is not None else None),
            "merged_old_isHolder": receiver["old_isHolder"],
            "created_holder_share_id": created_holder_id,
        })
    return mutations


def contract_share_report(conn, player_id: int) -> Dict[str, Any]:
    """Who pays what of a player's live contracts, year by year: every club
    with a share, the dollars that share is, and whether each year adds up to
    the whole salary. For checking a player traded several times."""
    rows = conn.execute(text("""
        SELECT c.id AS contract_id, c.years, c.current_year, c.isExtension,
               cd.id AS detail_id, cd.year, cd.salary,
               cts.id AS share_id, cts.orgID, cts.salary_share, cts.isHolder,
               o.org_abbrev
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id
        LEFT JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
        LEFT JOIN organizations o ON o.id = cts.orgID
        WHERE c.playerID = :pid AND c.isFinished = 0
        ORDER BY c.id, cd.year, cts.isHolder DESC, cts.id
    """), {"pid": int(player_id)}).mappings().all()
    contracts: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        contract = contracts.setdefault(int(r["contract_id"]), {
            "contract_id": int(r["contract_id"]), "years": int(r["years"]),
            "current_year": int(r["current_year"]),
            "is_extension": bool(r["isExtension"]), "seasons": {},
        })
        season = contract["seasons"].setdefault(int(r["year"]), {
            "year": int(r["year"]), "detail_id": int(r["detail_id"]),
            "salary": float(r["salary"]), "past": int(r["year"]) < int(r["current_year"]),
            "shares": [],
        })
        if r["share_id"] is not None:
            share = Decimal(str(r["salary_share"]))
            season["shares"].append({
                "org_id": int(r["orgID"]), "org_abbrev": r["org_abbrev"],
                "is_holder": bool(r["isHolder"]), "share": float(share),
                "amount": float((Decimal(str(r["salary"])) * share).quantize(Decimal("0.01"))),
            })
    balanced = True
    out = []
    for contract in contracts.values():
        seasons = []
        for season in sorted(contract["seasons"].values(), key=lambda x: x["year"]):
            total = sum(Decimal(str(x["share"])) for x in season["shares"])
            season["total_share"] = float(total)
            season["holders"] = sum(1 for x in season["shares"] if x["is_holder"])
            # A year with no rows is the holder's in full; a released player's
            # years have no holder but must still add up.
            season["balanced"] = (not season["shares"]) or (total == Decimal("1") and season["holders"] <= 1)
            if not season["past"] and not season["balanced"]:
                balanced = False
            seasons.append(season)
        contract["seasons"] = seasons
        out.append(contract)
    return {"player_id": int(player_id), "balanced": balanced, "contracts": out}


def audit_contract_shares(conn, limit: int = 200) -> Dict[str, Any]:
    """Live contract years, this one and later, whose shares do not add to
    the whole salary or that have more than one holder."""
    rows = conn.execute(text("""
        SELECT c.playerID, p.firstName, p.lastName, c.id AS contract_id, cd.year,
               SUM(cts.salary_share) AS total_share, SUM(cts.isHolder) AS holders
        FROM contracts c
        JOIN simbbPlayers p ON p.id = c.playerID
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year >= c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
        WHERE c.isFinished = 0
        GROUP BY c.playerID, p.firstName, p.lastName, c.id, cd.year
        HAVING SUM(cts.salary_share) <> 1 OR SUM(cts.isHolder) > 1
        ORDER BY c.playerID, c.id, cd.year
        LIMIT :limit
    """), {"limit": int(limit)}).mappings().all()
    return {"count": len(rows), "years": [{
        "player_id": int(r["playerID"]),
        "player_name": f"{r['firstName']} {r['lastName']}".strip(),
        "contract_id": int(r["contract_id"]), "year": int(r["year"]),
        "total_share": float(r["total_share"]), "holders": int(r["holders"]),
    } for r in rows]}


def trade_payroll_relief(pieces_out: List[Dict[str, Any]],
                         pieces_in: List[Dict[str, Any]]) -> Decimal:
    """What a trade takes off a club's payroll this season: the salary it
    stops paying on the players it sends, less what it takes on. Each piece
    is {"paying": what the club trading him pays now, "retention": 0 to 1}.
    Negative when the club takes on more than it sheds. Pure."""
    def moved(pieces):
        total = Decimal("0")
        for piece in pieces:
            _kept, passed = split_holder_share(Decimal("1"), piece.get("retention") or 0)
            total += Decimal(str(piece.get("paying") or 0)) * passed
        return total
    return moved(pieces_out) - moved(pieces_in)


def trade_cash_problems(cash_paid, relief, cash_on_hand, who: str = "The club") -> List[str]:
    """A club may pay cash in a trade when the trade still leaves it ahead
    this season (the salary it sheds covers the cash), or when it has the
    cash to pay. A club in debt can therefore send cash with a contract it
    is unloading, but cannot buy players with money it does not have. Pure."""
    paid = Decimal(str(cash_paid or 0))
    if paid <= 0:
        return []
    if paid <= Decimal(str(relief or 0)) or paid <= Decimal(str(cash_on_hand or 0)):
        return []
    return [f"{who} cannot pay ${paid:,.0f} in cash: it is more than the "
            f"${max(Decimal('0'), Decimal(str(relief or 0))):,.0f} in salary the trade takes off "
            f"its books this season, and more than the cash it has"]


def validate_trade(conn, org_a: int, org_b: int, trade: Dict[str, Any],
                   mlb_only: bool = False, league_year_id: int = None) -> None:
    """Refuse a trade that is malformed, that moves a player his club does
    not hold, or whose cash the paying club cannot justify. Raises
    ValueError naming every problem. The cash rule needs ``league_year_id``."""
    players_to_b = _trade_ids(trade.get("players_to_b"))
    players_to_a = _trade_ids(trade.get("players_to_a"))
    problems = trade_shape_problems(org_a, org_b, players_to_b, players_to_a,
                                    trade.get("salary_retention"), trade.get("cash_a_to_b", 0))
    if mlb_only:
        from services.org_constants import MLB_ORG_MIN, MLB_ORG_MAX
        if not all(MLB_ORG_MIN <= int(o) <= MLB_ORG_MAX for o in (org_a, org_b)):
            problems.append("Only MLB organizations can propose trades")
    if not problems:
        everyone = players_to_b + players_to_a
        described = describe_trade_players(conn, everyone)
        names = {pid: d["name"] for pid, d in described.items()}
        problems = trade_roster_problems(_trade_holders(conn, everyone), org_a, org_b,
                                         players_to_b, players_to_a, names)
        cash = Decimal(str(trade.get("cash_a_to_b", 0) or 0))
        if not problems and cash != 0 and league_year_id:
            retention = {str(k): v for k, v in (trade.get("salary_retention") or {}).items()}
            def pieces(ids):
                return [{"paying": (described.get(pid) or {}).get("holder_salary") or 0,
                         "retention": (retention.get(str(pid)) or {}).get("retention_pct", 0)}
                        for pid in ids]
            relief_a = trade_payroll_relief(pieces(players_to_b), pieces(players_to_a))
            payer, relief = (org_a, relief_a) if cash > 0 else (org_b, -relief_a)
            abbrev = conn.execute(text("SELECT org_abbrev FROM organizations WHERE id = :o"),
                                  {"o": int(payer)}).scalar()
            problems = trade_cash_problems(abs(cash), relief,
                                           _get_signing_budget(conn, int(payer), int(league_year_id)),
                                           abbrev or f"Club {payer}")
    if problems:
        raise ValueError("; ".join(problems))


def execute_trade(conn, trade_details: Dict[str, Any], league_year_id: int,
                  game_week_id: Optional[int], executed_by: str = None) -> Dict[str, Any]:
    """
    Execute a trade between two orgs.

    trade_details:
        org_a_id, org_b_id,
        players_to_b: [player_id, ...],
        players_to_a: [player_id, ...],
        salary_retention: {str(player_id): {retaining_org_id, retention_pct}},
        cash_a_to_b: float (positive = A sends to B)
    """
    t = _tables_from_conn(conn)
    contracts = t["contracts"]
    details_tbl = t["details"]
    shares_tbl = t["shares"]
    ledger = t["ledger"]
    ly = t["league_years"]

    org_a = trade_details["org_a_id"]
    org_b = trade_details["org_b_id"]
    # A player his club no longer holds would otherwise end up with two
    # holders: check again here, however long ago the trade was agreed.
    validate_trade(conn, org_a, org_b, trade_details, league_year_id=league_year_id)
    players_to_b = _trade_ids(trade_details.get("players_to_b"))
    players_to_a = _trade_ids(trade_details.get("players_to_a"))
    # Keys arrive as strings from JSON and as numbers from Python callers.
    retention_map = {str(k): v for k, v in (trade_details.get("salary_retention") or {}).items()}
    cash_a_to_b = Decimal(str(trade_details.get("cash_a_to_b", 0) or 0))

    ly_row = conn.execute(
        select(ly.c.league_year).where(ly.c.id == league_year_id)
    ).first()
    league_year_val = ly_row._mapping["league_year"]

    share_mutations = []

    # -- Bulk-fetch all data needed for player moves in 3 queries ----------
    all_player_ids = list(set(players_to_b + players_to_a))
    if not all_player_ids:
        raise ValueError("Trade must include at least one player")

    # 1) All active contracts for traded players
    all_contracts_rows = conn.execute(
        select(contracts)
        .where(and_(
            contracts.c.playerID.in_(all_player_ids),
            contracts.c.isFinished == 0,
        ))
    ).all()
    if not all_contracts_rows:
        raise ValueError("No active contracts found for any traded players")

    # Build {player_id: [contract_dicts]}
    contracts_by_player: Dict[int, list] = {}
    contract_ids = []
    contract_current_year: Dict[int, int] = {}
    for r in all_contracts_rows:
        m = dict(r._mapping)
        contracts_by_player.setdefault(m["playerID"], []).append(m)
        contract_ids.append(m["id"])
        contract_current_year[m["id"]] = m["current_year"]

    # Validate every traded player has at least one contract
    for pid in all_player_ids:
        if pid not in contracts_by_player:
            raise ValueError(f"No active contracts found for player {pid}")

    # 2) All future detail rows for those contracts
    all_details_rows = conn.execute(
        select(details_tbl.c.id, details_tbl.c.contractID, details_tbl.c.year)
        .where(details_tbl.c.contractID.in_(contract_ids))
    ).all()

    # Filter to future years and group by contract
    details_by_contract: Dict[int, list] = {}
    all_detail_ids = []
    for r in all_details_rows:
        m = r._mapping
        cid = m["contractID"]
        if m["year"] >= contract_current_year[cid]:
            details_by_contract.setdefault(cid, []).append(
                {"id": m["id"], "year": m["year"]}
            )
            all_detail_ids.append(m["id"])

    # -- Apply moves --------------------------------------------------------
    def _move_player(player_id: int, from_org: int, to_org: int):
        retention_info = retention_map.get(str(player_id)) or {}
        retention_pct = Decimal(str(retention_info.get("retention_pct", 0) or 0))
        detail_ids = [fd["id"] for pc in contracts_by_player[player_id]
                      for fd in details_by_contract.get(pc["id"], [])]
        share_mutations.extend(transfer_contract_shares(
            conn, detail_ids, from_org, to_org, retention_pct, player_id=player_id))

    # Move players A→B
    for pid in players_to_b:
        _move_player(pid, org_a, org_b)

    # Move players B→A
    for pid in players_to_a:
        _move_player(pid, org_b, org_a)

    # Cash considerations
    trade_ledger_ids = []
    if cash_a_to_b != 0:
        r1 = conn.execute(
            ledger.insert().values(
                org_id=org_a,
                league_year_id=league_year_id,
                game_week_id=game_week_id,
                entry_type="trade_cash",
                amount=-cash_a_to_b,
                contract_id=None,
                player_id=None,
                note=f"Trade cash (org {org_a} → org {org_b})",
            )
        )
        trade_ledger_ids.append(r1.lastrowid)
        r2 = conn.execute(
            ledger.insert().values(
                org_id=org_b,
                league_year_id=league_year_id,
                game_week_id=game_week_id,
                entry_type="trade_cash",
                amount=cash_a_to_b,
                contract_id=None,
                player_id=None,
                note=f"Trade cash (org {org_a} → org {org_b})",
            )
        )
        trade_ledger_ids.append(r2.lastrowid)

    # Merge rollback data into trade_details for the log
    rollback_details = {
        **trade_details,
        "share_mutations": share_mutations,
        "ledger_entry_ids": trade_ledger_ids,
        # Each player's level when he was traded, so a club's page can say
        # which trades moved a player on or off an MLB roster.
        "player_levels": {
            str(pid): rows[0]["current_level"]
            for pid, rows in contracts_by_player.items() if rows
        },
    }

    tx_id = _log_transaction(
        conn,
        transaction_type="trade",
        league_year_id=league_year_id,
        primary_org_id=org_a,
        secondary_org_id=org_b,
        details=rollback_details,
        executed_by=executed_by,
    )

    return {
        "transaction_id": tx_id,
        "org_a_id": org_a,
        "org_b_id": org_b,
        "players_to_b": players_to_b,
        "players_to_a": players_to_a,
        "cash_a_to_b": float(cash_a_to_b),
    }


# ---------------------------------------------------------------------------
# 2h. Trade Proposal Workflow
# ---------------------------------------------------------------------------

def create_trade_proposal(conn, proposing_org_id: int, receiving_org_id: int,
                          league_year_id: int,
                          proposal: Dict[str, Any]) -> Dict[str, Any]:
    """Create a new trade proposal. Refused if it is malformed or names a
    player the club trading him does not hold."""
    validate_trade(conn, proposing_org_id, receiving_org_id, proposal, mlb_only=True,
                   league_year_id=league_year_id)
    message = proposal.get("message")
    if message is not None:
        proposal = {**proposal, "message": str(message).strip()[:TRADE_MESSAGE_MAX] or None}
    t = _tables_from_conn(conn)
    result = conn.execute(
        t["trade_proposals"].insert().values(
            proposing_org_id=proposing_org_id,
            receiving_org_id=receiving_org_id,
            league_year_id=league_year_id,
            status="proposed",
            proposal=json.dumps(proposal),
        )
    )
    return {"proposal_id": result.lastrowid, "status": "proposed"}


def get_trade_proposals(conn, org_id: int = None,
                        status: str = None,
                        limit: int = 50,
                        offset: int = 0) -> Dict[str, Any]:
    """List trade proposals with optional filters and pagination.

    Returns {"proposals": [...], "total": int, "limit": int, "offset": int}.
    """
    t = _tables_from_conn(conn)
    tp = t["trade_proposals"]

    conditions = []
    if org_id is not None:
        conditions.append(
            (tp.c.proposing_org_id == org_id) | (tp.c.receiving_org_id == org_id)
        )
    if status is not None:
        conditions.append(tp.c.status == status)

    # Total count (for pagination metadata)
    count_stmt = select(func.count()).select_from(tp)
    if conditions:
        count_stmt = count_stmt.where(and_(*conditions))
    total = conn.execute(count_stmt).scalar_one()

    # Paginated rows
    stmt = select(tp)
    if conditions:
        stmt = stmt.where(and_(*conditions))
    stmt = stmt.order_by(tp.c.proposed_at.desc()).limit(limit).offset(offset)

    rows = conn.execute(stmt).all()
    results = []
    for r in rows:
        d = dict(r._mapping)
        if isinstance(d.get("proposal"), str):
            d["proposal"] = json.loads(d["proposal"])
        results.append(d)
    _describe_proposals(conn, results)
    return {"proposals": results, "total": total, "limit": limit, "offset": offset}


_OPEN_TRADE_STATUSES = ("proposed", "counterparty_accepted")


def _describe_proposals(conn, proposals: List[Dict[str, Any]]) -> None:
    """Add to each proposal who its players and clubs are, and, while it can
    still go through, anything that would now stop it."""
    if not proposals:
        return
    everyone: List[int] = []
    for d in proposals:
        body = d.get("proposal") or {}
        everyone += [int(p) for p in (body.get("players_to_b") or []) + (body.get("players_to_a") or [])]
    described = describe_trade_players(conn, everyone)
    org_ids = {int(d[k]) for d in proposals for k in ("proposing_org_id", "receiving_org_id")}
    abbrevs = {int(r[0]): r[1] for r in conn.execute(text(
        f"SELECT id, org_abbrev FROM organizations WHERE id IN ({', '.join(str(o) for o in org_ids)})"
    )).all()}
    holders = {pid: info["holder_org_id"] for pid, info in described.items()
               if info["holder_org_id"] is not None}
    names = {pid: info["name"] for pid, info in described.items()}
    for d in proposals:
        body = d.get("proposal") or {}
        to_b = [int(p) for p in body.get("players_to_b") or []]
        to_a = [int(p) for p in body.get("players_to_a") or []]
        d["proposing_org_abbrev"] = abbrevs.get(int(d["proposing_org_id"]))
        d["receiving_org_abbrev"] = abbrevs.get(int(d["receiving_org_id"]))
        d["players"] = {str(pid): described[pid] for pid in to_b + to_a if pid in described}
        d["problems"] = (trade_roster_problems(holders, d["proposing_org_id"], d["receiving_org_id"],
                                               to_b, to_a, names)
                         if d.get("status") in _OPEN_TRADE_STATUSES else [])


def get_trade_proposal(conn, proposal_id: int) -> Dict[str, Any]:
    """Get a single trade proposal by ID."""
    t = _tables_from_conn(conn)
    tp = t["trade_proposals"]
    row = conn.execute(
        select(tp).where(tp.c.id == proposal_id)
    ).first()
    if not row:
        raise ValueError(f"Trade proposal {proposal_id} not found")
    d = dict(row._mapping)
    if isinstance(d.get("proposal"), str):
        d["proposal"] = json.loads(d["proposal"])
    _describe_proposals(conn, [d])
    return d


def trade_parties(conn, proposal_id: int) -> Dict[str, int]:
    """The two clubs of a proposal, for checking who is acting on it."""
    t = _tables_from_conn(conn)
    tp = t["trade_proposals"]
    row = conn.execute(
        select(tp.c.proposing_org_id, tp.c.receiving_org_id).where(tp.c.id == proposal_id)
    ).first()
    if not row:
        raise ValueError(f"Trade proposal {proposal_id} not found")
    return {"proposing_org_id": int(row[0]), "receiving_org_id": int(row[1])}


def _update_proposal_status(conn, proposal_id: int, new_status: str,
                            valid_from: List[str],
                            note: str = None,
                            timestamp_col: str = None) -> Dict[str, Any]:
    """Generic status transition for trade proposals."""
    t = _tables_from_conn(conn)
    tp = t["trade_proposals"]

    # Validate current status with a lightweight column fetch
    row = conn.execute(
        select(tp.c.status).where(tp.c.id == proposal_id)
    ).first()
    if not row:
        raise ValueError(f"Trade proposal {proposal_id} not found")
    if row._mapping["status"] not in valid_from:
        raise ValueError(
            f"Cannot transition from '{row._mapping['status']}' to '{new_status}'"
        )

    values = {"status": new_status}
    if note is not None:
        if timestamp_col == "admin_acted_at":
            values["admin_note"] = note
        else:
            values["counterparty_note"] = note
    if timestamp_col:
        values[timestamp_col] = datetime.utcnow()

    conn.execute(
        update(tp).where(tp.c.id == proposal_id).values(**values)
    )
    return get_trade_proposal(conn, proposal_id)


def accept_trade_proposal(conn, proposal_id: int,
                          note: str = None) -> Dict[str, Any]:
    # A proposal can sit for weeks: do not accept one that can no longer
    # happen as written.
    t = _tables_from_conn(conn)
    tp = t["trade_proposals"]
    row = conn.execute(select(tp).where(tp.c.id == proposal_id)).first()
    if not row:
        raise ValueError(f"Trade proposal {proposal_id} not found")
    current = dict(row._mapping)
    if current["status"] == "proposed":
        body = current["proposal"]
        if isinstance(body, str):
            body = json.loads(body)
        validate_trade(conn, current["proposing_org_id"], current["receiving_org_id"], body,
                       league_year_id=current["league_year_id"])
    return _update_proposal_status(
        conn, proposal_id, "counterparty_accepted",
        valid_from=["proposed"],
        note=note, timestamp_col="counterparty_acted_at",
    )


def reject_trade_proposal(conn, proposal_id: int,
                          note: str = None) -> Dict[str, Any]:
    return _update_proposal_status(
        conn, proposal_id, "counterparty_rejected",
        valid_from=["proposed"],
        note=note, timestamp_col="counterparty_acted_at",
    )


def cancel_trade_proposal(conn, proposal_id: int) -> Dict[str, Any]:
    return _update_proposal_status(
        conn, proposal_id, "cancelled",
        valid_from=["proposed", "counterparty_accepted"],
    )


def admin_reject_trade(conn, proposal_id: int,
                       note: str = None) -> Dict[str, Any]:
    return _update_proposal_status(
        conn, proposal_id, "admin_rejected",
        valid_from=["counterparty_accepted"],
        note=note, timestamp_col="admin_acted_at",
    )


def admin_approve_trade(conn, proposal_id: int, league_year_id: int,
                        game_week_id: Optional[int], note: str = None,
                        executed_by: str = None) -> Dict[str, Any]:
    """Admin approves a trade proposal → auto-executes it."""
    t = _tables_from_conn(conn)
    tp = t["trade_proposals"]
    proposal = get_trade_proposal(conn, proposal_id)

    if proposal["status"] != "counterparty_accepted":
        raise ValueError(
            f"Cannot admin-approve from status '{proposal['status']}'"
        )

    # Build trade_details from the proposal
    prop_data = proposal["proposal"]
    trade_details = {
        "org_a_id": proposal["proposing_org_id"],
        "org_b_id": proposal["receiving_org_id"],
        "players_to_b": prop_data.get("players_to_b", []),
        "players_to_a": prop_data.get("players_to_a", []),
        "salary_retention": prop_data.get("salary_retention", {}),
        "cash_a_to_b": prop_data.get("cash_a_to_b", 0),
    }

    # Execute the trade
    trade_result = execute_trade(
        conn, trade_details, league_year_id, game_week_id, executed_by
    )

    # Update proposal status
    conn.execute(
        update(tp).where(tp.c.id == proposal_id).values(
            status="executed",
            admin_acted_at=datetime.utcnow(),
            executed_at=datetime.utcnow(),
            admin_note=note,
        )
    )

    return {
        "proposal_id": proposal_id,
        "status": "executed",
        "trade_result": trade_result,
    }


# ---------------------------------------------------------------------------
# 2i. Transaction Log & Roster Status (read helpers)
# ---------------------------------------------------------------------------

def get_transaction_log(conn, org_id: int = None, transaction_type: str = None,
                        league_year_id: int = None, tx_id: int = None,
                        player_id: int = None,
                        limit: int = 100) -> List[Dict[str, Any]]:
    """Query the transaction audit log with optional filters."""
    t = _tables_from_conn(conn)
    tx = t["tx_log"]
    p = t["players"]
    orgs = t["organizations"]
    orgs2 = orgs.alias("orgs2")

    stmt = (
        select(
            tx,
            p.c.firstname.label("player_firstname"),
            p.c.lastname.label("player_lastname"),
            orgs.c.org_abbrev.label("primary_org_abbrev"),
            orgs2.c.org_abbrev.label("secondary_org_abbrev"),
        )
        .select_from(
            tx
            .outerjoin(p, tx.c.player_id == p.c.id)
            .outerjoin(orgs, tx.c.primary_org_id == orgs.c.id)
            .outerjoin(orgs2, tx.c.secondary_org_id == orgs2.c.id)
        )
    )

    conditions = []
    if tx_id is not None:
        conditions.append(tx.c.id == tx_id)
    if player_id is not None:
        conditions.append(tx.c.player_id == player_id)
    if org_id is not None:
        conditions.append(
            (tx.c.primary_org_id == org_id) | (tx.c.secondary_org_id == org_id)
        )
    if transaction_type is not None:
        conditions.append(tx.c.transaction_type == transaction_type)
    if league_year_id is not None:
        conditions.append(tx.c.league_year_id == league_year_id)
    if conditions:
        stmt = stmt.where(and_(*conditions))

    stmt = stmt.order_by(tx.c.executed_at.desc()).limit(limit)
    rows = conn.execute(stmt).all()
    results = []
    for r in rows:
        d = dict(r._mapping)
        if isinstance(d.get("details"), str):
            d["details"] = json.loads(d["details"])
        # Build player_name from joined columns
        fn = d.pop("player_firstname", None)
        ln = d.pop("player_lastname", None)
        d["player_name"] = f"{fn} {ln}" if fn and ln else None
        results.append(d)
    return results


def get_org_roster(conn, org_id: int) -> List[Dict[str, Any]]:
    """Return all active players held by an org with contract info."""
    t = _tables_from_conn(conn)
    c = t["contracts"]
    d = t["details"]
    s = t["shares"]
    p = t["players"]

    # Get all active contracts where this org is the holder.
    # Join to the first detail row (year=1) for salary display.
    # isActive = 1 leaves out signed extensions that have not started yet
    # (stored isActive = 0 until End Season), so the player is listed once.
    q = (
        select(
            c.c.id.label("contract_id"),
            c.c.playerID,
            c.c.current_level,
            c.c.onIR,
            p.c.firstname,
            p.c.lastname,
            p.c.ptype,
            d.c.salary,
        )
        .select_from(
            c.join(d, d.c.contractID == c.c.id)
            .join(s, s.c.contractDetailsID == d.c.id)
            .join(p, c.c.playerID == p.c.id)
        )
        .where(
            and_(
                s.c.orgID == org_id,
                s.c.isHolder == 1,
                c.c.isFinished == 0,
                c.c.isActive == 1,
                d.c.year == 1,
            )
        )
        .order_by(c.c.current_level.desc(), p.c.lastname, p.c.firstname)
    )
    rows = conn.execute(q).all()
    return [
        {
            "contract_id": r._mapping["contract_id"],
            "player_id": r._mapping["playerID"],
            "player_name": f"{r._mapping['firstname']} {r._mapping['lastname']}",
            "position": r._mapping["ptype"],
            "current_level": r._mapping["current_level"],
            "onIR": r._mapping["onIR"],
            "salary": float(r._mapping["salary"]) if r._mapping["salary"] else 0,
        }
        for r in rows
    ]


def get_roster_status(conn, org_id: int) -> List[Dict[str, Any]]:
    """Return roster count vs limit for each level for an org (single query)."""
    t = _tables_from_conn(conn)
    levels = t["levels"]
    contracts = t["contracts"]
    details = t["details"]
    shares = t["shares"]

    # Left-join levels to roster counts so levels with 0 players still appear
    count_subq = (
        select(
            contracts.c.current_level.label("level_id"),
            func.count(func.distinct(contracts.c.playerID)).label("cnt"),
        )
        .select_from(
            contracts
            .join(details, details.c.contractID == contracts.c.id)
            .join(shares, shares.c.contractDetailsID == details.c.id)
        )
        .where(and_(
            contracts.c.isFinished == 0,
            shares.c.orgID == org_id,
            shares.c.isHolder == 1,
            # IR players don't count against the active roster limit (MLB-07)
            func.coalesce(contracts.c.onIR, 0) == 0,
        ))
        .group_by(contracts.c.current_level)
        .subquery()
    )

    rows = conn.execute(
        select(
            levels.c.id,
            levels.c.league_level,
            levels.c.min_roster,
            levels.c.max_roster,
            func.coalesce(count_subq.c.cnt, 0).label("cnt"),
        )
        .outerjoin(count_subq, count_subq.c.level_id == levels.c.id)
        .order_by(levels.c.id.desc())
    ).all()

    return [
        {
            "level_id": r._mapping["id"],
            "level_name": r._mapping["league_level"],
            "count": r._mapping["cnt"],
            "min_roster": r._mapping["min_roster"],
            "max_roster": r._mapping["max_roster"],
            "over_limit": r._mapping["cnt"] > r._mapping["max_roster"]
                          if r._mapping["max_roster"] else False,
            "under_limit": r._mapping["cnt"] < r._mapping["min_roster"]
                           if r._mapping["min_roster"] else False,
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# 3. Transaction Rollback
# ---------------------------------------------------------------------------

def _delete_contract_chain(conn, contract_id: int):
    """Delete a contract and all its details + shares (child-first order)."""
    t = _tables_from_conn(conn)
    details = t["details"]
    shares = t["shares"]
    contracts = t["contracts"]

    detail_ids = [
        r._mapping["id"]
        for r in conn.execute(
            select(details.c.id).where(details.c.contractID == contract_id)
        ).all()
    ]
    if detail_ids:
        conn.execute(
            shares.delete().where(shares.c.contractDetailsID.in_(detail_ids))
        )
    conn.execute(details.delete().where(details.c.contractID == contract_id))
    conn.execute(contracts.delete().where(contracts.c.id == contract_id))


def rollback_transaction(conn, transaction_id: int,
                         executed_by: str = None) -> Dict[str, Any]:
    """
    Reverse a previously executed transaction using data captured in its
    details JSON. Inserts a new log entry noting the rollback.
    """
    t = _tables_from_conn(conn)
    tx_log = t["tx_log"]
    contracts = t["contracts"]
    shares = t["shares"]
    ledger = t["ledger"]

    # Fetch the transaction
    row = conn.execute(
        select(tx_log).where(tx_log.c.id == transaction_id)
    ).first()
    if not row:
        raise ValueError(f"Transaction {transaction_id} not found")

    tx = dict(row._mapping)
    tx_type = tx["transaction_type"]
    details = tx["details"]
    if isinstance(details, str):
        details = json.loads(details)

    # Guard against double-rollback: check if this transaction was already rolled back
    already_rolled = conn.execute(
        select(func.count()).select_from(tx_log)
        .where(and_(
            tx_log.c.notes == f"ROLLBACK of transaction {transaction_id}",
        ))
    ).scalar_one()
    if already_rolled:
        raise ValueError(
            f"Transaction {transaction_id} has already been rolled back "
            f"({already_rolled} rollback(s) found)"
        )

    contract_id = tx.get("contract_id")

    if tx_type in ("promote", "demote"):
        from_level = details["from_level"]
        conn.execute(
            update(contracts)
            .where(contracts.c.id == contract_id)
            .values(current_level=from_level)
        )

    elif tx_type == "ir_place":
        conn.execute(
            update(contracts)
            .where(contracts.c.id == contract_id)
            .values(onIR=0)
        )

    elif tx_type == "ir_activate":
        conn.execute(
            update(contracts)
            .where(contracts.c.id == contract_id)
            .values(onIR=1)
        )

    elif tx_type == "release":
        affected_ids = details.get("affected_detail_ids", [])
        if affected_ids:
            conn.execute(
                update(shares)
                .where(and_(
                    shares.c.contractDetailsID.in_(affected_ids),
                    shares.c.orgID == tx["primary_org_id"],
                ))
                .values(isHolder=1)
            )

    elif tx_type == "buyout":
        buyout_cid = details.get("buyout_contract_id")
        original_cid = details.get("original_contract_id")
        ledger_eid = details.get("ledger_entry_id")

        if buyout_cid:
            _delete_contract_chain(conn, buyout_cid)
        if ledger_eid:
            conn.execute(ledger.delete().where(ledger.c.id == ledger_eid))
        if original_cid:
            conn.execute(
                update(contracts)
                .where(contracts.c.id == original_cid)
                .values(isFinished=0)
            )

    elif tx_type == "signing":
        ledger_eid = details.get("ledger_entry_id")
        if contract_id:
            _delete_contract_chain(conn, contract_id)
        if ledger_eid:
            conn.execute(ledger.delete().where(ledger.c.id == ledger_eid))

    elif tx_type == "extension":
        ext_cid = details.get("extension_contract_id")
        ledger_eid = details.get("ledger_entry_id")
        if ext_cid:
            _delete_contract_chain(conn, ext_cid)
        if ledger_eid:
            conn.execute(ledger.delete().where(ledger.c.id == ledger_eid))

    elif tx_type == "trade":
        # Reverse share mutations
        # Newest first, so a year touched twice unwinds in order.
        for mut in reversed(details.get("share_mutations", [])):
            new_share_id = mut.get("new_share_id")
            if new_share_id:
                conn.execute(
                    shares.delete().where(shares.c.id == new_share_id)
                )
            if mut.get("created_holder_share_id"):
                # The holder had no row before the trade; it has none again.
                conn.execute(
                    shares.delete().where(shares.c.id == mut["created_holder_share_id"])
                )
                continue
            if mut.get("merged_share_id"):
                # The receiving club already had a row for this year: put it
                # back to the share it retained before.
                conn.execute(
                    update(shares)
                    .where(shares.c.id == mut["merged_share_id"])
                    .values(
                        isHolder=mut["merged_old_isHolder"],
                        salary_share=Decimal(str(mut["merged_old_salary_share"])),
                    )
                )
            # Trades since 2026-12 name the holder's row; older ones the club.
            holder_row = (shares.c.id == mut["old_share_id"] if mut.get("old_share_id")
                          else and_(shares.c.contractDetailsID == mut["detail_id"],
                                    shares.c.orgID == mut["old_org"]))
            conn.execute(
                update(shares)
                .where(holder_row)
                .values(
                    isHolder=mut["old_isHolder"],
                    salary_share=Decimal(str(mut["old_salary_share"])),
                )
            )

        # Delete cash ledger entries
        for lid in details.get("ledger_entry_ids", []):
            conn.execute(ledger.delete().where(ledger.c.id == lid))

    elif tx_type == "arb_renewal":
        # Same as renewal: delete the new contract chain
        if contract_id:
            _delete_contract_chain(conn, contract_id)
        # Restore old contract
        old_cid = details.get("old_contract_id")
        if old_cid:
            conn.execute(
                update(contracts)
                .where(contracts.c.id == old_cid)
                .values(isFinished=0)
            )
        # Delete market history entry if recorded
        mh_id = details.get("market_history_id")
        if mh_id:
            try:
                from services.market_pricing import delete_market_history_entry
                delete_market_history_entry(conn, mh_id)
            except Exception:
                pass

    elif tx_type == "fa_offer":
        from services.fa_auction import rollback_auction_offer
        rollback_auction_offer(conn, details)

    elif tx_type == "fa_offer_update":
        from services.fa_auction import rollback_auction_offer_update
        rollback_auction_offer_update(conn, details)

    elif tx_type == "fa_auction_sign":
        # Rollback underlying signing first
        signing_tx_id = details.get("signing_transaction_id")
        if signing_tx_id:
            rollback_transaction(conn, signing_tx_id, executed_by)
        # Reset auction state
        from services.fa_auction import rollback_auction_signing
        rollback_auction_signing(conn, details)

    elif tx_type == "scouting_purchase":
        # Handled by scouting_dept.rollback_last_purchase via its own
        # endpoint; if called from the generic rollback path, delegate.
        if not details.get("rollback"):
            from services.scouting_dept import rollback_last_purchase
            rollback_last_purchase(
                conn,
                org_id=tx["primary_org_id"],
                league_year_id=tx["league_year_id"],
                executed_by=executed_by,
            )

    else:
        raise ValueError(f"Rollback not supported for transaction type '{tx_type}'")

    # Log the rollback
    rollback_tx_id = _log_transaction(
        conn,
        transaction_type=tx_type,
        league_year_id=tx["league_year_id"],
        primary_org_id=tx["primary_org_id"],
        secondary_org_id=tx.get("secondary_org_id"),
        contract_id=contract_id,
        player_id=tx.get("player_id"),
        details={"rolled_back_transaction_id": transaction_id},
        executed_by=executed_by,
        notes=f"ROLLBACK of transaction {transaction_id}",
    )

    return {
        "rollback_transaction_id": rollback_tx_id,
        "rolled_back_transaction_id": transaction_id,
        "transaction_type": tx_type,
    }
