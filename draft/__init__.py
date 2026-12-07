# draft/__init__.py
"""
Draft system blueprint — pick selection, signing, trading, admin controls.
All public endpoints under /draft/, admin endpoints under /draft/admin/.
"""

from datetime import datetime
from decimal import Decimal

from flask import Blueprint, jsonify, request, session
from sqlalchemy.exc import SQLAlchemyError

from db import get_engine
from services.draft import (
    initialize_draft,
    start_draft,
    pause_draft,
    resume_draft,
    advance_to_signing,
    complete_draft,
    make_pick,
    auto_pick,
    check_timer_expiry,
    sign_pick,
    pass_on_pick,
    trade_draft_pick,
    get_draft_state,
    get_draft_board,
    get_eligible_players,
    get_org_picks,
    admin_set_pick,
    admin_remove_pick,
    admin_reset_timer,
    export_draft,
    set_round_modes,
    get_round_modes,
    set_team_prefs,
    get_team_prefs,
    execute_auto_rounds,
    create_draft_trade_proposal,
    list_draft_trade_proposals,
    accept_draft_trade_proposal,
    reject_draft_trade_proposal,
)

draft_bp = Blueprint("draft", __name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _json_serial(obj):
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Type {type(obj)} not serializable")


def _require_json(*keys):
    body = request.get_json(silent=True) or {}
    missing = [k for k in keys if k not in body]
    if missing:
        return None, (jsonify(error="missing_fields", fields=missing), 400)
    return body, None


def _require_admin():
    if session.get("admin") is True:
        return None
    return jsonify(error="unauthorized"), 401


def _lyid_from(body=None):
    """Get league_year_id from body or query params."""
    if body and "league_year_id" in body:
        return int(body["league_year_id"])
    return request.args.get("league_year_id", type=int)


def _check_expiry_if_active(conn, lyid):
    """Lazy timer enforcement — auto-pick expired picks before processing."""
    try:
        check_timer_expiry(conn, lyid)
    except (ValueError, SQLAlchemyError):
        pass


# ---------------------------------------------------------------------------
# Public Endpoints
# ---------------------------------------------------------------------------

@draft_bp.get("/draft/state")
def api_draft_state():
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            _check_expiry_if_active(conn, lyid)
            result = get_draft_state(conn, lyid)
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/board")
def api_draft_board():
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            _check_expiry_if_active(conn, lyid)
            result = get_draft_board(conn, lyid)
        return jsonify(picks=result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/eligible")
def api_draft_eligible():
    lyid = request.args.get("league_year_id", type=int)
    viewing_org_id = request.args.get("viewing_org_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    # viewing_org_id is optional: without it the list is served with the
    # default (public) fog-of-war view instead of a 400.
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = get_eligible_players(
                conn, lyid,
                source=request.args.get("source"),
                search=request.args.get("search"),
                available_only=request.args.get("available_only", "true").lower() != "false",
                limit=request.args.get("limit", 100, type=int),
                offset=request.args.get("offset", 0, type=int),
                viewing_org_id=viewing_org_id,
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/picks/<int:org_id>")
def api_org_picks(org_id):
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = get_org_picks(conn, org_id, lyid)
        # Bare array: the interface types this as BaseballDraftPick[].
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/pick")
def api_make_pick():
    body, err = _require_json("org_id", "player_id", "league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            _check_expiry_if_active(conn, int(body["league_year_id"]))
            result = make_pick(
                conn,
                league_year_id=int(body["league_year_id"]),
                org_id=int(body["org_id"]),
                player_id=int(body["player_id"]),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/sign/<int:pick_id>")
def api_sign_pick(pick_id):
    """
    Make a signing-bonus offer to a drafted player.

    Body: {league_year_id, bonus?, executed_by?}. ``bonus`` defaults to the
    slot value. 200 with ``accepted: true`` (contract created) or
    ``accepted: false`` (``status`` pending with ``offers_remaining``, or
    ``refused`` after the third rejection: the player returns to school).
    """
    body = request.get_json(silent=True) or {}
    lyid = _lyid_from(body)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    bonus = body.get("bonus")
    if bonus is not None:
        try:
            bonus = Decimal(str(bonus))
        except Exception:
            return jsonify(error="validation", message="bonus must be a number"), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = sign_pick(conn, pick_id, lyid,
                               executed_by=body.get("executed_by"), bonus=bonus)
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/pass/<int:pick_id>")
def api_pass_pick(pick_id):
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = pass_on_pick(conn, pick_id)
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/trade")
def api_draft_trade():
    body, err = _require_json("league_year_id", "pick_id", "from_org_id", "to_org_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = trade_draft_pick(
                conn,
                league_year_id=int(body["league_year_id"]),
                pick_id=int(body["pick_id"]),
                from_org_id=int(body["from_org_id"]),
                to_org_id=int(body["to_org_id"]),
                trade_proposal_id=body.get("trade_proposal_id"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/trade/propose")
def api_draft_trade_propose():
    """{league_year_id, proposing_org_id, receiving_org_id, picks_offered[], picks_requested[]}
    -> {success, proposal_id}"""
    body, err = _require_json("league_year_id", "proposing_org_id", "receiving_org_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = create_draft_trade_proposal(
                conn,
                league_year_id=int(body["league_year_id"]),
                proposing_org_id=int(body["proposing_org_id"]),
                receiving_org_id=int(body["receiving_org_id"]),
                picks_offered=body.get("picks_offered") or [],
                picks_requested=body.get("picks_requested") or [],
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/trade/proposals")
def api_draft_trade_proposals():
    """?league_year_id&org_id&status -> bare array of proposals with org abbrevs."""
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = list_draft_trade_proposals(
                conn, lyid,
                org_id=request.args.get("org_id", type=int),
                status=request.args.get("status"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/trade/accept")
def api_draft_trade_accept():
    """{proposal_id, org_id?} -> executes the pick swap."""
    body, err = _require_json("proposal_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = accept_draft_trade_proposal(
                conn, int(body["proposal_id"]),
                acting_org_id=(int(body["org_id"]) if body.get("org_id") is not None else None),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/trade/reject")
def api_draft_trade_reject():
    """{proposal_id, org_id?} -> rejected (receiving org) or cancelled (proposer)."""
    body, err = _require_json("proposal_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = reject_draft_trade_proposal(
                conn, int(body["proposal_id"]),
                acting_org_id=(int(body["org_id"]) if body.get("org_id") is not None else None),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# ---------------------------------------------------------------------------
# Admin Endpoints
# ---------------------------------------------------------------------------

@draft_bp.post("/draft/admin/initialize")
def api_admin_init_draft():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            live_rounds = body.get("live_rounds")
            if live_rounds is not None:
                live_rounds = [int(r) for r in live_rounds]
            result = initialize_draft(
                conn,
                league_year_id=int(body["league_year_id"]),
                total_rounds=int(body.get("total_rounds", 20)),
                seconds_per_pick=int(body.get("seconds_per_pick", 60)),
                is_snake=bool(body.get("is_snake", False)),
                live_rounds=live_rounds,
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/start")
def api_admin_start():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = start_draft(conn, int(body["league_year_id"]))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/pause")
def api_admin_pause():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = pause_draft(conn, int(body["league_year_id"]))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/resume")
def api_admin_resume():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = resume_draft(conn, int(body["league_year_id"]))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/reset-timer")
def api_admin_reset_timer():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = admin_reset_timer(conn, int(body["league_year_id"]))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/set-pick")
def api_admin_set_pick():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id", "round", "pick_in_round", "player_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = admin_set_pick(
                conn,
                league_year_id=int(body["league_year_id"]),
                round_num=int(body["round"]),
                pick_in_round=int(body["pick_in_round"]),
                player_id=int(body["player_id"]),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/remove-pick")
def api_admin_remove_pick():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("draft_pick_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = admin_remove_pick(conn, int(body["draft_pick_id"]))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/advance-signing")
def api_admin_advance_signing():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = advance_to_signing(conn, int(body["league_year_id"]))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/export")
def api_admin_export():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = export_draft(
                conn, int(body["league_year_id"]),
                executed_by=body.get("executed_by"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/complete")
def api_admin_complete():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = complete_draft(conn, int(body["league_year_id"]))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# ---------------------------------------------------------------------------
# Round Mode & Auto-Draft Preference Endpoints
# ---------------------------------------------------------------------------

@draft_bp.get("/draft/round-modes")
def api_round_modes():
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = get_round_modes(conn, lyid)
        return jsonify(rounds=result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/round-modes")
def api_admin_round_modes():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id", "round_modes")
    if err:
        return err
    try:
        modes = {int(k): v for k, v in body["round_modes"].items()}
        engine = get_engine()
        with engine.begin() as conn:
            result = set_round_modes(conn, int(body["league_year_id"]), modes)
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/prefs/<int:org_id>")
def api_get_team_prefs(org_id):
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = get_team_prefs(conn, lyid, org_id)
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/prefs")
def api_set_team_prefs():
    body, err = _require_json("league_year_id", "org_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            result = set_team_prefs(
                conn,
                league_year_id=int(body["league_year_id"]),
                org_id=int(body["org_id"]),
                pitcher_quota=body.get("pitcher_quota"),
                hitter_quota=body.get("hitter_quota"),
                queue=body.get("queue"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/run-auto-rounds")
def api_admin_run_auto_rounds():
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    try:
        engine = get_engine()
        with engine.begin() as conn:
            results = execute_auto_rounds(conn, int(body["league_year_id"]))
        return jsonify(picks_made=len(results), picks=results), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


# ---------------------------------------------------------------------------
# Plans, autopilot and the prospects list (services/draft_auto.py)
# ---------------------------------------------------------------------------

def _org_guard(org_id):
    from services.org_auth import check_org_request
    return check_org_request(org_id)


def _flag(name: str) -> bool:
    return (request.args.get(name) or "").lower() in ("1", "true", "yes")


@draft_bp.get("/draft/prospects")
def api_draft_prospects():
    """The pool as the viewing club's scouts see it, ordered by what they see."""
    from services import draft_auto
    lyid = request.args.get("league_year_id", type=int)
    viewing_org_id = request.args.get("viewing_org_id", type=int)
    if not lyid or not viewing_org_id:
        return jsonify(error="missing_fields", fields=["league_year_id", "viewing_org_id"]), 400
    available = request.args.get("available_only")
    try:
        with get_engine().connect() as conn:
            result = draft_auto.get_prospects(
                conn, lyid, viewing_org_id,
                page=request.args.get("page", 1, type=int),
                per_page=request.args.get("per_page", 50, type=int),
                sort=request.args.get("sort") or "rank",
                direction=request.args.get("dir"),
                search=request.args.get("search"),
                source=request.args.get("source") or None,
                ptype=request.args.get("ptype") or None,
                need=request.args.get("need") or None,
                ready=_flag("ready"),
                status=request.args.get("status") or None,
                available_only=available is None or available.lower() in ("1", "true", "yes"),
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/prospects/by-id")
def api_draft_prospects_by_id():
    from services import draft_auto
    lyid = request.args.get("league_year_id", type=int)
    viewing_org_id = request.args.get("viewing_org_id", type=int)
    if not lyid or not viewing_org_id:
        return jsonify(error="missing_fields", fields=["league_year_id", "viewing_org_id"]), 400
    try:
        ids = [int(part) for part in (request.args.get("ids") or "").split(",") if part.strip()]
    except ValueError:
        return jsonify(error="validation", message="ids must be numbers"), 400
    try:
        with get_engine().connect() as conn:
            players = draft_auto.get_prospects_by_id(conn, lyid, viewing_org_id, ids)
        return jsonify(players=players), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/plan/<int:org_id>")
def api_get_draft_plan(org_id: int):
    """A club's autopilot switch, plan and board, and the needs a plan can name."""
    from services import draft_auto
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        with get_engine().connect() as conn:
            result = draft_auto.get_plan(conn, lyid, org_id)
        result["needs"] = [{"group": group, "label": label, "pitching": pitching}
                           for group, (label, _spots, pitching) in draft_auto.GROUPS.items()]
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/plan")
def api_set_draft_plan():
    """Change any of a club's plan, autopilot switch and board."""
    from services import draft_auto
    body, err = _require_json("league_year_id", "org_id")
    if err:
        return err
    guard = _org_guard(body.get("org_id"))
    if guard:
        return guard
    try:
        with get_engine().begin() as conn:
            result = draft_auto.set_plan(
                conn, int(body["league_year_id"]), int(body["org_id"]),
                plan=body.get("plan"), autopilot=body.get("autopilot"),
                board=body.get("board"), updated_by=body.get("updated_by"))
        _broadcast_autopilot(int(body["league_year_id"]))
        return jsonify(result), 200
    except (ValueError, TypeError) as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.get("/draft/plan/<int:org_id>/preview")
def api_draft_plan_preview(org_id: int):
    """The club's next automatic picks as things stand."""
    from services import draft_auto
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(error="missing_fields", fields=["league_year_id"]), 400
    try:
        with get_engine().connect() as conn:
            result = draft_auto.preview_for(conn, lyid, org_id, request.args.get("count", 5, type=int))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


def _broadcast_autopilot(lyid: int) -> None:
    try:
        from services.websocket_manager import ws_manager
        ws_manager.broadcast({"type": "draft_autopilot_changed", "league_year_id": lyid})
    except Exception:  # noqa: BLE001 - a missed broadcast only delays a refresh
        pass


@draft_bp.post("/draft/admin/autopilot")
def api_admin_autopilot():
    """Switch one club's autopilot, or every club's with ``all``."""
    from services import draft_auto
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id", "on")
    if err:
        return err
    lyid = int(body["league_year_id"])
    try:
        with get_engine().begin() as conn:
            if body.get("org_id") is not None:
                draft_auto.set_plan(conn, lyid, int(body["org_id"]),
                                    autopilot=bool(body["on"]), updated_by="admin")
            else:
                draft_auto.set_automate_all(conn, lyid, bool(body["on"]))
            result = get_draft_state(conn, lyid)
        _broadcast_autopilot(lyid)
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500


@draft_bp.post("/draft/admin/settings")
def api_admin_draft_settings():
    """The clock by round, the rounds of each draft day, and how many
    rounds are announced pick by pick."""
    from services import draft_auto
    guard = _require_admin()
    if guard:
        return guard
    body, err = _require_json("league_year_id")
    if err:
        return err
    lyid = int(body["league_year_id"])
    changes = {key: body[key] for key in ("clock", "clock_default", "days", "announce_rounds")
               if key in body}
    try:
        with get_engine().begin() as conn:
            draft_auto.save_settings(conn, lyid, changes)
            result = get_draft_state(conn, lyid)
        return jsonify(result), 200
    except (ValueError, TypeError) as e:
        return jsonify(error="validation", message=str(e)), 400
    except SQLAlchemyError:
        return jsonify(error="db_error", message="Database error"), 500
