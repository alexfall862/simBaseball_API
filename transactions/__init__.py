# transactions/__init__.py
"""
Transaction system blueprint — trades, roster moves, signings, extensions.
All endpoints under /transactions/.
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from db import get_engine
from services.transactions import (
    promote_player,
    demote_player,
    place_on_ir,
    activate_from_ir,
    apply_redshirt,
    release_player,
    buyout_player,
    get_free_agents,
    sign_free_agent,
    extend_contract,
    execute_trade,
    create_trade_proposal,
    get_trade_proposals,
    get_trade_proposal,
    accept_trade_proposal,
    reject_trade_proposal,
    cancel_trade_proposal,
    admin_reject_trade,
    admin_approve_trade,
    get_transaction_log,
    get_org_roster,
    get_roster_status,
    rollback_transaction,
    _get_signing_budget,
)
from services.contract_ops import (
    get_player_contract_status,
    get_org_contract_overview,
    get_payroll_projection,
    process_end_of_season,
)

transactions_bp = Blueprint("transactions", __name__)


@transactions_bp.after_request
def _reconcile_jerseys_after_move(response):
    """
    After any successful roster-changing request, give a jersey number to
    every player whose roster changed (services.jersey_numbers). Runs in its
    own transaction and can never fail the request that triggered it.
    """
    if request.method in ("POST", "PUT") and 200 <= response.status_code < 300:
        try:
            from sqlalchemy import text as sa_text
            from services.jersey_numbers import reconcile_safely

            body = request.get_json(silent=True) or {}
            org_ids = set()
            for key in ("org_id", "org_a_id", "org_b_id",
                        "proposing_org_id", "receiving_org_id"):
                try:
                    if body.get(key) is not None:
                        org_ids.add(int(body[key]))
                except (TypeError, ValueError):
                    pass
            with get_engine().begin() as conn:
                # Promote / demote and similar name only the contract.
                if not org_ids and body.get("contract_id") is not None:
                    try:
                        for (oid,) in conn.execute(sa_text("""
                            SELECT DISTINCT s.orgID
                            FROM contracts c
                            JOIN contractDetails d
                              ON d.contractID = c.id AND d.year = c.current_year
                            JOIN contractTeamShare s
                              ON s.contractDetailsID = d.id AND s.isHolder = 1
                            WHERE c.id = :cid
                        """), {"cid": int(body["contract_id"])}):
                            org_ids.add(int(oid))
                    except (TypeError, ValueError):
                        pass
                # The organisations involved when known (a few ms); otherwise
                # the whole league (trade proposals accepted by id, etc.).
                reconcile_safely(conn, org_ids or None)
        except Exception:
            pass
    return response


def _json_serial(obj):
    """JSON serializer for objects not handled by default."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Type {type(obj)} not serializable")


def _require_json(*keys):
    """Extract required keys from JSON body, raise 400 if missing."""
    body = request.get_json(silent=True) or {}
    missing = [k for k in keys if k not in body]
    if missing:
        return None, (
            jsonify(error="missing_fields", fields=missing),
            400,
        )
    return body, None


def _league_year_id_from_body(body):
    """Get league_year_id from body, with fallback to query param."""
    return body.get("league_year_id") or request.args.get("league_year_id", type=int)


# -----------------------------------------------------------------------
# Jersey numbers
# -----------------------------------------------------------------------

@transactions_bp.post("/transactions/jersey")
def api_set_jersey():
    """
    An organisation chooses the number one of its players wears.
    Body: player_id, org_id, jersey_number ("0", "00" or 1-99).
    """
    body, err = _require_json("player_id", "org_id", "jersey_number")
    if err:
        return err
    try:
        from services.jersey_numbers import set_jersey_number
        engine = get_engine()
        with engine.begin() as conn:
            result = set_jersey_number(
                conn,
                player_id=int(body["player_id"]),
                org_id=int(body["org_id"]),
                number=body["jersey_number"],
            )
        return jsonify(result), 200
    except (ValueError, TypeError) as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Core Roster Moves
# -----------------------------------------------------------------------

@transactions_bp.post("/transactions/promote")
def api_promote():
    body, err = _require_json("contract_id", "target_level_id")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = promote_player(
                conn,
                contract_id=int(body["contract_id"]),
                target_level_id=int(body["target_level_id"]),
                league_year_id=int(lyid),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/demote")
def api_demote():
    body, err = _require_json("contract_id", "target_level_id")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = demote_player(
                conn,
                contract_id=int(body["contract_id"]),
                target_level_id=int(body["target_level_id"]),
                league_year_id=int(lyid),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/ir/place")
def api_ir_place():
    body, err = _require_json("contract_id")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = place_on_ir(
                conn,
                contract_id=int(body["contract_id"]),
                league_year_id=int(lyid),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/ir/activate")
def api_ir_activate():
    body, err = _require_json("contract_id")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = activate_from_ir(
                conn,
                contract_id=int(body["contract_id"]),
                league_year_id=int(lyid),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/redshirt")
def api_redshirt():
    body, err = _require_json("contract_id")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = apply_redshirt(
                conn,
                contract_id=int(body["contract_id"]),
                league_year_id=int(lyid),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Release & Buyout
# -----------------------------------------------------------------------

@transactions_bp.post("/transactions/release")
def api_release():
    body, err = _require_json("contract_id", "org_id")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = release_player(
                conn,
                contract_id=int(body["contract_id"]),
                org_id=int(body["org_id"]),
                league_year_id=int(lyid),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/buyout")
def api_buyout():
    body, err = _require_json("contract_id", "org_id", "buyout_amount")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    gwid = body.get("game_week_id") or request.args.get("game_week_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            # The offseason has no game week (buyout_player books the buyout
            # without one); in season the week is still required.
            from services.league_calendar import is_offseason
            if not gwid and not is_offseason(conn):
                return jsonify(error="missing_fields", fields=["game_week_id"]), 400
            result = buyout_player(
                conn,
                contract_id=int(body["contract_id"]),
                org_id=int(body["org_id"]),
                buyout_amount=Decimal(str(body["buyout_amount"])),
                league_year_id=int(lyid),
                game_week_id=int(gwid) if gwid else None,
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except (ValueError, InvalidOperation) as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Free Agents & Signing
# -----------------------------------------------------------------------

@transactions_bp.get("/transactions/free-agents")
def api_free_agents():
    try:
        engine = get_engine()
        with engine.connect() as conn:
            agents = get_free_agents(conn)
        return jsonify(agents), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/signing-budget/<int:org_id>")
def api_signing_budget(org_id: int):
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.connect() as conn:
            budget = _get_signing_budget(conn, org_id, lyid)
        return jsonify({"org_id": org_id, "available_budget": float(budget)}), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/sign")
def api_sign():
    body, err = _require_json("player_id", "org_id", "years", "salaries", "bonus")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    gwid = body.get("game_week_id") or request.args.get("game_week_id", type=int)
    level_id = body.get("level_id")
    if not lyid or not gwid or not level_id:
        return jsonify(error="missing_fields",
                       fields=["league_year_id", "game_week_id", "level_id"]), 400
    try:
        salaries = [Decimal(str(s)) for s in body["salaries"]]
        engine = get_engine()
        with engine.begin() as conn:
            result = sign_free_agent(
                conn,
                player_id=int(body["player_id"]),
                org_id=int(body["org_id"]),
                years=int(body["years"]),
                salaries=salaries,
                bonus=Decimal(str(body["bonus"])),
                level_id=int(level_id),
                league_year_id=int(lyid),
                game_week_id=int(gwid),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except (ValueError, InvalidOperation) as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Contract Extension
# -----------------------------------------------------------------------

@transactions_bp.post("/transactions/extend")
def api_extend():
    """Extend an FA-eligible MLB player's final-season contract (any time of
    year). ``game_week_id`` is optional: it defaults to the current week and
    is ignored in the offseason."""
    body, err = _require_json("contract_id", "org_id", "years", "salaries", "bonus")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    gwid = body.get("game_week_id") or request.args.get("game_week_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        salaries = [Decimal(str(s)) for s in body["salaries"]]
        engine = get_engine()
        with engine.begin() as conn:
            if not gwid:
                from sqlalchemy import text as sa_text
                gwid = conn.execute(sa_text("SELECT week_id FROM timestamp_state WHERE id = 1")).scalar()
            result = extend_contract(
                conn,
                contract_id=int(body["contract_id"]),
                org_id=int(body["org_id"]),
                years=int(body["years"]),
                salaries=salaries,
                bonus=Decimal(str(body["bonus"])),
                league_year_id=int(lyid),
                game_week_id=int(gwid) if gwid else None,
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except (ValueError, InvalidOperation) as e:
        return jsonify(error="validation", code=getattr(e, "code", None), message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Contract shares — who pays what of a contract
# -----------------------------------------------------------------------

@transactions_bp.get("/transactions/contract-shares/audit")
def api_contract_shares_audit():
    """Live contract years whose shares do not add up. Empty when all is well."""
    from services.transactions import audit_contract_shares
    try:
        with get_engine().connect() as conn:
            return jsonify(audit_contract_shares(
                conn, limit=min(request.args.get("limit", 200, type=int), 1000))), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/contract-shares/<int:player_id>")
def api_contract_shares(player_id: int):
    """Every club's share of a player's live contracts, year by year."""
    from services.transactions import contract_share_report
    try:
        with get_engine().connect() as conn:
            return jsonify(contract_share_report(conn, player_id)), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Trade — who may act
# -----------------------------------------------------------------------

def _is_offseason(conn) -> bool:
    from services.league_calendar import is_offseason
    return is_offseason(conn)


def _club_denied(org_id):
    """None when the request may act for ``org_id`` (club token, as free
    agency offers are checked), else the response to return."""
    from services.org_auth import check_org_request
    return check_org_request(org_id)


def _party_denied(proposal_id: int, roles):
    """None when the request comes from one of the proposal's clubs in
    ``roles`` (or an admin), else the response to return. With the club
    token switched off every request passes, as elsewhere."""
    from services.transactions import trade_parties
    try:
        with get_engine().connect() as conn:
            parties = trade_parties(conn, proposal_id)
    except ValueError as e:
        return jsonify(error="not_found", message=str(e)), 404
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500
    denied = None
    for role in roles:
        denied = _club_denied(parties[role])
        if denied is None:
            return None
    return denied


# -----------------------------------------------------------------------
# Trade — Admin Direct Execute
# -----------------------------------------------------------------------

@transactions_bp.post("/transactions/trade/execute")
def api_trade_execute():
    body, err = _require_json("org_a_id", "org_b_id")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    gwid = body.get("game_week_id") or request.args.get("game_week_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        trade_details = {
            "org_a_id": int(body["org_a_id"]),
            "org_b_id": int(body["org_b_id"]),
            "players_to_b": body.get("players_to_b", []),
            "players_to_a": body.get("players_to_a", []),
            "salary_retention": body.get("salary_retention", {}),
            "cash_a_to_b": body.get("cash_a_to_b", 0),
        }
        engine = get_engine()
        with engine.begin() as conn:
            if not gwid and not _is_offseason(conn):
                return jsonify(error="missing_fields", fields=["game_week_id"]), 400
            result = execute_trade(
                conn, trade_details,
                league_year_id=int(lyid),
                game_week_id=int(gwid) if gwid else None,
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Trade — Proposal Workflow
# -----------------------------------------------------------------------

@transactions_bp.post("/transactions/trade/propose")
def api_trade_propose():
    body, err = _require_json("proposing_org_id", "receiving_org_id", "proposal")
    if err:
        return err
    lyid = _league_year_id_from_body(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    if not isinstance(body["proposal"], dict):
        return jsonify(error="validation", message="proposal must be an object"), 400
    denied = _club_denied(body["proposing_org_id"])
    if denied:
        return denied
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = create_trade_proposal(
                conn,
                proposing_org_id=int(body["proposing_org_id"]),
                receiving_org_id=int(body["receiving_org_id"]),
                league_year_id=int(lyid),
                proposal=body["proposal"],
            )
        return jsonify(result), 201
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/trade/proposals")
def api_trade_proposals_list():
    org_id = request.args.get("org_id", type=int)
    status = request.args.get("status")
    limit = request.args.get("limit", 50, type=int)
    offset = request.args.get("offset", 0, type=int)
    try:
        engine = get_engine()
        with engine.connect() as conn:
            result = get_trade_proposals(
                conn, org_id=org_id, status=status,
                limit=min(limit, 200), offset=offset,
            )
        return jsonify(result), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/trade/proposals/<int:proposal_id>")
def api_trade_proposal_detail(proposal_id: int):
    try:
        engine = get_engine()
        with engine.connect() as conn:
            proposal = get_trade_proposal(conn, proposal_id)
        return jsonify(proposal), 200
    except ValueError as e:
        return jsonify(error="not_found", message=str(e)), 404
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.put("/transactions/trade/proposals/<int:proposal_id>/accept")
def api_trade_accept(proposal_id: int):
    body = request.get_json(silent=True) or {}
    denied = _party_denied(proposal_id, ("receiving_org_id",))
    if denied:
        return denied
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = accept_trade_proposal(conn, proposal_id, note=body.get("note"))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.put("/transactions/trade/proposals/<int:proposal_id>/reject")
def api_trade_reject(proposal_id: int):
    body = request.get_json(silent=True) or {}
    denied = _party_denied(proposal_id, ("receiving_org_id",))
    if denied:
        return denied
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = reject_trade_proposal(conn, proposal_id, note=body.get("note"))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.put("/transactions/trade/proposals/<int:proposal_id>/admin-approve")
def api_trade_admin_approve(proposal_id: int):
    body = request.get_json(silent=True) or {}
    lyid = _league_year_id_from_body(body)
    gwid = body.get("game_week_id") or request.args.get("game_week_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            # The offseason has no game week; in season one is still required.
            if not gwid and not _is_offseason(conn):
                return jsonify(error="missing_fields", fields=["game_week_id"]), 400
            result = admin_approve_trade(
                conn, proposal_id,
                league_year_id=int(lyid),
                game_week_id=int(gwid) if gwid else None,
                note=body.get("note"),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.put("/transactions/trade/proposals/<int:proposal_id>/admin-reject")
def api_trade_admin_reject(proposal_id: int):
    body = request.get_json(silent=True) or {}
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = admin_reject_trade(conn, proposal_id, note=body.get("note"))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.put("/transactions/trade/proposals/<int:proposal_id>/cancel")
def api_trade_cancel(proposal_id: int):
    # Either club may call a trade off until the commissioner has acted.
    denied = _party_denied(proposal_id, ("proposing_org_id", "receiving_org_id"))
    if denied:
        return denied
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = cancel_trade_proposal(conn, proposal_id)
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Transaction Log & Roster Status
# -----------------------------------------------------------------------

@transactions_bp.get("/transactions/log")
def api_transaction_log():
    org_id = request.args.get("org_id", type=int)
    tx_type = request.args.get("type")
    lyid = request.args.get("league_year_id", type=int)
    tx_id = request.args.get("tx_id", type=int)
    player_id = request.args.get("player_id", type=int)
    limit = request.args.get("limit", 100, type=int)
    try:
        engine = get_engine()
        with engine.connect() as conn:
            log = get_transaction_log(
                conn, org_id=org_id, transaction_type=tx_type,
                league_year_id=lyid, tx_id=tx_id, player_id=player_id,
                limit=limit,
            )
        return jsonify(log), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/roster/<int:org_id>")
def api_org_roster(org_id: int):
    try:
        engine = get_engine()
        with engine.connect() as conn:
            roster = get_org_roster(conn, org_id)
        return jsonify(roster), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/roster-status/<int:org_id>")
def api_roster_status(org_id: int):
    try:
        engine = get_engine()
        with engine.connect() as conn:
            status = get_roster_status(conn, org_id)
        return jsonify(status), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Rollback
# -----------------------------------------------------------------------

@transactions_bp.post("/transactions/rollback")
def api_rollback():
    body, err = _require_json("transaction_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = rollback_transaction(
                conn,
                transaction_id=int(body["transaction_id"]),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Transaction Log Cleanup
# -----------------------------------------------------------------------

@transactions_bp.delete("/transactions/log/<int:tx_id>")
def api_delete_log_entry(tx_id: int):
    """Delete a single transaction log entry by ID."""
    try:
        engine = get_engine()
        with engine.begin() as conn:
            from sqlalchemy import text as sa_text
            result = conn.execute(
                sa_text("DELETE FROM transaction_log WHERE id = :tid"),
                {"tid": tx_id},
            )
            if result.rowcount == 0:
                return jsonify(error="not_found",
                               message=f"Transaction {tx_id} not found"), 404
        return jsonify(ok=True, deleted_id=tx_id), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/log/bulk-delete")
def api_bulk_delete_log():
    """
    Bulk-delete transaction log entries by category and/or league_year.

    Body: {
        "league_year_id": int (required),
        "types": ["promote", "demote", ...]  (required, non-empty list)
    }

    Protected types that cannot be bulk-deleted: trade, signing, extension,
    buyout, fa_auction_sign. These must be deleted individually if needed.
    """
    body, err = _require_json("league_year_id", "types")
    if err:
        return err

    league_year_id = int(body["league_year_id"])
    types = body["types"]
    if not isinstance(types, list) or not types:
        return jsonify(error="validation",
                       message="types must be a non-empty list"), 400

    # Protect high-value transaction types from accidental bulk wipe
    PROTECTED_TYPES = {"trade", "signing", "extension", "buyout",
                       "fa_auction_sign"}
    requested_protected = set(types) & PROTECTED_TYPES
    if requested_protected and not body.get("confirm_protected"):
        return jsonify(
            error="confirmation_required",
            message=f"Types {sorted(requested_protected)} are protected. "
                    f"Set confirm_protected=true to include them.",
            protected_types=sorted(requested_protected),
        ), 400

    try:
        engine = get_engine()
        with engine.begin() as conn:
            from sqlalchemy import text as sa_text
            result = conn.execute(
                sa_text(
                    "DELETE FROM transaction_log "
                    "WHERE league_year_id = :lyid "
                    "AND transaction_type IN :types"
                ),
                {"lyid": league_year_id, "types": tuple(types)},
            )
        return jsonify(ok=True, deleted_count=result.rowcount,
                       types=types, league_year_id=league_year_id), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Contract Status & End-of-Season
# -----------------------------------------------------------------------

@transactions_bp.get("/transactions/contract-status/<int:player_id>")
def api_contract_status(player_id: int):
    """Return enriched contract + service-time info for one player."""
    try:
        engine = get_engine()
        with engine.connect() as conn:
            status = get_player_contract_status(conn, player_id)
        if status is None:
            return jsonify(error="not_found", message="No active contract found"), 404
        return jsonify(status), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/contract-overview/<int:org_id>")
def api_contract_overview(org_id: int):
    """Return contract status for all active players held by an org.
    Optional: ?league_year_id=X to include demand summaries."""
    try:
        league_year_id = request.args.get("league_year_id", type=int)
        engine = get_engine()
        with engine.connect() as conn:
            overview = get_org_contract_overview(conn, org_id, league_year_id)
        return jsonify(overview), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/payroll-projection/<int:org_id>")
def api_payroll_projection(org_id: int):
    """Return multi-year salary projection for an org."""
    try:
        engine = get_engine()
        with engine.connect() as conn:
            projection = get_payroll_projection(conn, org_id)
        return jsonify(projection), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/end-of-season")
def api_end_of_season():
    """
    Removed: this ran process_end_of_season() without the one-shot
    league_years.season_ended_at guard, so a second call re-advanced and
    re-renewed every contract. Use POST /api/v1/games/end-season.
    """
    return jsonify(
        error="gone",
        message="Use POST /api/v1/games/end-season (one-shot, guarded).",
    ), 410


# -----------------------------------------------------------------------
# Waiver Wire
# -----------------------------------------------------------------------

@transactions_bp.get("/transactions/waivers")
def api_waiver_wire():
    """
    GET /transactions/waivers?league_year_id=X&org_id=Y
    List active waiver wire entries. org_id optional (shows my_bid flag).
    """
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    org_id = request.args.get("org_id", type=int)
    try:
        engine = get_engine()
        from services.waivers import get_waiver_wire
        with engine.connect() as conn:
            waivers = get_waiver_wire(conn, league_year_id, org_id=org_id)
        return jsonify(ok=True, waivers=waivers, count=len(waivers)), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/waivers/<int:waiver_id>")
def api_waiver_detail(waiver_id):
    """
    GET /transactions/waivers/<id>?org_id=X
    Single waiver entry with detail. org_id optional (shows my_bid flag).
    """
    org_id = request.args.get("org_id", type=int)
    try:
        engine = get_engine()
        from services.waivers import get_waiver_detail
        with engine.connect() as conn:
            detail = get_waiver_detail(conn, waiver_id, org_id=org_id)
        if not detail:
            return jsonify(error="not_found", message="Waiver not found"), 404
        return jsonify(ok=True, **detail), 200
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.post("/transactions/waivers/<int:waiver_id>/claim")
def api_waiver_claim(waiver_id):
    """
    POST /transactions/waivers/<id>/claim  {org_id: int}
    Place a waiver claim.
    """
    body, err = _require_json("org_id")
    if err:
        return err
    try:
        engine = get_engine()
        from services.waivers import submit_waiver_claim
        with engine.begin() as conn:
            result = submit_waiver_claim(conn, waiver_id, int(body["org_id"]))
        return jsonify(ok=True, **result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.delete("/transactions/waivers/<int:waiver_id>/claim")
def api_waiver_withdraw(waiver_id):
    """
    DELETE /transactions/waivers/<id>/claim  {org_id: int}
    Withdraw a waiver claim.
    """
    body, err = _require_json("org_id")
    if err:
        return err
    try:
        engine = get_engine()
        from services.waivers import withdraw_waiver_claim
        with engine.begin() as conn:
            result = withdraw_waiver_claim(conn, waiver_id, int(body["org_id"]))
        return jsonify(ok=True, **result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# -----------------------------------------------------------------------
# Organization movement and the trade block (services/roster_rules.py)
# -----------------------------------------------------------------------

def _rules_call(build, *, write=False):
    """Run a roster-rules call: 400 for a refused request, 500 for a database error."""
    try:
        engine = get_engine()
        with (engine.begin() if write else engine.connect()) as conn:
            return jsonify(build(conn)), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        current_app.logger.exception("roster rules: database error")
        return jsonify(error="db_error", message="Database error"), 500


@transactions_bp.get("/transactions/movement/<int:org_id>")
def api_movement(org_id: int):
    """
    Every player a club holds from the unassigned level to MLB, as its own
    scouts see him, with roster counts against the limits, injuries,
    injured-list terms, the trade block and any forced moves to put right.

    Query params: league_year_id (required)
    """
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    denied = _club_denied(org_id)
    if denied:
        return denied
    from services import roster_rules
    # Read-only, but it tidies forced moves that no longer apply.
    return _rules_call(lambda conn: roster_rules.movement_view(conn, org_id, lyid), write=True)


@transactions_bp.post("/transactions/movement/forced/<int:move_id>/resolve")
def api_resolve_forced(move_id: int):
    """A club acknowledges a move made to bring it inside its roster limits.
    Body: org_id, resolved_by (optional)."""
    body, err = _require_json("org_id")
    if err:
        return err
    denied = _club_denied(body["org_id"])
    if denied:
        return denied
    from services import roster_rules
    return _rules_call(lambda conn: {"resolved": roster_rules.resolve_forced(
        conn, int(body["org_id"]), move_id, body.get("resolved_by"))}, write=True)


@transactions_bp.get("/trade-block")
def api_trade_block():
    """The league's trade block and what each club is looking for. Ratings
    are the viewer's own scouts'. Query params: viewing_org_id (required)."""
    viewing_org_id = request.args.get("viewing_org_id", type=int)
    if not viewing_org_id:
        return jsonify(error="missing_fields", fields=["viewing_org_id"]), 400
    from services import roster_rules
    # Read-only, but it drops listings of players a club no longer holds.
    return _rules_call(lambda conn: roster_rules.block_view(conn, viewing_org_id), write=True)


@transactions_bp.post("/trade-block")
def api_trade_block_add():
    """Put a player on the block, or change his note.
    Body: org_id, player_id, note (optional), created_by (optional)."""
    body, err = _require_json("org_id", "player_id")
    if err:
        return err
    denied = _club_denied(body["org_id"])
    if denied:
        return denied
    from services import roster_rules
    return _rules_call(lambda conn: roster_rules.block_add(
        conn, int(body["org_id"]), int(body["player_id"]), body.get("note"),
        body.get("created_by")), write=True)


@transactions_bp.delete("/trade-block/<int:org_id>/<int:player_id>")
def api_trade_block_remove(org_id: int, player_id: int):
    """Take a player off the block."""
    denied = _club_denied(org_id)
    if denied:
        return denied
    from services import roster_rules
    return _rules_call(lambda conn: {"removed": roster_rules.block_remove(conn, org_id, player_id),
                                     "org_id": org_id, "player_id": player_id}, write=True)


@transactions_bp.put("/trade-block/needs")
def api_trade_block_needs():
    """Say what a club is looking for.
    Body: org_id, positions (list), note (optional), updated_by (optional)."""
    body, err = _require_json("org_id", "positions")
    if err:
        return err
    denied = _club_denied(body["org_id"])
    if denied:
        return denied
    from services import roster_rules
    return _rules_call(lambda conn: roster_rules.set_needs(
        conn, int(body["org_id"]), body["positions"], body.get("note"),
        body.get("updated_by")), write=True)
