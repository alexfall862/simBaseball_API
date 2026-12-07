# services/fa_auction.py
"""
Free agency auction system — 3-phase competitive bidding.

Phases (each lasts 1 game week):
  1. Open     — any org can submit an offer
  2. Listening — only existing bidders can increase their AAV
  3. Finalize — only top 3 bidders can increase AAV; winner signs at end

Phase transitions are triggered by advance_auction_phases(), called from
timestamp.advance_week() in season and timestamp.advance_fa_round() in the
offseason (each call moves an auction at most one phase).

Durability rules (docs/FREE_AGENCY_DIAGNOSTIC.md, 2026-11-21):
  * a winning offer whose signing fails is marked ``failed`` and the
    next-best offer signs; if none can, the auction reopens (and gets a
    fallback deal at the FA close)
  * an active offer reserves its bonus and first-season salary against the
    club's cash, so a club cannot win more than it can pay
  * an auction with no offers lowers the ask each round after
    ``fa_ask_decay_after_rounds`` (``fa_ask_decay_pct``), never below the floor
  * auctions are found regardless of the league year they were stamped with
  * outcomes are recorded on the auction; bidders get notifications
"""

import json
import logging
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from sqlalchemy import MetaData, Table, and_, bindparam, func, select, text as sa_text, update

log = logging.getLogger(__name__)

# ── Age-based offer attractiveness weights ──────────────────────────
# Younger players prefer total guaranteed money (longer deals);
# older players prefer maximizing annual salary (AAV).
# Format: (max_age, aav_weight, total_value_weight)
_AGE_OFFER_WEIGHTS = [
    (28,  0.30, 0.70),   # young — wants the big long-term deal
    (31,  0.50, 0.50),   # prime — balanced
    (33,  0.70, 0.30),   # aging — leans toward per-year money
    (999, 0.85, 0.15),   # late career — almost pure AAV chasing
]

# Bonus premium: immediate cash is worth more than future salary. The
# player's valuation is the same everywhere (asks, extensions, choosing
# between offers): fa_config bonus_value_premium, default 15%.
_BONUS_PREMIUM = 0.15


def _offer_attractiveness(
    age: int,
    offers: list[dict],
    premium: Optional[float] = None,
) -> list[dict]:
    """
    Score each offer using an age-weighted blend of normalised value per
    year and normalised total value, with the bonus counted at
    (1 + premium). Returns the input dicts with an added ``_score`` key,
    sorted best-first.

    Each offer dict must contain ``aav``, ``total_value``, ``bonus``,
    and ``id``; ``years`` (when present) turns the bonus-weighted total
    into the per-year value.
    """
    if len(offers) <= 1:
        for o in offers:
            o["_score"] = 1.0
        return offers

    # Resolve weights for this age bracket
    aav_w, tv_w = 0.50, 0.50
    for max_age, aw, tw in _AGE_OFFER_WEIGHTS:
        if age <= max_age:
            aav_w, tv_w = aw, tw
            break

    p = _BONUS_PREMIUM if premium is None else float(premium)

    # Effective values: bonus counts at a premium
    def _effective_tv(o):
        bonus = float(o.get("bonus", 0) or 0)
        return float(o["total_value"]) + bonus * p

    def _effective_aav(o, etv):
        yrs = int(o.get("years") or 0)
        if yrs > 0:
            return etv / yrs
        bonus = float(o.get("bonus", 0) or 0)
        tv = float(o["total_value"]) or 1.0
        return float(o["aav"]) * (etv / tv) if bonus else float(o["aav"])

    etvs = [_effective_tv(o) for o in offers]
    eaavs = [_effective_aav(o, etv) for o, etv in zip(offers, etvs)]

    # Ratio-to-best normalisation: an offer scores by how close it is to the
    # best value per year and the best total on the table. (Min-max scaling
    # gave the worst offer 0 on both axes, so two near-identical offers could
    # be scored 1.0 and 0.0.) Ties break on the earliest offer id.
    aav_max = max(eaavs) or 1.0
    etv_max = max(etvs) or 1.0

    for o, etv, eaav in zip(offers, etvs, eaavs):
        norm_aav = eaav / aav_max
        norm_etv = etv / etv_max
        o["_score"] = aav_w * norm_aav + tv_w * norm_etv

    offers.sort(key=lambda o: (-o["_score"], int(o.get("id") or 0)))
    return offers


# ── Notifications, config, commitments ─────────────────────────────

def _notify_org(conn, org_id: int, message: str) -> None:
    """Notification to the org's MLB team (shown by the interface's bootstrap).
    Never lets a notification failure break the auction."""
    try:
        with conn.begin_nested():
            team_id = conn.execute(sa_text(
                "SELECT id FROM teams WHERE orgID = :o AND team_level = 9 ORDER BY id LIMIT 1"
            ), {"o": int(org_id)}).scalar()
            if team_id:
                conn.execute(sa_text(
                    "INSERT INTO notifications (team_id, message) VALUES (:t, :m)"
                ), {"t": int(team_id), "m": message[:500]})
    except Exception as e:  # noqa: BLE001
        log.debug("FA notification skipped for org %s: %s", org_id, e)


def _player_name(conn, player_id: int) -> str:
    row = conn.execute(sa_text(
        "SELECT firstName, lastName FROM simbbPlayers WHERE id = :p"
    ), {"p": int(player_id)}).first()
    return f"{row[0]} {row[1]}".strip() if row else f"player {player_id}"


def _money(v) -> str:
    return f"${float(v):,.0f}"


def _bonus_premium(conn) -> float:
    from services.player_demands import offer_value_settings
    return float(offer_value_settings(conn)["bonus_value_premium"])


def _fa_settings(conn) -> Dict[str, Any]:
    from services.league_config import get_fa_config, cfg_int, cfg_dec
    cfg = get_fa_config(conn)
    return {
        "decay_pct": cfg_dec(cfg, "fa_ask_decay_pct", "0.10"),
        "decay_after": cfg_int(cfg, "fa_ask_decay_after_rounds", 2),
        "reserve": cfg_int(cfg, "fa_reserve_offer_commitments", 1) == 1,
        "include_salary": cfg_int(cfg, "fa_commitment_includes_salary", 1) == 1,
    }


def _first_salary(salaries_json) -> Decimal:
    # salaries_json is stored JSON-encoded inside a JSON column, so a raw
    # read can be a string holding a string; unwrap until it is the list.
    s = salaries_json
    for _ in range(3):
        if isinstance(s, (str, bytes)):
            s = json.loads(s)
    s = s or []
    return Decimal(str(s[0])) if s else Decimal("0")


def _salary_list(salaries_json) -> List[float]:
    """Per-season salaries of an offer, unwrapped like ``_first_salary``."""
    s = salaries_json
    for _ in range(3):
        if isinstance(s, (str, bytes)):
            s = json.loads(s)
    return [float(v) for v in (s or [])]


def offer_commitment(bonus, salaries_json, include_salary: bool) -> Decimal:
    """What an offer reserves: its bonus, plus the first season's salary."""
    c = Decimal(str(bonus or 0))
    if include_salary:
        c += _first_salary(salaries_json)
    return c


def reserved_commitments(conn, org_id: int, exclude_auction_id: Optional[int] = None,
                         include_salary: bool = True) -> Decimal:
    """Sum of the commitments of the org's active offers on active auctions."""
    rows = conn.execute(sa_text("""
        SELECT o.auction_id, o.bonus, o.salaries_json
        FROM fa_auction_offers o
        JOIN fa_auction a ON a.id = o.auction_id
        WHERE o.org_id = :org AND o.status = 'active'
          AND a.phase IN ('open', 'listening', 'finalize')
    """), {"org": int(org_id)}).mappings().all()
    total = Decimal("0")
    for r in rows:
        if exclude_auction_id is not None and int(r["auction_id"]) == int(exclude_auction_id):
            continue
        total += offer_commitment(r["bonus"], r["salaries_json"], include_salary)
    return total


def lowered_ask(min_aav: Decimal, min_years: int, decay_pct: Decimal,
                floor: Decimal) -> Optional[Dict[str, Decimal]]:
    """One falling-ask step; None when the ask is already at the floor."""
    cur = Decimal(str(min_aav))
    new = max(floor, (cur * (Decimal("1") - Decimal(str(decay_pct)))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP))
    if new >= cur:
        return None
    return {"min_aav": new,
            "min_total_value": (new * max(1, int(min_years or 1))).quantize(Decimal("0.01"))}


# ── Table reflection cache ───────────────────────────────────────────

_table_cache: Dict[int, Dict[str, Table]] = {}


def _t(conn) -> Dict[str, Table]:
    eid = id(conn.engine)
    if eid not in _table_cache:
        md = MetaData()
        _table_cache[eid] = {
            "auction":      Table("fa_auction", md, autoload_with=conn.engine),
            "offers":       Table("fa_auction_offers", md, autoload_with=conn.engine),
            "demands":      Table("player_demands", md, autoload_with=conn.engine),
            "contracts":    Table("contracts", md, autoload_with=conn.engine),
            "details":      Table("contractDetails", md, autoload_with=conn.engine),
            "shares":       Table("contractTeamShare", md, autoload_with=conn.engine),
            "players":      Table("simbbPlayers", md, autoload_with=conn.engine),
            "organizations": Table("organizations", md, autoload_with=conn.engine),
            "service_time": Table("player_service_time", md, autoload_with=conn.engine),
            "league_years": Table("league_years", md, autoload_with=conn.engine),
            "ledger":       Table("org_ledger_entries", md, autoload_with=conn.engine),
            "tx_log":       Table("transaction_log", md, autoload_with=conn.engine),
        }
    return _table_cache[eid]


# ── Enter auction ───────────────────────────────────────────────────

def enter_auction(
    conn,
    player_id: int,
    league_year_id: int,
    current_week: int,
) -> Dict[str, Any]:
    """
    Place a player into the FA auction pool (phase='open').
    Computes FA demands and stores them alongside the auction row.
    """
    t = _t(conn)
    auc = t["auction"]
    players = t["players"]
    st = t["service_time"]

    # One active auction per player, whatever league year it was stamped with
    active_any = conn.execute(
        select(auc.c.id).where(and_(
            auc.c.player_id == player_id,
            auc.c.phase.in_(["open", "listening", "finalize"]),
        ))
    ).first()
    if active_any:
        return {"auction_id": int(active_any[0]), "already_active": True}

    existing = conn.execute(
        select(auc.c.id, auc.c.phase).where(and_(
            auc.c.player_id == player_id,
            auc.c.league_year_id == league_year_id,
        ))
    ).first()
    if existing:
        ex = existing._mapping
        if ex["phase"] in ("open", "listening", "finalize"):
            return {"auction_id": ex["id"], "already_active": True}
        # Previous auction was completed/withdrawn — reopen for re-entry
        log.info(
            "enter_auction: player=%d reopening previous %s auction %d",
            player_id, ex["phase"], ex["id"],
        )
        reopen_id = int(ex["id"])
    else:
        reopen_id = None

    # Finish any contract a club still HOLDS him on — a player entering the
    # auction should not be on a roster (can happen with orphan sweep or
    # season wipe where the release/waiver path was incomplete). A released
    # contract has no holder and is left alone: it is dead money the
    # releasing club keeps paying.
    conn.execute(
        sa_text("""
            UPDATE contracts SET isFinished = 1, isActive = 0
            WHERE playerID = :pid AND isFinished = 0
              AND EXISTS (
                  SELECT 1 FROM contractDetails cd
                  JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
                  WHERE cd.contractID = contracts.id AND cts.isHolder = 1
              )
        """),
        {"pid": player_id},
    )

    # Compute demands
    from services.player_demands import compute_fa_demand
    demand = compute_fa_demand(conn, player_id, league_year_id)

    # Player info
    p_row = conn.execute(
        select(players.c.age).where(players.c.id == player_id)
    ).first()
    age = int(p_row._mapping["age"]) if p_row else 25

    svc_row = conn.execute(
        select(st.c.mlb_service_years).where(st.c.player_id == player_id)
    ).first()
    service_years = int(svc_row._mapping["mlb_service_years"]) if svc_row else 0

    auction_values = dict(
        phase="open",
        phase_started_week=current_week,
        entered_week=current_week,
        min_total_value=Decimal(demand["min_total_value"]),
        min_aav=Decimal(demand["min_aav"]),
        min_years=demand["min_years"],
        max_years=demand["max_years"],
        war_at_entry=Decimal(str(demand["war"])),
        age_at_entry=age,
        service_years=service_years,
        winning_offer_id=None,
    )
    if "outcome" in auc.c:
        auction_values.update(
            outcome=None, initial_min_aav=Decimal(demand["min_aav"]),
            initial_min_total_value=Decimal(demand["min_total_value"]),
            rounds_without_offer=0, ask_decay_steps=0, bidder_count=None,
            winning_score=None, closed_week=None, closed_at=None,
        )

    if reopen_id:
        conn.execute(
            update(auc).where(auc.c.id == reopen_id).values(**auction_values)
        )
        auction_id = reopen_id
    else:
        result = conn.execute(auc.insert().values(
            player_id=player_id,
            league_year_id=league_year_id,
            **auction_values,
        ))
        auction_id = result.lastrowid

    log.info(
        "enter_auction: player=%d auction=%d min_aav=%s phase=open",
        player_id, auction_id, demand["min_aav"],
    )
    return {
        "auction_id": auction_id,
        "player_id": player_id,
        "phase": "open",
        "min_aav": demand["min_aav"],
        "min_total_value": demand["min_total_value"],
        "min_years": demand["min_years"],
        "max_years": demand["max_years"],
        "war": demand["war"],
    }


# ── Submit / update offer ───────────────────────────────────────────

def submit_offer(
    conn,
    auction_id: int,
    org_id: int,
    years: int,
    salaries: List[Decimal],
    bonus: Decimal,
    level_id: int,
    league_year_id: int,
    game_week_id: int,
    current_week: int,
    executed_by: str = None,
) -> Dict[str, Any]:
    """
    Submit or update an offer on an auction.

    Validates phase rules, minimum demands, and cash balance.
    """
    t = _t(conn)
    auc = t["auction"]
    offers = t["offers"]
    tx_log = t["tx_log"]

    # Load auction
    auction = conn.execute(
        select(auc).where(auc.c.id == auction_id)
    ).first()
    if not auction:
        raise ValueError(f"Auction {auction_id} not found")
    a = auction._mapping
    phase = a["phase"]

    if phase not in ("open", "listening", "finalize"):
        raise ValueError(f"Auction is in phase '{phase}' — not accepting offers")

    # Validate years
    if not 1 <= years <= 5:
        raise ValueError("Contract length must be 1-5 years")
    if len(salaries) != years:
        raise ValueError(f"salaries length ({len(salaries)}) must match years ({years})")

    total_value = sum(salaries) + bonus
    aav = total_value / years if years else total_value

    # The player values a bonus dollar at (1 + bonus_value_premium), the same
    # as for an extension; the ask is checked against that value. Stored
    # total_value / aav stay the cash amounts.
    from services.player_demands import (
        check_veteran_minimum, effective_offer_value, offer_value_settings,
    )
    value_rules = offer_value_settings(conn)
    premium = value_rules["bonus_value_premium"]
    value = effective_offer_value(sum(salaries), bonus, premium)
    value_aav = value / years if years else value
    bonus_x = f"bonus counted at {1 + premium}x"

    # Check the player's demand: total, per-year value and contract length.
    if value < a["min_total_value"]:
        raise ValueError(
            f"Offer value ({value:,.2f}, {bonus_x}) below player minimum "
            f"({Decimal(str(a['min_total_value'])):,.2f})"
        )
    if a["min_aav"] is not None and value_aav < Decimal(str(a["min_aav"])):
        raise ValueError(
            f"Value per year ({value_aav:,.2f}, {bonus_x}) below player minimum AAV "
            f"({Decimal(str(a['min_aav'])):,.2f})"
        )
    check_veteran_minimum(conn, int(a["player_id"]), int(level_id), salaries, value_rules)
    if a["min_years"] is not None and years < int(a["min_years"]):
        raise ValueError(
            f"Contract length ({years}) below player minimum ({a['min_years']} years)"
        )
    if a["max_years"] is not None and years > int(a["max_years"]):
        raise ValueError(
            f"Contract length ({years}) exceeds player maximum ({a['max_years']} years)"
        )
    if not 4 <= int(level_id) <= 9:
        raise ValueError("level_id must be a pro level (4-9)")
    from services.org_constants import MLB_ORG_MIN, MLB_ORG_MAX
    if not MLB_ORG_MIN <= int(org_id) <= MLB_ORG_MAX:
        raise ValueError("Only MLB organizations can bid on free agents")

    # Cash: the bonus must fit, and (by default) the offer's whole first-year
    # commitment must fit after what the club's other active offers reserve.
    from services.transactions import _get_signing_budget
    budget = _get_signing_budget(conn, org_id, league_year_id)
    if bonus > budget:
        raise ValueError(f"Bonus ({bonus}) exceeds available budget ({budget})")
    st = _fa_settings(conn)
    # Cash limits bonuses, not offers: a club with no cash (or less than
    # none) may still offer a contract with no bonus.
    if st["reserve"] and Decimal(str(bonus)) > 0:
        need = Decimal(str(bonus)) + (Decimal(str(salaries[0])) if st["include_salary"] else Decimal("0"))
        reserved = reserved_commitments(conn, org_id, exclude_auction_id=auction_id,
                                        include_salary=st["include_salary"])
        available = budget - reserved
        if need > available:
            what = "bonus plus first-season salary" if st["include_salary"] else "bonus"
            raise ValueError(
                f"Offer commits {need:,.2f} ({what}) but only {available:,.2f} is available: "
                f"cash {budget:,.2f} minus {reserved:,.2f} reserved by the club's other active offers"
            )

    # Check existing offer for this org
    existing_offer = conn.execute(
        select(offers).where(and_(
            offers.c.auction_id == auction_id,
            offers.c.org_id == org_id,
        ))
    ).first()

    is_update = existing_offer is not None

    def _old_value_aav():
        eo = existing_offer._mapping
        old_years = int(eo["years"]) or 1
        old_bonus = Decimal(str(eo["bonus"] or 0))
        old_salaries = Decimal(str(eo["total_value"])) - old_bonus
        return effective_offer_value(old_salaries, old_bonus, premium) / old_years

    if phase == "listening":
        if not is_update:
            raise ValueError("Listening phase: only existing bidders can update offers")
        old_value_aav = _old_value_aav()
        if value_aav < old_value_aav:
            raise ValueError(
                f"Listening phase: new value per year ({value_aav:,.2f}) must be >= "
                f"the current offer's ({old_value_aav:,.2f}), {bonus_x}"
            )

    if phase == "finalize":
        if not is_update:
            raise ValueError("Finalize phase: only existing bidders can update offers")
        if existing_offer._mapping["status"] != "active":
            raise ValueError("Your offer was eliminated — cannot update")
        old_value_aav = _old_value_aav()
        if value_aav < old_value_aav:
            raise ValueError(
                f"Finalize phase: new value per year ({value_aav:,.2f}) must be >= "
                f"the current offer's ({old_value_aav:,.2f}), {bonus_x}"
            )

    if is_update:
        old_values = {
            "years": int(existing_offer._mapping["years"]),
            "salaries": json.loads(existing_offer._mapping["salaries_json"])
                        if isinstance(existing_offer._mapping["salaries_json"], str)
                        else existing_offer._mapping["salaries_json"],
            "bonus": float(existing_offer._mapping["bonus"]),
            "total_value": float(existing_offer._mapping["total_value"]),
            "aav": float(existing_offer._mapping["aav"]),
        }
        conn.execute(
            update(offers)
            .where(offers.c.id == existing_offer._mapping["id"])
            .values(
                years=years,
                bonus=bonus,
                total_value=total_value,
                aav=aav,
                salaries_json=json.dumps([float(s) for s in salaries]),
                level_id=level_id,
                last_updated_week=current_week,
                # a club that withdrew in the open phase and offers again is back in
                **({"status": "active"} if phase == "open"
                   and existing_offer._mapping["status"] == "withdrawn" else {}),
            )
        )
        offer_id = int(existing_offer._mapping["id"])

        # Log update
        conn.execute(tx_log.insert().values(
            transaction_type="fa_offer_update",
            league_year_id=league_year_id,
            primary_org_id=org_id,
            player_id=int(a["player_id"]),
            details=json.dumps({
                "auction_id": auction_id,
                "offer_id": offer_id,
                "old": old_values,
                "new": {
                    "years": years,
                    "salaries": [float(s) for s in salaries],
                    "bonus": float(bonus),
                    "total_value": float(total_value),
                    "aav": float(aav),
                },
            }),
            executed_by=executed_by,
        ))
    else:
        result = conn.execute(offers.insert().values(
            auction_id=auction_id,
            org_id=org_id,
            years=years,
            bonus=bonus,
            total_value=total_value,
            aav=aav,
            salaries_json=json.dumps([float(s) for s in salaries]),
            level_id=level_id,
            submitted_week=current_week,
            last_updated_week=current_week,
            status="active",
        ))
        offer_id = result.lastrowid

        # Log new offer
        conn.execute(tx_log.insert().values(
            transaction_type="fa_offer",
            league_year_id=league_year_id,
            primary_org_id=org_id,
            player_id=int(a["player_id"]),
            details=json.dumps({
                "auction_id": auction_id,
                "offer_id": offer_id,
                "was_new_offer": True,
                "years": years,
                "salaries": [float(s) for s in salaries],
                "bonus": float(bonus),
                "total_value": float(total_value),
                "aav": float(aav),
            }),
            executed_by=executed_by,
        ))

    log.info(
        "offer: auction=%d org=%d aav=%s total=%s %s",
        auction_id, org_id, aav, total_value,
        "updated" if is_update else "new",
    )

    return {
        "offer_id": offer_id,
        "auction_id": auction_id,
        "org_id": org_id,
        "years": years,
        "bonus": float(bonus),
        "total_value": float(total_value),
        "aav": float(aav),
        "is_update": is_update,
        "phase": phase,
    }


# ── Withdraw offer ──────────────────────────────────────────────────

def withdraw_offer(conn, auction_id: int, org_id: int) -> Dict[str, Any]:
    """Withdraw an offer. Only allowed in 'open' phase."""
    t = _t(conn)
    auc = t["auction"]
    offers = t["offers"]

    auction = conn.execute(
        select(auc.c.phase).where(auc.c.id == auction_id)
    ).first()
    if not auction:
        raise ValueError(f"Auction {auction_id} not found")
    if auction._mapping["phase"] != "open":
        raise ValueError("Can only withdraw offers during 'open' phase")

    result = conn.execute(
        update(offers)
        .where(and_(
            offers.c.auction_id == auction_id,
            offers.c.org_id == org_id,
        ))
        .values(status="withdrawn")
    )
    if result.rowcount == 0:
        raise ValueError("No active offer found to withdraw")

    return {"withdrawn": True, "auction_id": auction_id, "org_id": org_id}


# ── Phase transitions ───────────────────────────────────────────────

def advance_auction_phases(
    conn, current_week: int, league_year_id: int,
) -> Dict[str, Any]:
    """
    Process phase transitions for all active auctions.
    Called from timestamp.advance_week().

    Returns summary of transitions made.
    """
    t = _t(conn)
    auc = t["auction"]
    offers = t["offers"]

    summary = {"open_to_listening": 0, "listening_to_finalize": 0,
               "finalize_to_completed": 0, "still_open": 0, "asks_lowered": 0,
               "signings_failed": 0, "reopened": 0}

    active_auctions = conn.execute(
        select(auc).where(auc.c.phase.in_(["open", "listening", "finalize"]))
    ).all()

    summary["errors"] = []

    for row in active_auctions:
        a = row._mapping
        auction_id = int(a["id"])
        try:
            # SAVEPOINT per auction: a failure (player direct-signed meanwhile,
            # bonus over budget, ...) rolls back only this auction's changes
            # and is recorded, instead of aborting the whole pass and leaving
            # every later auction stuck in its phase.
            with conn.begin_nested():
                _advance_one_auction(
                    conn, a, auc, offers, current_week, league_year_id, summary,
                )
        except Exception as e:
            log.exception("auction %d: phase advance failed", auction_id)
            summary["errors"].append({"auction_id": auction_id, "error": str(e)})

    return summary


def _advance_one_auction(conn, a, auc, offers, current_week, league_year_id,
                         summary) -> None:
    """Advance a single auction one phase if its current phase has elapsed."""
    auction_id = int(a["id"])
    phase = a["phase"]
    started = int(a["phase_started_week"])
    auction_ly = int(a["league_year_id"])

    # If the auction belongs to a previous league year (e.g., season
    # was reset), the week numbers are stale.  Force-advance it.
    stale_auction = (auction_ly != league_year_id)

    # Phase must have lasted at least 1 week (unless stale)
    if not stale_auction and current_week <= started:
        if phase == "open":
            summary["still_open"] += 1
        return

    if phase == "open":
        # Need at least 1 offer to transition
        offer_count = conn.execute(
            select(func.count()).where(and_(
                offers.c.auction_id == auction_id,
                offers.c.status == "active",
            ))
        ).scalar_one()

        if offer_count == 0:
            summary["still_open"] = summary.get("still_open", 0) + 1
            _lower_ask_if_due(conn, a, auc, summary)
            return

        conn.execute(
            update(auc)
            .where(auc.c.id == auction_id)
            .values(phase="listening", phase_started_week=current_week)
        )
        summary["open_to_listening"] += 1
        log.info("auction %d: open -> listening (week %d)", auction_id, current_week)

    elif phase == "listening":
        # Eliminate non-top-3 offers using age-weighted scoring
        active_offers = conn.execute(
            select(offers.c.id, offers.c.total_value, offers.c.aav, offers.c.bonus, offers.c.years)
            .where(and_(
                offers.c.auction_id == auction_id,
                offers.c.status == "active",
            ))
        ).all()

        offer_dicts = [
            {"id": int(r._mapping["id"]),
             "aav": r._mapping["aav"],
             "total_value": r._mapping["total_value"],
             "bonus": r._mapping["bonus"],
             "years": r._mapping["years"]}
            for r in active_offers
        ]
        scored = _offer_attractiveness(int(a["age_at_entry"]), offer_dicts,
                                       premium=_bonus_premium(conn))
        if "score" in offers.c:
            for o in scored:
                conn.execute(update(offers).where(offers.c.id == o["id"])
                             .values(score=round(float(o["_score"]), 5)))
        if len(scored) > 3:
            name = _player_name(conn, int(a["player_id"]))
            org_of = {int(r[0]): int(r[1]) for r in conn.execute(
                select(offers.c.id, offers.c.org_id).where(offers.c.auction_id == auction_id)).all()}
            for o in scored[3:]:
                conn.execute(
                    update(offers)
                    .where(offers.c.id == o["id"])
                    .values(status="outbid")
                )
                _notify_org(conn, org_of[o["id"]],
                            f"Free agency: your offer for {name} did not make the final three and is out.")

        conn.execute(
            update(auc)
            .where(auc.c.id == auction_id)
            .values(phase="finalize", phase_started_week=current_week)
        )
        summary["listening_to_finalize"] += 1
        log.info("auction %d: listening -> finalize (week %d)", auction_id, current_week)

    elif phase == "finalize":
        # Winner = highest age-weighted attractiveness score
        final_offers = conn.execute(
            select(offers)
            .where(and_(
                offers.c.auction_id == auction_id,
                offers.c.status == "active",
            ))
        ).all()

        if not final_offers:
            log.warning("auction %d: finalize with no active offers, reopening", auction_id)
            _reopen_auction(conn, auc, auction_id, current_week)
            summary["reopened"] = summary.get("reopened", 0) + 1
            return

        offer_dicts = [
            {"id": int(r._mapping["id"]),
             "org_id": int(r._mapping["org_id"]),
             "aav": r._mapping["aav"],
             "total_value": r._mapping["total_value"],
             "bonus": r._mapping["bonus"],
             "years": r._mapping["years"]}
            for r in final_offers
        ]
        scored = _offer_attractiveness(int(a["age_at_entry"]), offer_dicts,
                                       premium=_bonus_premium(conn))
        name = _player_name(conn, int(a["player_id"]))

        # Best offer first; if its signing fails (e.g. the club can no longer
        # cover the bonus), mark it failed and try the next one.
        signed = None
        for o in scored:
            try:
                with conn.begin_nested():
                    _execute_auction_signing(
                        conn, auction_id, o["id"], league_year_id, current_week,
                        score=o["_score"], bidder_count=len(scored),
                    )
                signed = o
                break
            except Exception as e:  # noqa: BLE001
                reason = str(e)[:255]
                log.warning("auction %d: offer %d could not sign: %s", auction_id, o["id"], reason)
                vals = {"status": "failed"}
                if "fail_reason" in offers.c:
                    vals["fail_reason"] = reason
                conn.execute(update(offers).where(offers.c.id == o["id"]).values(**vals))
                summary["signings_failed"] = summary.get("signings_failed", 0) + 1
                _notify_org(conn, o["org_id"],
                            f"Free agency: your winning offer for {name} could not be completed "
                            f"({reason}). It was skipped.")

        if signed is None:
            log.warning("auction %d: every final offer failed to sign, reopening", auction_id)
            _reopen_auction(conn, auc, auction_id, current_week)
            summary["reopened"] = summary.get("reopened", 0) + 1
            return

        _notify_org(conn, signed["org_id"], f"Free agency: you signed {name}.")
        for o in scored:
            if o is not signed and o["id"] != signed["id"]:
                st_now = conn.execute(select(offers.c.status).where(offers.c.id == o["id"])).scalar()
                if st_now == "lost":
                    _notify_org(conn, o["org_id"], f"Free agency: {name} signed with another club.")
        summary["finalize_to_completed"] += 1
        log.info("auction %d: finalize -> completed (week %d), winner offer %d",
                 auction_id, current_week, signed["id"])


def _reopen_auction(conn, auc, auction_id: int, current_week: int) -> None:
    """Back to 'open' so any club can bid again (no offer could sign)."""
    vals = {"phase": "open", "phase_started_week": current_week}
    if "rounds_without_offer" in auc.c:
        vals["rounds_without_offer"] = 0
    conn.execute(update(auc).where(auc.c.id == auction_id).values(**vals))


def _lower_ask_if_due(conn, a, auc, summary) -> None:
    """Falling asks: one step down once the auction has gone
    ``fa_ask_decay_after_rounds`` rounds without an offer."""
    if "rounds_without_offer" not in auc.c:
        return
    from services.player_demands import FA_DEMAND_FLOOR
    st = _fa_settings(conn)
    n = int(a.get("rounds_without_offer") or 0) + 1
    vals: Dict[str, Any] = {"rounds_without_offer": n}
    if st["decay_pct"] > 0 and n > st["decay_after"]:
        step = lowered_ask(a["min_aav"], int(a["min_years"] or 1), st["decay_pct"], FA_DEMAND_FLOOR)
        if step:
            vals.update(step)
            vals["ask_decay_steps"] = int(a.get("ask_decay_steps") or 0) + 1
            conn.execute(sa_text("""
                UPDATE player_demands SET min_aav = :aav, min_total_value = :tot
                WHERE player_id = :p AND league_year_id = :ly AND demand_type = 'fa'
            """), {"aav": step["min_aav"], "tot": step["min_total_value"],
                   "p": int(a["player_id"]), "ly": int(a["league_year_id"])})
            summary["asks_lowered"] = summary.get("asks_lowered", 0) + 1
    conn.execute(update(auc).where(auc.c.id == int(a["id"])).values(**vals))


# ── Execute auction signing ─────────────────────────────────────────

def _execute_auction_signing(
    conn,
    auction_id: int,
    winning_offer_id: int,
    league_year_id: int,
    current_week: int,
    score: Optional[float] = None,
    bidder_count: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Execute the winning auction bid as a contract signing.
    Reuses sign_free_agent() from services.transactions.
    """
    t = _t(conn)
    auc = t["auction"]
    offers = t["offers"]
    tx_log = t["tx_log"]

    # Load winning offer
    offer = conn.execute(
        select(offers).where(offers.c.id == winning_offer_id)
    ).first()
    if not offer:
        raise ValueError(f"Offer {winning_offer_id} not found")
    o = offer._mapping

    # Load auction
    auction = conn.execute(
        select(auc).where(auc.c.id == auction_id)
    ).first()
    a = auction._mapping

    # Parse salaries
    salaries_raw = o["salaries_json"]
    if isinstance(salaries_raw, str):
        salaries_list = json.loads(salaries_raw)
    else:
        salaries_list = salaries_raw
    salaries = [Decimal(str(s)) for s in salaries_list]

    # Get game_week_id for the current week
    ly_row = conn.execute(sa_text(
        "SELECT id FROM game_weeks WHERE league_year_id = :ly AND week_index = :w LIMIT 1"
    ), {"ly": league_year_id, "w": current_week}).first()
    game_week_id = ly_row[0] if ly_row else None

    # Sign via existing mechanism
    from services.transactions import sign_free_agent
    signing_result = sign_free_agent(
        conn,
        player_id=int(a["player_id"]),
        org_id=int(o["org_id"]),
        years=int(o["years"]),
        salaries=salaries,
        bonus=Decimal(str(o["bonus"])),
        level_id=int(o["level_id"]),
        league_year_id=league_year_id,
        game_week_id=game_week_id,
        executed_by="fa_auction",
        allow_auction=True,
    )

    # sign_free_agent records the market row as a direct signing; tag it as
    # an auction result so pricing/calibration can tell the two apart.
    conn.execute(
        sa_text("UPDATE fa_market_history SET source = 'fa_auction' "
                "WHERE contract_id = :cid"),
        {"cid": signing_result["contract_id"]},
    )

    # Mark auction completed
    done = dict(phase="completed", winning_offer_id=winning_offer_id,
                phase_started_week=current_week)
    if "outcome" in auc.c:
        done.update(outcome="signed", closed_week=current_week, closed_at=datetime.utcnow(),
                    winning_score=None if score is None else round(float(score), 5),
                    bidder_count=bidder_count)
    conn.execute(update(auc).where(auc.c.id == auction_id).values(**done))

    # Mark winning offer
    conn.execute(
        update(offers)
        .where(offers.c.id == winning_offer_id)
        .values(status="won")
    )

    # Mark all other active offers as lost
    conn.execute(
        update(offers)
        .where(and_(
            offers.c.auction_id == auction_id,
            offers.c.id != winning_offer_id,
            offers.c.status == "active",
        ))
        .values(status="lost")
    )

    # Log the auction signing
    conn.execute(tx_log.insert().values(
        transaction_type="fa_auction_sign",
        league_year_id=league_year_id,
        primary_org_id=int(o["org_id"]),
        contract_id=signing_result["contract_id"],
        player_id=int(a["player_id"]),
        details=json.dumps({
            "auction_id": auction_id,
            "offer_id": winning_offer_id,
            "signing_transaction_id": signing_result["transaction_id"],
            "contract_id": signing_result["contract_id"],
        }),
        executed_by="fa_auction",
    ))

    log.info(
        "auction_signing: auction=%d player=%d org=%d contract=%d",
        auction_id, int(a["player_id"]), int(o["org_id"]),
        signing_result["contract_id"],
    )
    return signing_result


# ── End of the free-agency window ───────────────────────────────────

def close_free_agency_auctions(conn, league_year_id: int,
                               current_week: int) -> Dict[str, Any]:
    """
    Resolve every auction still active when the FA window closes.

    * Auctions with at least one active offer are run through their
      remaining phases immediately (listening -> finalize -> signed).
    * Auctions that never drew an offer are marked ``expired`` and the
      player is parked on a 1-year fallback deal (``contracts.fa_fallback``)
      at AAA (level 8) for players coming off an MLB contract, otherwise at
      level 4, with the MLB org that has the fewest players at that level.
      The org can release him at no cost before week 1.

    Each auction is isolated in a SAVEPOINT so one failure cannot block the
    close. Returns a summary.
    """
    from services.league_config import get_fa_config, cfg_int

    t = _t(conn)
    auc = t["auction"]
    offers = t["offers"]
    cfg = get_fa_config(conn)
    mlb_level = cfg_int(cfg, "fa_fallback_mlb_level", 8)
    minor_level = cfg_int(cfg, "fa_fallback_minor_level", 4)

    summary: Dict[str, Any] = {
        "signed_with_offers": 0, "expired_no_offers": 0, "fallback_deals": 0,
        "errors": [], "fallback": [],
    }

    # Every active auction, whatever league year it was stamped with
    # (players released in season carry that season's id).
    active = conn.execute(
        select(auc).where(auc.c.phase.in_(["open", "listening", "finalize"]))
    ).all()
    summary["all_offers_failed"] = 0

    for row in active:
        a = dict(row._mapping)
        auction_id = int(a["id"])
        try:
            with conn.begin_nested():
                n_offers = conn.execute(
                    select(func.count()).where(and_(
                        offers.c.auction_id == auction_id,
                        offers.c.status == "active",
                    ))
                ).scalar_one()
                outcome = "expired_no_offers"
                if n_offers > 0:
                    # Force the remaining phases: each pass advances one phase.
                    for _ in range(3):
                        cur = conn.execute(
                            select(auc).where(auc.c.id == auction_id)
                        ).first()._mapping
                        if cur["phase"] not in ("open", "listening", "finalize"):
                            break
                        week = int(cur["phase_started_week"]) + 1
                        _advance_one_auction(
                            conn, cur, auc, offers, week, league_year_id,
                            {"still_open": 0, "open_to_listening": 0,
                             "listening_to_finalize": 0, "finalize_to_completed": 0},
                        )
                        if conn.execute(select(auc.c.phase).where(auc.c.id == auction_id)).scalar() == "open":
                            break      # every offer failed to sign: reopened
                    if conn.execute(select(auc.c.phase).where(auc.c.id == auction_id)).scalar() == "completed":
                        summary["signed_with_offers"] += 1
                        continue
                    outcome = "all_offers_failed"

                # No offer could sign: expire + fallback deal
                vals = dict(phase="expired", phase_started_week=current_week)
                if "outcome" in auc.c:
                    vals.update(outcome=outcome, closed_week=current_week, closed_at=datetime.utcnow())
                conn.execute(update(auc).where(auc.c.id == auction_id).values(**vals))
                summary[outcome] += 1
                deal = _fallback_sign(conn, int(a["player_id"]), league_year_id,
                                      mlb_level, minor_level)
                if deal:
                    summary["fallback_deals"] += 1
                    summary["fallback"].append(deal)
                    _notify_org(conn, deal["org_id"],
                                f"Free agency closed: {_player_name(conn, deal['player_id'])} was placed on "
                                f"your level {deal['level']} roster on a one-year fallback deal. You can "
                                f"release him at no cost before the season starts.")
        except Exception as e:
            log.exception("auction %d: close failed", auction_id)
            summary["errors"].append({"auction_id": auction_id, "error": str(e)})

    log.info("fa close: %s", {k: v for k, v in summary.items() if k != "fallback"})
    return summary


def _fallback_sign(conn, player_id: int, league_year_id: int,
                   mlb_level: int, minor_level: int) -> Optional[Dict[str, Any]]:
    """1-year minor-salary fallback deal for an unsigned free agent."""
    from services.contract_ops import MINOR_SALARY

    if conn.execute(sa_text(
        "SELECT 1 FROM player_retirements WHERE player_id = :pid"
    ), {"pid": player_id}).first():
        return None
    if conn.execute(sa_text("""
        SELECT 1 FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        WHERE c.playerID = :pid AND c.isFinished = 0 LIMIT 1
    """), {"pid": player_id}).first():
        return None   # signed elsewhere meanwhile

    last_level = conn.execute(sa_text("""
        SELECT current_level FROM contracts
        WHERE playerID = :pid ORDER BY id DESC LIMIT 1
    """), {"pid": player_id}).scalar()
    level = mlb_level if (last_level is not None and int(last_level) >= 9) else minor_level

    # MLB org with the fewest players held at that level
    org_row = conn.execute(sa_text("""
        SELECT o.id, COUNT(c.id) AS n
        FROM organizations o
        LEFT JOIN contractTeamShare cts ON cts.orgID = o.id AND cts.isHolder = 1
        LEFT JOIN contractDetails cd ON cd.id = cts.contractDetailsID
        LEFT JOIN contracts c ON c.id = cd.contractID AND c.isFinished = 0
             AND c.current_level = :lvl AND cd.year = c.current_year
        WHERE o.id BETWEEN 1 AND 30
        GROUP BY o.id
        ORDER BY n ASC, o.id ASC
        LIMIT 1
    """), {"lvl": level}).first()
    if not org_row:
        return None
    org_id = int(org_row[0])

    ly_val = conn.execute(sa_text(
        "SELECT league_year FROM league_years WHERE id = :id"), {"id": league_year_id}
    ).scalar()
    res = conn.execute(sa_text("""
        INSERT INTO contracts
            (playerID, years, current_year, isExtension, isBuyout, isActive, bonus,
             signingOrg, current_level, leagueYearSigned, isFinished, onIR, fa_fallback)
        VALUES (:pid, 1, 1, 0, 0, 1, 0.00, :org, :lvl, :ly, 0, 0, 1)
    """), {"pid": player_id, "org": org_id, "lvl": level, "ly": ly_val})
    contract_id = res.lastrowid
    det = conn.execute(sa_text(
        "INSERT INTO contractDetails (contractID, year, salary) VALUES (:cid, 1, :sal)"
    ), {"cid": contract_id, "sal": MINOR_SALARY})
    conn.execute(sa_text("""
        INSERT INTO contractTeamShare (contractDetailsID, orgID, isHolder, salary_share)
        VALUES (:did, :org, 1, 1.00)
    """), {"did": det.lastrowid, "org": org_id})

    try:
        with conn.begin_nested():
            conn.execute(t["tx_log"].insert().values(
                transaction_type="fa_fallback",
                league_year_id=league_year_id,
                primary_org_id=org_id,
                contract_id=contract_id,
                player_id=player_id,
                details=json.dumps({"level": level, "salary": float(MINOR_SALARY),
                                    "reason": "no offers at FA close"}),
                executed_by="system",
                notes="Unsigned free agent parked on a 1-year fallback deal",
            ))
    except Exception as e:  # enum not migrated yet
        log.debug("fa_fallback tx log skipped: %s", e)

    return {"player_id": player_id, "org_id": org_id, "level": level,
            "contract_id": contract_id}


# ── Outcomes report (admin) ─────────────────────────────────────────

def fa_outcomes(conn, league_year_id: Optional[int] = None) -> Dict[str, Any]:
    """
    How auctions ended: counts by outcome, price paid vs the player's ask by
    WAR band, falling-ask effect, failed signings, unsigned players, auctions
    still active (by the league year they were stamped with) and the market
    rate. ``league_year_id`` limits it to auctions of that year.
    """
    where = "WHERE a.league_year_id = :ly" if league_year_id else ""
    p = {"ly": int(league_year_id)} if league_year_id else {}

    def f(v):
        return None if v is None else float(v)

    by_outcome = [{"outcome": r[0], "auctions": int(r[1])} for r in conn.execute(sa_text(f"""
        SELECT COALESCE(a.outcome, a.phase) k, COUNT(*) FROM fa_auction a {where} GROUP BY k ORDER BY 2 DESC
    """), p).all()]
    active = [{"league_year_id": int(r[0]), "phase": r[1], "auctions": int(r[2])} for r in conn.execute(sa_text("""
        SELECT league_year_id, phase, COUNT(*) FROM fa_auction
        WHERE phase IN ('open', 'listening', 'finalize') GROUP BY 1, 2 ORDER BY 1, 2
    """)).all()]
    band = """CASE WHEN a.war_at_entry <= 0 THEN 'a: <=0' WHEN a.war_at_entry < 1 THEN 'b: 0-1'
                   WHEN a.war_at_entry < 2 THEN 'c: 1-2' WHEN a.war_at_entry < 4 THEN 'd: 2-4' ELSE 'e: 4+' END"""
    and_signed = ("AND" if where else "WHERE") + " a.outcome = 'signed'"
    signed = [dict(r) for r in conn.execute(sa_text(f"""
        SELECT {band} AS war_band, COUNT(*) AS signed,
               AVG(COALESCE(a.initial_min_aav, a.min_aav)) AS avg_initial_ask,
               AVG(o.aav) AS avg_aav, AVG(o.aav / NULLIF(COALESCE(a.initial_min_aav, a.min_aav), 0)) AS price_to_ask,
               AVG(o.years) AS avg_years, AVG(a.bidder_count) AS avg_bidders
        FROM fa_auction a JOIN fa_auction_offers o ON o.id = a.winning_offer_id
        {where} {and_signed}
        GROUP BY war_band ORDER BY war_band
    """), p).mappings().all()]
    for r in signed:
        for k in ("avg_initial_ask", "avg_aav", "price_to_ask", "avg_years", "avg_bidders"):
            r[k] = None if r[k] is None else round(float(r[k]), 3)
    decay_row = conn.execute(sa_text(f"""
        SELECT COUNT(*), AVG(a.ask_decay_steps), AVG(1 - a.min_aav / NULLIF(a.initial_min_aav, 0)),
               SUM(a.outcome = 'signed')
        FROM fa_auction a {where} {"AND" if where else "WHERE"} a.ask_decay_steps > 0
    """), p).first()
    failed = [dict(r) for r in conn.execute(sa_text(f"""
        SELECT o.auction_id, a.player_id, o.org_id, o.aav, o.bonus, o.fail_reason
        FROM fa_auction_offers o JOIN fa_auction a ON a.id = o.auction_id
        {where} {"AND" if where else "WHERE"} o.status = 'failed'
        ORDER BY o.auction_id
    """), p).mappings().all()]
    for r in failed:
        r["aav"], r["bonus"] = f(r["aav"]), f(r["bonus"])
    unsigned = [dict(r) for r in conn.execute(sa_text(f"""
        SELECT a.id AS auction_id, a.player_id, p.firstName, p.lastName, a.age_at_entry AS age,
               a.war_at_entry AS war, COALESCE(a.initial_min_aav, a.min_aav) AS initial_ask,
               a.min_aav AS final_ask, a.outcome
        FROM fa_auction a JOIN simbbPlayers p ON p.id = a.player_id
        {where} {"AND" if where else "WHERE"} a.outcome IN ('expired_no_offers', 'all_offers_failed')
        ORDER BY a.war_at_entry DESC LIMIT 25
    """), p).mappings().all()]
    for r in unsigned:
        r["war"], r["initial_ask"], r["final_ask"] = f(r["war"]), f(r["initial_ask"]), f(r["final_ask"])
        r["name"] = f"{r.pop('firstName')} {r.pop('lastName')}"
    rate = None
    if league_year_id:
        try:
            from services.market_pricing import market_rate_breakdown
            b = market_rate_breakdown(conn, int(league_year_id))
            rate = {k: (float(v) if hasattr(v, "quantize") else v) for k, v in b.items()}
        except Exception as e:  # noqa: BLE001
            rate = {"error": str(e)}
    return {
        "league_year_id": league_year_id,
        "by_outcome": by_outcome,
        "active_auctions": active,
        "signed_by_war_band": signed,
        "falling_asks": {"auctions": int(decay_row[0] or 0),
                         "avg_steps": f(decay_row[1]), "avg_drop": f(decay_row[2]),
                         "signed_after_drop": int(decay_row[3] or 0)},
        "failed_signings": failed,
        "unsigned_top25": unsigned,
        "market_rate": rate,
    }


# ── Auction board (fuzzied view) ────────────────────────────────────

def get_auction_board(
    conn,
    league_year_id: int,
    viewer_org_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Return all active auctions with fuzzied competitor info.
    Own offer: exact. Competitors: teams listed alphabetically, amounts NOT shown.
    """
    t = _t(conn)
    auc = t["auction"]
    offers = t["offers"]
    players = t["players"]
    orgs = t["organizations"]

    auctions = conn.execute(
        select(
            auc,
            players.c.firstname,
            players.c.lastname,
            players.c.ptype,
        )
        .select_from(auc.join(players, players.c.id == auc.c.player_id))
        .where(auc.c.phase.in_(["open", "listening", "finalize"]))
        .order_by(auc.c.war_at_entry.desc())
    ).all()

    if not auctions:
        return []

    # Batch-load ALL offers for all active auctions in one query
    auction_ids = [int(r._mapping["id"]) for r in auctions]
    all_offers_rows = conn.execute(
        select(
            offers.c.id,
            offers.c.auction_id,
            offers.c.org_id,
            offers.c.total_value,
            offers.c.aav,
            offers.c.years,
            offers.c.bonus,
            offers.c.salaries_json,
            offers.c.status,
            offers.c.level_id,
        )
        .where(and_(
            offers.c.auction_id.in_(auction_ids),
            # competitors are counted from 'active' only (below); the other
            # statuses are loaded so the viewer sees their own offer's state
            offers.c.status.in_(["active", "outbid", "withdrawn", "failed"]),
        ))
    ).all()

    # Group offers by auction_id
    offers_by_auction = {}
    all_competing_org_ids = set()
    for o in all_offers_rows:
        om = o._mapping
        aid = int(om["auction_id"])
        offers_by_auction.setdefault(aid, []).append(om)
        if om["status"] == "active":
            all_competing_org_ids.add(int(om["org_id"]))

    # Batch-load all competing org names in one query
    org_abbrev_map = {}
    if all_competing_org_ids:
        org_rows = conn.execute(
            select(orgs.c.id, orgs.c.org_abbrev)
            .where(orgs.c.id.in_(list(all_competing_org_ids)))
        ).all()
        org_abbrev_map = {int(r._mapping["id"]): r._mapping["org_abbrev"]
                         for r in org_rows}

    from services.player_demands import effective_offer_value, offer_value_settings
    value_rules = offer_value_settings(conn)
    board_pids = [int(r._mapping["player_id"]) for r in auctions]
    board_svc = {}
    if board_pids:
        board_svc = {int(r[0]): int(r[1] or 0) for r in conn.execute(sa_text(
            "SELECT player_id, mlb_service_years FROM player_service_time WHERE player_id IN :ids"
        ).bindparams(bindparam("ids", expanding=True)), {"ids": board_pids}).all()}

    result = []
    for row in auctions:
        a = row._mapping
        auction_id = int(a["id"])

        all_offers = offers_by_auction.get(auction_id, [])

        # Count active offers
        active_count = sum(1 for o in all_offers if o["status"] == "active")

        # Competing org names (alphabetically)
        org_names = sorted(
            org_abbrev_map.get(int(o["org_id"]), "?")
            for o in all_offers if o["status"] == "active"
        )

        # Viewer's own offer (exact details)
        my_offer = None
        if viewer_org_id:
            for o in all_offers:
                if int(o["org_id"]) == viewer_org_id:
                    salaries = o["salaries_json"]
                    if isinstance(salaries, str):
                        salaries = json.loads(salaries)
                    my_offer = {
                        "offer_id": int(o["id"]),
                        "years": int(o["years"]),
                        "bonus": float(o["bonus"]),
                        "total_value": float(o["total_value"]),
                        "aav": float(o["aav"]),
                        "salaries": salaries,
                        "level_id": int(o["level_id"]),
                        "status": o["status"],
                        "offer_value": float(effective_offer_value(
                            Decimal(str(o["total_value"])) - Decimal(str(o["bonus"] or 0)),
                            o["bonus"] or 0, value_rules["bonus_value_premium"])),
                    }
                    break

        entry = {
            "auction_id": auction_id,
            "player_id": int(a["player_id"]),
            "player_name": f"{a['firstname']} {a['lastname']}".strip(),
            "player_type": a["ptype"],
            "war": float(a["war_at_entry"]),
            "age": int(a["age_at_entry"]),
            "phase": a["phase"],
            "min_aav": float(a["min_aav"]),
            "min_total_value": float(a["min_total_value"]),
            "min_years": int(a["min_years"]),
            "max_years": int(a["max_years"]),
            "offer_count": active_count,
            "competing_teams": org_names,  # alphabetical, no amounts
            "my_offer": my_offer,
            "entered_week": int(a["entered_week"]),
            "phase_started_week": int(a["phase_started_week"]),
            "auction_league_year_id": int(a["league_year_id"]),
            "initial_min_aav": float(a["initial_min_aav"]) if a.get("initial_min_aav") is not None else float(a["min_aav"]),
            "ask_decay_steps": int(a.get("ask_decay_steps") or 0),
            "rounds_without_offer": int(a.get("rounds_without_offer") or 0),
            # how the player values an offer (MLB-level contracts)
            "bonus_value_premium": float(value_rules["bonus_value_premium"]),
            "veteran_min_salary": (float(value_rules["veteran_min_salary"])
                                   if board_svc.get(int(a["player_id"]), 0) >= value_rules["veteran_service_years"]
                                   else None),
        }
        result.append(entry)

    # Enrich with structured ratings, fog-of-war, and scouting status
    if result:
        try:
            player_ids = [e["player_id"] for e in result]

            # Load full player rows for display building
            attr_rows = conn.execute(
                select(players).where(players.c.id.in_(player_ids))
            ).all()

            from services.player_display import load_display_context, build_player_display
            display_ctx = load_display_context(conn)

            # Build display dicts for each player
            display_map = {}
            for r in attr_rows:
                m = dict(r._mapping)
                m["current_level"] = 9  # FA players — use MLB scale
                pd = build_player_display(m, display_ctx)
                display_map[int(m["id"])] = pd

            # Apply fog-of-war if viewing as a specific org
            if viewer_org_id:
                display_list = [display_map[pid] for pid in player_ids if pid in display_map]
                if display_list:
                    from services.attribute_visibility import get_visible_players_batch
                    holding_org_ids = {pid: 0 for pid in player_ids}
                    player_levels = {pid: 9 for pid in player_ids}
                    visible = get_visible_players_batch(
                        conn, display_list, viewer_org_id,
                        holding_org_ids, player_levels,
                        display_ctx["dist_by_level"], display_ctx["col_cats"],
                        display_ctx["position_weights"],
                        force_free_agent=True,
                    )
                    display_map = {p["id"]: p for p in visible}

            # Load scouting actions
            scouting_map = {}
            if viewer_org_id:
                try:
                    from services.attribute_visibility import _load_scouting_actions_batch
                    actions = _load_scouting_actions_batch(conn, viewer_org_id, player_ids)
                    for pid, acts in actions.items():
                        act_types = set(acts) if isinstance(acts, (list, set)) else set()
                        scouting_map[pid] = {
                            "attrs_precise": "pro_attrs_precise" in act_types,
                            "pots_precise": "pro_potential_precise" in act_types,
                            "available_actions": _available_pro_actions(act_types),
                        }
                except Exception:
                    pass

            # Batch-load listed positions
            lp_map = {}
            try:
                from services.listed_position import POSITION_DISPLAY
                lp_rows = conn.execute(sa_text(
                    "SELECT player_id, position_code FROM player_listed_position "
                    "WHERE player_id IN :pids"
                ), {"pids": tuple(player_ids)}).all()
                for r in lp_rows:
                    m = r._mapping
                    lp_map[int(m["player_id"])] = POSITION_DISPLAY.get(m["position_code"], m["position_code"])
            except Exception:
                pass

            # Attach to entries
            for entry in result:
                pid = entry["player_id"]
                pd = display_map.get(pid, {})
                entry["bio"] = pd.get("bio", {})
                entry["ratings"] = pd.get("ratings", {})
                entry["potentials"] = pd.get("potentials", {})
                entry["listed_position"] = lp_map.get(pid)
                entry["scouting"] = scouting_map.get(pid, {
                    "attrs_precise": False,
                    "pots_precise": False,
                    "available_actions": ["pro_attrs_precise", "pro_potential_precise"],
                })
        except Exception as e:
            log.warning("Auction board rating enrichment failed: %s", e)

    return result


def get_auction_detail(
    conn, auction_id: int, viewer_org_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Single auction detail with same view rules as the board."""
    t = _t(conn)
    auc = t["auction"]
    players = t["players"]

    auction = conn.execute(
        select(auc, players.c.firstname, players.c.lastname, players.c.ptype)
        .select_from(auc.join(players, players.c.id == auc.c.player_id))
        .where(auc.c.id == auction_id)
    ).first()
    if not auction:
        return None

    a = auction._mapping
    board = get_auction_board(conn, int(a["league_year_id"]), viewer_org_id)
    for entry in board:
        if entry["auction_id"] == auction_id:
            return entry

    # Auction exists but not in active phases — return basic info
    return {
        "auction_id": auction_id,
        "player_id": int(a["player_id"]),
        "player_name": f"{a['firstname']} {a['lastname']}".strip(),
        "phase": a["phase"],
        "war": float(a["war_at_entry"]),
        "age": int(a["age_at_entry"]),
    }


# ── One club's offers ───────────────────────────────────────────────

def get_org_offers(conn, org_id: int, league_year_id: int) -> Dict[str, Any]:
    """
    Every offer a club has made: on auctions still running (whatever year
    they were stamped with) and on auctions of ``league_year_id`` that have
    closed, so won / lost / failed offers stay visible after the board drops
    the auction. Also the club's cash position: signing budget, what its
    active offers hold, and what is left to commit.

    Competitors are named, never priced, as on the board.
    """
    t = _t(conn)
    auc_cols, offer_cols = t["auction"].c, t["offers"].c
    outcome_sql = "a.outcome" if "outcome" in auc_cols else "NULL"
    fail_sql = "o.fail_reason" if "fail_reason" in offer_cols else "NULL"

    rows = conn.execute(sa_text(f"""
        SELECT o.id AS offer_id, o.auction_id, o.years, o.bonus, o.total_value,
               o.aav, o.salaries_json, o.level_id, o.status,
               o.submitted_week, o.last_updated_week, {fail_sql} AS fail_reason,
               a.player_id, a.phase, a.phase_started_week, a.entered_week,
               a.min_aav, a.min_total_value, a.min_years, a.max_years,
               a.war_at_entry, a.age_at_entry, a.league_year_id AS auction_league_year_id,
               a.winning_offer_id, {outcome_sql} AS outcome,
               p.firstname, p.lastname, p.ptype,
               worg.org_abbrev AS winner_abbrev
        FROM fa_auction_offers o
        JOIN fa_auction a ON a.id = o.auction_id
        JOIN simbbPlayers p ON p.id = a.player_id
        LEFT JOIN fa_auction_offers wo ON wo.id = a.winning_offer_id
        LEFT JOIN organizations worg ON worg.id = wo.org_id
        WHERE o.org_id = :org
          AND (a.phase IN ('open', 'listening', 'finalize') OR a.league_year_id = :ly)
        ORDER BY o.id DESC
    """), {"org": int(org_id), "ly": int(league_year_id)}).mappings().all()

    # Who else is bidding on the auctions still running
    live_ids = [int(r["auction_id"]) for r in rows
                if r["phase"] in ("open", "listening", "finalize")]
    rivals: Dict[int, List[str]] = {}
    if live_ids:
        for r in conn.execute(sa_text("""
            SELECT o.auction_id, org.org_abbrev
            FROM fa_auction_offers o
            JOIN organizations org ON org.id = o.org_id
            WHERE o.auction_id IN :ids AND o.status = 'active' AND o.org_id <> :org
            ORDER BY org.org_abbrev
        """).bindparams(bindparam("ids", expanding=True)),
                {"ids": live_ids, "org": int(org_id)}).all():
            rivals.setdefault(int(r[0]), []).append(r[1])

    from services.player_demands import effective_offer_value, offer_value_settings
    premium = offer_value_settings(conn)["bonus_value_premium"]
    settings = _fa_settings(conn)

    offers = []
    for r in rows:
        live = r["phase"] in ("open", "listening", "finalize")
        holds = live and r["status"] == "active"
        offers.append({
            "offer_id": int(r["offer_id"]),
            "auction_id": int(r["auction_id"]),
            "player_id": int(r["player_id"]),
            "player_name": f"{r['firstname']} {r['lastname']}".strip(),
            "player_type": r["ptype"],
            "age": int(r["age_at_entry"]),
            "war": float(r["war_at_entry"]),
            "status": r["status"],
            "fail_reason": r["fail_reason"],
            "years": int(r["years"]),
            "bonus": float(r["bonus"]),
            "salaries": _salary_list(r["salaries_json"]),
            "total_value": float(r["total_value"]),
            "aav": float(r["aav"]),
            "level_id": int(r["level_id"]),
            "offer_value": float(effective_offer_value(
                Decimal(str(r["total_value"])) - Decimal(str(r["bonus"] or 0)),
                r["bonus"] or 0, premium)),
            # what this offer holds against the club's cash right now
            "commitment": float(offer_commitment(
                r["bonus"], r["salaries_json"], settings["include_salary"])) if holds else 0.0,
            "submitted_week": int(r["submitted_week"]),
            "last_updated_week": int(r["last_updated_week"]),
            "auction": {
                "phase": r["phase"],
                "is_active": live,
                "phase_started_week": int(r["phase_started_week"]),
                "entered_week": int(r["entered_week"]),
                "league_year_id": int(r["auction_league_year_id"]),
                "min_aav": float(r["min_aav"]),
                "min_total_value": float(r["min_total_value"]),
                "min_years": int(r["min_years"]),
                "max_years": int(r["max_years"]),
                "competing_teams": rivals.get(int(r["auction_id"]), []) if live else [],
                "outcome": r["outcome"],
                "signed_with": r["winner_abbrev"] if not live else None,
            },
        })

    from services.transactions import _get_signing_budget
    available = _get_signing_budget(conn, int(org_id), int(league_year_id))
    held = reserved_commitments(conn, int(org_id), include_salary=settings["include_salary"])
    return {
        "org_id": int(org_id),
        "league_year_id": int(league_year_id),
        "budget": {
            "available": float(available),
            "held": float(held),
            # with reservation off, held offers do not reduce what can be bid
            "free": float(available - held) if settings["reserve"] else float(available),
            "reserves_offers": bool(settings["reserve"]),
            "holds_first_salary": bool(settings["include_salary"]),
        },
        "offers": offers,
    }


# ── Free agent pool (paginated, fuzzed) ─────────────────────────────

def get_free_agent_pool(
    conn,
    viewing_org_id: int,
    league_year_id: int,
    page: int = 1,
    per_page: int = 50,
    filters: Optional[Dict[str, Any]] = None,
    sort: str = "lastname",
    sort_dir: str = "asc",
) -> Dict[str, Any]:
    """
    Paginated list of unsigned non-amateur players with fog-of-war
    fuzzed attributes, auction status, demand summaries, and scouting info.

    Excludes INTAM (org 339) and HS (org 340) players.
    """
    t = _t(conn)
    contracts = t["contracts"]
    details_tbl = Table("contractDetails", MetaData(), autoload_with=conn.engine)
    shares = Table("contractTeamShare", MetaData(), autoload_with=conn.engine)
    players = t["players"]
    auc = t["auction"]
    offers = t["offers"]
    demands_tbl = t["demands"]
    orgs = t["organizations"]

    filters = filters or {}

    # Use raw SQL for the free agent query — much faster than NOT IN subquery.
    # Finds players who have contract history but no active holder,
    # excludes amateur levels (< 3), and does pagination in one shot.
    filters = filters or {}

    # Build WHERE fragments for filters
    filter_clauses = []
    params: Dict[str, Any] = {"ly": league_year_id}

    if filters.get("ptype"):
        filter_clauses.append("AND p.ptype = :ptype")
        params["ptype"] = filters["ptype"]
    if filters.get("area"):
        filter_clauses.append("AND p.area = :area")
        params["area"] = filters["area"]
    if filters.get("min_age"):
        filter_clauses.append("AND p.age >= :min_age")
        params["min_age"] = filters["min_age"]
    if filters.get("max_age"):
        filter_clauses.append("AND p.age <= :max_age")
        params["max_age"] = filters["max_age"]
    if filters.get("search") and len(filters["search"]) >= 2:
        filter_clauses.append("AND (p.firstname LIKE :search OR p.lastname LIKE :search)")
        params["search"] = f"%{filters['search']}%"
    if filters.get("has_auction"):
        # In the query (not post-pagination) so total/pages stay correct.
        filter_clauses.append(
            "AND EXISTS (SELECT 1 FROM fa_auction fa_f WHERE fa_f.player_id = p.id "
            "AND fa_f.phase IN ('open', 'listening', 'finalize'))"
        )

    # Signing path and tier, by the same rule as waivers._derive_fa_type:
    # 6+ MLB service years sign through an auction, everyone else signs at
    # a tier price.
    from services.waivers import FA_THRESHOLD
    svc_sql = ("COALESCE((SELECT st_f.mlb_service_years FROM player_service_time st_f "
               "WHERE st_f.player_id = p.id LIMIT 1), 0)")
    tier_sql = {
        "mlb_fa": f"AND {svc_sql} >= {int(FA_THRESHOLD)}",
        "milb_fa": f"AND {svc_sql} < {int(FA_THRESHOLD)} AND c_last.current_level < 9",
        "pre_arb": f"AND {svc_sql} < 3 AND c_last.current_level >= 9",
        "arb": (f"AND {svc_sql} >= 3 AND {svc_sql} < {int(FA_THRESHOLD)} "
                "AND c_last.current_level >= 9"),
    }
    if filters.get("fa_type") in tier_sql:
        filter_clauses.append(tier_sql[filters["fa_type"]])
    if filters.get("path") == "auction":
        filter_clauses.append(tier_sql["mlb_fa"])
    elif filters.get("path") == "sign":
        filter_clauses.append(f"AND {svc_sql} < {int(FA_THRESHOLD)}")

    filter_sql = "\n        ".join(filter_clauses)

    # Sort
    sort = {"name": "lastname", "ovr": "displayovr", "pos": "ptype"}.get(sort, sort)
    allowed_sorts = {
        "lastname", "firstname", "age", "ptype", "area", "displayovr",
    }
    if sort not in allowed_sorts and not sort.endswith("_base") and not sort.endswith("_pot"):
        sort = "lastname"
    if sort_dir not in ("asc", "desc"):
        sort_dir = "asc"
    order_sql = f"p.{sort} {sort_dir}" if sort in allowed_sorts else f"p.lastname ASC"
    # For _base/_pot sorts, validate column exists to prevent injection
    if sort.endswith("_base") or sort.endswith("_pot"):
        # Validate against reflected table
        if hasattr(players.c, sort):
            order_sql = f"p.{sort} {sort_dir}"
        else:
            order_sql = "p.lastname ASC"

    # Main query: EXISTS/NOT EXISTS to find players with contracts but not currently held
    # Also excludes players currently on the waiver wire (active waivers)
    count_sql = sa_text(f"""
        SELECT COUNT(DISTINCT p.id)
        FROM simbbPlayers p
        INNER JOIN (
            SELECT playerID, MAX(id) AS max_cid FROM contracts GROUP BY playerID
        ) latest ON latest.playerID = p.id
        INNER JOIN contracts c_last ON c_last.id = latest.max_cid
        WHERE EXISTS (SELECT 1 FROM contracts c_any WHERE c_any.playerID = p.id)
          AND NOT EXISTS (
            SELECT 1 FROM contracts c
            JOIN contractDetails cd ON cd.contractID = c.id
            JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
            WHERE c.playerID = p.id AND c.isFinished = 0 AND cts.isHolder = 1
          )
          AND NOT EXISTS (
            SELECT 1 FROM waiver_claims wc
            WHERE wc.player_id = p.id AND wc.status = 'active'
          )
          AND NOT EXISTS (
            SELECT 1 FROM player_retirements pr WHERE pr.player_id = p.id
          )
          AND c_last.current_level >= 2
          {filter_sql}
    """)

    total = conn.execute(count_sql, params).scalar() or 0

    offset_val = (page - 1) * per_page
    params["limit"] = per_page
    params["offset"] = offset_val

    data_sql = sa_text(f"""
        SELECT p.*, c_last.current_level AS last_level, o.org_abbrev AS last_org_abbrev
        FROM simbbPlayers p
        INNER JOIN (
            SELECT playerID, MAX(id) AS max_cid FROM contracts GROUP BY playerID
        ) latest ON latest.playerID = p.id
        INNER JOIN contracts c_last ON c_last.id = latest.max_cid
        INNER JOIN contractDetails cd_last ON cd_last.contractID = c_last.id AND cd_last.year = 1
        INNER JOIN contractTeamShare cts_last ON cts_last.contractDetailsID = cd_last.id
        INNER JOIN organizations o ON o.id = cts_last.orgID
        WHERE EXISTS (SELECT 1 FROM contracts c_any WHERE c_any.playerID = p.id)
          AND NOT EXISTS (
            SELECT 1 FROM contracts c
            JOIN contractDetails cd ON cd.contractID = c.id
            JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
            WHERE c.playerID = p.id AND c.isFinished = 0 AND cts.isHolder = 1
          )
          AND NOT EXISTS (
            SELECT 1 FROM waiver_claims wc
            WHERE wc.player_id = p.id AND wc.status = 'active'
          )
          AND NOT EXISTS (
            SELECT 1 FROM player_retirements pr WHERE pr.player_id = p.id
          )
          AND c_last.current_level >= 2
          {filter_sql}
        ORDER BY {order_sql}
        LIMIT :limit OFFSET :offset
    """)

    rows = conn.execute(data_sql, params).mappings().all()

    player_ids = [int(r["id"]) for r in rows]
    if not player_ids:
        pages = 0 if total == 0 else (total + per_page - 1) // per_page
        return {"total": total, "page": page, "per_page": per_page, "pages": pages, "players": []}

    # Batch-load listed positions
    lp_map = {}
    try:
        from services.listed_position import POSITION_DISPLAY
        lp_rows = conn.execute(sa_text(
            "SELECT player_id, position_code FROM player_listed_position "
            "WHERE player_id IN :pids"
        ), {"pids": tuple(player_ids)}).all()
        for r in lp_rows:
            m = r._mapping if hasattr(r, '_mapping') else r
            code = m["position_code"] if hasattr(m, '__getitem__') else r[1]
            pid = m["player_id"] if hasattr(m, '__getitem__') else r[0]
            lp_map[int(pid)] = POSITION_DISPLAY.get(code, code)
    except Exception as e:
        log.warning("Listed position load failed: %s", e)

    # Build structured player dicts via shared display builder
    from services.player_display import load_display_context, build_player_display
    display_ctx = load_display_context(conn)

    filtered_list = []
    for r in rows:
        m = dict(r)
        # Use last_level for distribution lookup (FA players have no active level)
        m["current_level"] = m.get("last_level") or 9
        p = build_player_display(m, display_ctx)
        p["last_level"] = int(m["last_level"]) if m.get("last_level") else None
        p["last_org_abbrev"] = m.get("last_org_abbrev")
        filtered_list.append(p)

    # Apply fog-of-war via roster's visibility system
    if viewing_org_id:
        try:
            from services.attribute_visibility import get_visible_players_batch
            holding_org_ids = {p["id"]: 0 for p in filtered_list}
            player_levels = {p["id"]: (p.get("last_level") or 9) for p in filtered_list}
            filtered_list = get_visible_players_batch(
                conn, filtered_list, viewing_org_id,
                holding_org_ids, player_levels,
                display_ctx["dist_by_level"], display_ctx["col_cats"],
                display_ctx["position_weights"],
                force_free_agent=True,
            )
        except Exception as e:
            log.warning("FA pool visibility failed, serving unfuzzed: %s", e)

    # Attach auction data
    auction_rows = conn.execute(
        select(
            auc.c.id.label("auction_id"),
            auc.c.player_id,
            auc.c.phase,
            auc.c.min_aav,
            auc.c.min_total_value,
            auc.c.min_years,
            auc.c.max_years,
            auc.c.phase_started_week,
        )
        .where(and_(
            auc.c.player_id.in_(player_ids),
            auc.c.phase.in_(["open", "listening", "finalize"]),
        ))
    ).mappings().all()
    auction_map = {int(r["player_id"]): dict(r) for r in auction_rows}

    # Offer counts per auction
    auction_ids = [r["auction_id"] for r in auction_rows]
    offer_counts = {}
    viewer_offers = {}
    if auction_ids:
        oc_rows = conn.execute(
            select(
                offers.c.auction_id,
                func.count().label("cnt"),
            )
            .where(and_(
                offers.c.auction_id.in_(auction_ids),
                offers.c.status == "active",
            ))
            .group_by(offers.c.auction_id)
        ).mappings().all()
        offer_counts = {int(r["auction_id"]): int(r["cnt"]) for r in oc_rows}

        if viewing_org_id:
            vo_rows = conn.execute(
                select(offers)
                .where(and_(
                    offers.c.auction_id.in_(auction_ids),
                    offers.c.org_id == viewing_org_id,
                ))
            ).mappings().all()
            from services.player_demands import effective_offer_value, offer_value_settings
            vo_premium = offer_value_settings(conn)["bonus_value_premium"]
            for r in vo_rows:
                viewer_offers[int(r["auction_id"])] = {
                    "offer_id": int(r["id"]),
                    "years": int(r["years"]),
                    "bonus": float(r["bonus"]),
                    "total_value": float(r["total_value"]),
                    "aav": float(r["aav"]),
                    "status": r["status"],
                    "salaries": _salary_list(r["salaries_json"]),
                    "level_id": int(r["level_id"]),
                    "offer_value": float(effective_offer_value(
                        Decimal(str(r["total_value"])) - Decimal(str(r["bonus"] or 0)),
                        r["bonus"] or 0, vo_premium)),
                }

    # Attach demand summaries
    demand_rows = conn.execute(
        select(demands_tbl)
        .where(and_(
            demands_tbl.c.player_id.in_(player_ids),
            demands_tbl.c.league_year_id == league_year_id,
            demands_tbl.c.demand_type == "fa",
        ))
    ).mappings().all()
    demand_map = {int(r["player_id"]): r for r in demand_rows}

    # Batch-load service time for fa_type derivation
    st_tbl = Table("player_service_time", MetaData(), autoload_with=conn.engine)
    st_rows = conn.execute(
        select(st_tbl.c.player_id, st_tbl.c.mlb_service_years)
        .where(st_tbl.c.player_id.in_(player_ids))
    ).mappings().all()
    service_time_map = {int(r["player_id"]): int(r["mlb_service_years"]) for r in st_rows}

    # Attach scouting visibility
    scouting_map = {}
    if viewing_org_id:
        try:
            from services.attribute_visibility import _load_scouting_actions_batch
            actions = _load_scouting_actions_batch(conn, viewing_org_id, player_ids)
            for pid, acts in actions.items():
                act_types = set(acts) if isinstance(acts, (list, set)) else set()
                scouting_map[pid] = {
                    "unlocked": sorted(act_types),
                    "attrs_precise": "pro_attrs_precise" in act_types,
                    "pots_precise": "pro_potential_precise" in act_types,
                    "available_actions": _available_pro_actions(act_types),
                }
        except Exception as e:
            log.warning("Scouting visibility load failed: %s", e)

    # Assemble response
    result_players = []
    from services.player_demands import offer_value_settings
    pool_rules = offer_value_settings(conn)
    for p in filtered_list:
        pid = p["id"]
        svc = service_time_map.get(pid, 0)
        last_lvl = p.get("last_level") or 9

        # Derive fa_type
        from services.waivers import _derive_fa_type
        p["fa_type"] = _derive_fa_type(last_lvl, svc)
        p["listed_position"] = lp_map.get(pid)

        auc_data = auction_map.get(pid)
        auction_info = None
        if auc_data:
            aid = int(auc_data["auction_id"])
            auction_info = {
                "auction_id": aid,
                "phase": auc_data["phase"],
                "min_aav": float(auc_data["min_aav"]),
                "min_total_value": float(auc_data["min_total_value"]),
                "min_years": int(auc_data["min_years"]),
                "max_years": int(auc_data["max_years"]),
                "phase_started_week": int(auc_data["phase_started_week"]),
                "offer_count": offer_counts.get(aid, 0),
                "my_offer": viewer_offers.get(aid),
            }

        demand_row = demand_map.get(pid)
        demand_info = None
        if demand_row:
            demand_info = {
                # an auction's ask can fall round by round: it is the live value
                "min_aav": (str(auc_data["min_aav"]) if auc_data else
                            (str(demand_row["min_aav"]) if demand_row["min_aav"] else None)),
                "min_years": int(demand_row["min_years"]) if demand_row["min_years"] else None,
                "max_years": int(demand_row["max_years"]) if demand_row["max_years"] else None,
                "war": float(demand_row["war_snapshot"]),
            }
        elif p["fa_type"] != "mlb_fa":
            # Backfill demand for non-MLB-FA players missing demand records
            try:
                from services.waivers import _insert_tier_demand
                _insert_tier_demand(conn, pid, league_year_id, last_lvl, svc)
                min_aav = "40000" if last_lvl < 9 else "800000"
                demand_info = {
                    "min_aav": min_aav,
                    "min_years": 1,
                    "max_years": 1,
                    "war": 0.0,
                }
            except Exception as e:
                log.warning("Demand backfill failed for player %d: %s", pid, e)

        if demand_info is not None:
            demand_info["bonus_value_premium"] = float(pool_rules["bonus_value_premium"])
            demand_info["veteran_min_salary"] = (float(pool_rules["veteran_min_salary"])
                                                 if svc >= pool_rules["veteran_service_years"] else None)
        p["auction"] = auction_info
        p["demand"] = demand_info
        p["scouting"] = scouting_map.get(pid, {
            "unlocked": [],
            "attrs_precise": False,
            "pots_precise": False,
            "available_actions": ["pro_attrs_precise", "pro_potential_precise"],
        })
        result_players.append(p)

    pages = (total + per_page - 1) // per_page if total else 0
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "players": result_players,
    }


def _available_pro_actions(unlocked: set) -> List[str]:
    """Return scouting actions available for a pro-level free agent."""
    available = []
    if "pro_attrs_precise" not in unlocked:
        available.append("pro_attrs_precise")
    if "pro_potential_precise" not in unlocked:
        available.append("pro_potential_precise")
    return available


# ── Player detail (full profile) ────────────────────────────────────

def get_free_agent_detail(
    conn,
    player_id: int,
    viewing_org_id: int,
    league_year_id: int,
) -> Optional[Dict[str, Any]]:
    """
    Full profile for a free agent — combines scouted attributes,
    contract history, demand data, auction status, and stats summary.
    """
    t = _t(conn)
    players = t["players"]
    contracts = t["contracts"]
    details_tbl = Table("contractDetails", MetaData(), autoload_with=conn.engine)
    shares = Table("contractTeamShare", MetaData(), autoload_with=conn.engine)
    orgs = t["organizations"]
    demands_tbl = t["demands"]

    # Load player
    player = conn.execute(
        select(players).where(players.c.id == player_id)
    ).first()
    if not player:
        return None

    pm = dict(player._mapping)

    # Build structured display using shared service
    from services.player_display import load_display_context, build_player_display
    display_ctx = load_display_context(conn)
    pm["current_level"] = pm.get("current_level") or 9  # FA players — use MLB scale
    player_display = build_player_display(pm, display_ctx)

    bio = player_display["bio"]
    ratings = player_display["ratings"]
    potentials = player_display["potentials"]

    # Apply fog-of-war via visibility system
    scouting_info = {"unlocked": [], "attrs_precise": False, "pots_precise": False,
                     "available_actions": ["pro_attrs_precise", "pro_potential_precise"]}
    try:
        from services.attribute_visibility import get_visible_players_batch
        holding_org_ids = {player_id: 0}
        player_levels = {player_id: 9}
        visible = get_visible_players_batch(
            conn, [player_display], viewing_org_id,
            holding_org_ids, player_levels,
            display_ctx["dist_by_level"], display_ctx["col_cats"],
            display_ctx["position_weights"],
            force_free_agent=True,
        )
        if visible:
            player_display = visible[0]
            ratings = player_display["ratings"]
            potentials = player_display["potentials"]

        from services.attribute_visibility import _load_scouting_actions_batch
        actions = _load_scouting_actions_batch(conn, viewing_org_id, [player_id])
        act_types = set(actions.get(player_id, []))
        scouting_info = {
            "unlocked": sorted(act_types),
            "attrs_precise": "pro_attrs_precise" in act_types,
            "pots_precise": "pro_potential_precise" in act_types,
            "available_actions": _available_pro_actions(act_types),
        }
    except Exception as e:
        log.warning("Scouting visibility failed for player %d: %s", player_id, e)

    # Contract history
    history_rows = conn.execute(sa_text("""
        SELECT c.id, c.years, c.leagueYearSigned, c.isExtension, c.isBuyout,
               c.bonus, cd.salary, o.org_abbrev
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = 1
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
        JOIN organizations o ON o.id = c.signingOrg
        WHERE c.playerID = :pid
        ORDER BY c.leagueYearSigned DESC
    """), {"pid": player_id}).mappings().all()

    contract_history = [
        {
            "org": r["org_abbrev"],
            "years": int(r["years"]),
            "salary": float(r["salary"]),
            "bonus": float(r["bonus"]),
            "signed_year": int(r["leagueYearSigned"]),
            "is_extension": bool(r["isExtension"]),
            "is_buyout": bool(r["isBuyout"]),
        }
        for r in history_rows
    ]

    # Demand data
    demand_info = None
    try:
        from services.player_demands import get_player_demand, compute_fa_demand
        demand = get_player_demand(conn, player_id, league_year_id, "fa")
        if not demand:
            demand = compute_fa_demand(conn, player_id, league_year_id)
        if demand:
            from services.player_demands import offer_rules_for
            demand_info = {
                "min_aav": demand.get("min_aav"),
                "min_years": demand.get("min_years"),
                "max_years": demand.get("max_years"),
                "war": demand.get("war"),
                **offer_rules_for(conn, player_id, 9),
            }
    except Exception as e:
        log.warning("Demand computation failed for player %d: %s", player_id, e)

    # Auction status
    auction_info = None
    try:
        auc_row = conn.execute(
            select(t["auction"])
            .where(and_(
                t["auction"].c.player_id == player_id,
                # an auction carried over from last season is still his auction
                t["auction"].c.phase.in_(["open", "listening", "finalize"]),
            ))
        ).first()
        if auc_row:
            auction_info = get_auction_detail(conn, int(auc_row._mapping["id"]), viewing_org_id)
    except Exception as e:
        log.warning("Auction lookup failed for player %d: %s", player_id, e)

    # Stats summary (last season)
    stats_summary = {"batting": None, "pitching": None}
    try:
        bat = conn.execute(sa_text("""
            SELECT at_bats, hits, doubles_hit, triples, home_runs,
                   walks, strikeouts, runs, stolen_bases, caught_stealing
            FROM player_batting_stats
            WHERE player_id = :pid AND league_year_id = :ly
            LIMIT 1
        """), {"pid": player_id, "ly": league_year_id}).mappings().first()
        if bat and bat["at_bats"] and int(bat["at_bats"]) > 0:
            ab = int(bat["at_bats"])
            h = int(bat["hits"])
            stats_summary["batting"] = {
                "avg": f".{round(h * 1000 / ab):03d}" if ab > 0 else ".000",
                "hr": int(bat["home_runs"]),
                "rbi": 0,  # RBI not in batting stats table directly
                "ab": ab,
                "hits": h,
                "walks": int(bat["walks"]),
                "sb": int(bat["stolen_bases"]),
            }
        pit = conn.execute(sa_text("""
            SELECT innings_pitched_outs, earned_runs, wins, losses,
                   strikeouts, walks
            FROM player_pitching_stats
            WHERE player_id = :pid AND league_year_id = :ly
            LIMIT 1
        """), {"pid": player_id, "ly": league_year_id}).mappings().first()
        if pit and pit["innings_pitched_outs"] and int(pit["innings_pitched_outs"]) > 0:
            ipo = int(pit["innings_pitched_outs"])
            ip = ipo / 3.0
            er = int(pit["earned_runs"])
            stats_summary["pitching"] = {
                "era": round(er * 9.0 / ip, 2) if ip > 0 else 0.0,
                "ip": round(ip, 1),
                "wins": int(pit["wins"]),
                "losses": int(pit["losses"]),
                "strikeouts": int(pit["strikeouts"]),
            }
    except Exception as e:
        log.warning("Stats summary failed for player %d: %s", player_id, e)

    return {
        "id": player_id,
        "displayovr": player_display.get("displayovr"),
        "bio": bio,
        "ratings": ratings,
        "potentials": potentials,
        "contract_history": contract_history,
        "demand": demand_info,
        "auction": auction_info,
        "scouting": scouting_info,
        "stats_summary": stats_summary,
    }


# ── Rollback helpers ────────────────────────────────────────────────

def rollback_auction_offer(conn, details: dict) -> None:
    """Rollback an fa_offer transaction (delete the offer row)."""
    t = _t(conn)
    offers = t["offers"]
    offer_id = details.get("offer_id")
    if offer_id:
        conn.execute(offers.delete().where(offers.c.id == offer_id))


def rollback_auction_offer_update(conn, details: dict) -> None:
    """Rollback an fa_offer_update — restore old values."""
    t = _t(conn)
    offers = t["offers"]
    offer_id = details.get("offer_id")
    old = details.get("old", {})
    if offer_id and old:
        conn.execute(
            update(offers)
            .where(offers.c.id == offer_id)
            .values(
                years=old["years"],
                bonus=Decimal(str(old["bonus"])),
                total_value=Decimal(str(old["total_value"])),
                aav=Decimal(str(old["aav"])),
                salaries_json=json.dumps(old["salaries"]),
            )
        )


def rollback_auction_signing(conn, details: dict) -> None:
    """
    Rollback an fa_auction_sign:
    1. Reset auction to 'finalize'
    2. Restore all offers to 'active'
    3. The underlying signing rollback is handled separately by the caller
    """
    t = _t(conn)
    auc = t["auction"]
    offers = t["offers"]
    auction_id = details.get("auction_id")

    if auction_id:
        conn.execute(
            update(auc)
            .where(auc.c.id == auction_id)
            .values(phase="finalize", winning_offer_id=None)
        )
        conn.execute(
            update(offers)
            .where(and_(
                offers.c.auction_id == auction_id,
                offers.c.status.in_(["won", "lost"]),
            ))
            .values(status="active")
        )
