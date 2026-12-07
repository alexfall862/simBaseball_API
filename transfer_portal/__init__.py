"""
Transfer portal blueprint (services/transfer_portal.py, docs/transfer_portal.md).

Program routes (the club token checks the acting org, like recruiting writes):

GET  /transfer-portal/state?league_year_id=
GET  /transfer-portal/pool?league_year_id=&viewing_org_id=&include_closed=
GET  /transfer-portal/commitments?league_year_id=&org_id=
POST /transfer-portal/invest   {org_id, league_year_id?, week, investments: [{player_id, points}]}
POST /transfer-portal/cut      {org_id, player_id, league_year_id?}

Admin routes (in the admin route guard):

POST /transfer-portal/advance-week   {league_year_id?}
POST /transfer-portal/admin/add      {league_year_id?, player_id, eligibility_years?}
POST /transfer-portal/admin/remove   {league_year_id?, player_id}
POST /transfer-portal/admin/reset    {league_year_id?}
"""
import logging

from flask import Blueprint, jsonify, request

from db import get_engine
from services import transfer_portal as portal
from services import training_camp as tc

transfer_portal_bp = Blueprint("transfer_portal", __name__)
log = logging.getLogger("app")


def _ly(conn, value):
    if value:
        return int(value)
    ly = tc.current_league_year_id(conn)
    if not ly:
        raise ValueError("league_year_id is required (no current season)")
    return ly


def _bad_request(message: str):
    return jsonify({"error": "validation", "message": message}), 400


@transfer_portal_bp.get("/transfer-portal/state")
def portal_state():
    try:
        with get_engine().connect() as conn:
            return jsonify(portal.get_state(conn, _ly(conn, request.args.get("league_year_id"))))
    except ValueError as e:
        return _bad_request(str(e))


@transfer_portal_bp.get("/transfer-portal/pool")
def portal_pool():
    viewing_org_id = request.args.get("viewing_org_id", type=int)
    include_closed = request.args.get("include_closed", "").lower() in ("1", "true", "yes")
    try:
        with get_engine().connect() as conn:
            ly = _ly(conn, request.args.get("league_year_id"))
            return jsonify(portal.get_pool(conn, ly, viewing_org_id, include_closed))
    except ValueError as e:
        return _bad_request(str(e))


@transfer_portal_bp.get("/transfer-portal/commitments")
def portal_commitments():
    org_id = request.args.get("org_id", type=int)
    try:
        with get_engine().connect() as conn:
            ly = _ly(conn, request.args.get("league_year_id"))
            return jsonify(portal.get_commitments(conn, ly, org_id))
    except ValueError as e:
        return _bad_request(str(e))


@transfer_portal_bp.post("/transfer-portal/invest")
def portal_invest():
    body = request.get_json(force=True) or {}
    org_id, week = body.get("org_id"), body.get("week")
    investments = body.get("investments")
    if not org_id or week is None or not isinstance(investments, list):
        return _bad_request("org_id, week and investments are required")
    from services.org_auth import check_org_request
    denied = check_org_request(org_id)
    if denied:
        return denied
    try:
        with get_engine().begin() as conn:
            ly = _ly(conn, body.get("league_year_id"))
            return jsonify(portal.submit_investments(conn, int(org_id), ly, int(week), investments))
    except ValueError as e:
        return _bad_request(str(e))


@transfer_portal_bp.post("/transfer-portal/cut")
def portal_cut():
    body = request.get_json(force=True) or {}
    org_id, player_id = body.get("org_id"), body.get("player_id")
    if not org_id or not player_id:
        return _bad_request("org_id and player_id are required")
    from services.org_auth import check_org_request
    denied = check_org_request(org_id)
    if denied:
        return denied
    try:
        with get_engine().begin() as conn:
            ly = _ly(conn, body.get("league_year_id"))
            return jsonify(portal.cut_player(conn, int(org_id), int(player_id), ly,
                                             body.get("executed_by")))
    except ValueError as e:
        return _bad_request(str(e))


# ── Admin ────────────────────────────────────────────────────────────

@transfer_portal_bp.post("/transfer-portal/advance-week")
def portal_advance_week():
    body = request.get_json(silent=True) or {}
    try:
        with get_engine().begin() as conn:
            ly = _ly(conn, body.get("league_year_id"))
            return jsonify(portal.advance_portal_week(conn, ly))
    except ValueError as e:
        return _bad_request(str(e))


@transfer_portal_bp.post("/transfer-portal/admin/add")
def portal_admin_add():
    body = request.get_json(force=True) or {}
    if not body.get("player_id"):
        return _bad_request("player_id is required")
    try:
        with get_engine().begin() as conn:
            ly = _ly(conn, body.get("league_year_id"))
            return jsonify(portal.admin_add_player(
                conn, ly, int(body["player_id"]),
                int(body.get("eligibility_years") or portal.COLLEGE_YEARS)))
    except ValueError as e:
        return _bad_request(str(e))


@transfer_portal_bp.post("/transfer-portal/admin/remove")
def portal_admin_remove():
    body = request.get_json(force=True) or {}
    if not body.get("player_id"):
        return _bad_request("player_id is required")
    try:
        with get_engine().begin() as conn:
            ly = _ly(conn, body.get("league_year_id"))
            return jsonify(portal.admin_remove_player(conn, ly, int(body["player_id"])))
    except ValueError as e:
        return _bad_request(str(e))


@transfer_portal_bp.post("/transfer-portal/admin/reset")
def portal_admin_reset():
    body = request.get_json(silent=True) or {}
    try:
        with get_engine().begin() as conn:
            ly = _ly(conn, body.get("league_year_id"))
            return jsonify(portal.admin_reset(conn, ly))
    except ValueError as e:
        return _bad_request(str(e))
