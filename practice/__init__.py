"""
Practice and positional familiarity blueprint (services/familiarity.py).

An org gives each of its players (college level and up) three picks for a
season: the camp position drill, and the standing in-season practice position
and practice attribute. Familiarity itself is read-only here.

GET  /practice/options
GET  /practice?org_id=&league_year_id=
PUT  /practice      {org_id, league_year_id?, player_id, position_code?, attr?, camp_position?, set_by?}
                    or {org_id, league_year_id?, items: [{player_id, ...}, ...]}
                    A key that is absent is left unchanged; null clears the pick.
GET  /familiarity/player/<player_id>?org_id=
"""
import logging

from flask import Blueprint, jsonify, request

from db import get_engine
from services import familiarity as fam
from services import training_camp as tc

practice_bp = Blueprint("practice", __name__)
log = logging.getLogger("app")

_PICK_KEYS = ("position_code", "attr", "camp_position")


def _ly(conn, value):
    if value:
        return int(value)
    ly = tc.current_league_year_id(conn)
    if not ly:
        raise ValueError("league_year_id is required (no current season)")
    return ly


@practice_bp.get("/practice/options")
def practice_options():
    with get_engine().connect() as conn:
        return jsonify(fam.options(conn))


@practice_bp.get("/practice")
def practice_list():
    org_id = request.args.get("org_id", type=int)
    if not org_id:
        return jsonify(error="validation", message="org_id is required"), 400
    try:
        with get_engine().connect() as conn:
            ly = _ly(conn, request.args.get("league_year_id"))
            return jsonify(fam.org_practice(conn, org_id, ly))
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400


@practice_bp.put("/practice")
def practice_set():
    body = request.get_json(silent=True) or {}
    org_id = body.get("org_id")
    if not org_id:
        return jsonify(error="validation", message="org_id is required"), 400
    items = body.get("items")
    if items is None:
        items = [{k: body[k] for k in ("player_id",) + _PICK_KEYS if k in body}]
    try:
        with get_engine().begin() as conn:
            ly = _ly(conn, body.get("league_year_id"))
            out = []
            for it in items:
                if not it.get("player_id"):
                    raise ValueError("each item needs player_id")
                picks = {k: (it[k] or None) for k in _PICK_KEYS if k in it}
                if not picks:
                    raise ValueError("each item needs at least one of "
                                     "position_code, attr, camp_position")
                out.append(fam.set_practice(conn, int(org_id), ly, int(it["player_id"]),
                                            set_by=body.get("set_by"), **picks))
        return jsonify(success=True, league_year_id=ly, set=out)
    except ValueError as e:
        return jsonify(error="validation", message=str(e)), 400
    except Exception as e:
        log.exception("practice set failed")
        return jsonify(error="server_error", message=str(e)), 500


@practice_bp.get("/familiarity/player/<int:player_id>")
def familiarity_player(player_id: int):
    org_id = request.args.get("org_id", type=int)
    with get_engine().connect() as conn:
        return jsonify(fam.player_view(conn, player_id, org_id))
