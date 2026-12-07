# ifa_signing/__init__.py
"""
IFA Signing Period blueprint — endpoints for the international free agent
signing window, per-player auctions, and bonus pool management.
"""

from decimal import Decimal

from flask import Blueprint, jsonify, request

from db import get_engine

ifa_signing_bp = Blueprint("ifa_signing", __name__)


# ── IFA state ─────────────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/state", methods=["GET"])
def ifa_state():
    """GET /ifa/state?league_year_id=X"""
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import get_ifa_state
    with engine.connect() as conn:
        state = get_ifa_state(conn, league_year_id)
    return jsonify(state)


# ── IFA board ─────────────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/board", methods=["GET"])
def ifa_board():
    """GET /ifa/board?league_year_id=X&org_id=Y"""
    league_year_id = request.args.get("league_year_id", type=int)
    viewer_org_id = request.args.get("org_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import get_ifa_board
    with engine.connect() as conn:
        board = get_ifa_board(conn, league_year_id, viewer_org_id)
    return jsonify(board)


# ── Pool status ───────────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/pool/<int:org_id>", methods=["GET"])
def ifa_pool(org_id):
    """GET /ifa/pool/<org_id>?league_year_id=X"""
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import get_ifa_pool_status
    with engine.connect() as conn:
        pool = get_ifa_pool_status(conn, league_year_id, org_id)
    if not pool:
        return jsonify({"error": "Pool not found for this org/year"}), 404
    return jsonify(pool)


# ── Org's offers ──────────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/offers/<int:org_id>", methods=["GET"])
def ifa_offers(org_id):
    """GET /ifa/offers/<org_id>?league_year_id=X"""
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import get_org_ifa_offers
    with engine.connect() as conn:
        offers = get_org_ifa_offers(conn, league_year_id, org_id)
    return jsonify(offers)


# ── Auction detail ────────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/auction/<int:auction_id>", methods=["GET"])
def ifa_auction_detail(auction_id):
    """GET /ifa/auction/<id>?org_id=Y"""
    viewer_org_id = request.args.get("org_id", type=int)

    engine = get_engine()
    from services.ifa_signing import get_ifa_auction_detail
    with engine.connect() as conn:
        detail = get_ifa_auction_detail(conn, auction_id, viewer_org_id)
    if not detail:
        return jsonify({"error": "Auction not found"}), 404
    return jsonify(detail)


# ── All pools (admin) ────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/pools", methods=["GET"])
def ifa_all_pools():
    """GET /ifa/pools?league_year_id=X"""
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import get_all_ifa_pools
    with engine.connect() as conn:
        pools = get_all_ifa_pools(conn, league_year_id)
    return jsonify(pools)


# ── Auction history (admin) ──────────────────────────────────────────

@ifa_signing_bp.route("/ifa/history", methods=["GET"])
def ifa_history():
    """GET /ifa/history?league_year_id=X"""
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import get_ifa_auction_history
    with engine.connect() as conn:
        history = get_ifa_auction_history(conn, league_year_id)
    return jsonify(history)


# ── Eligible players ──────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/eligible", methods=["GET"])
def ifa_eligible():
    """GET /ifa/eligible?league_year_id=X&viewing_org_id=Y"""
    league_year_id = request.args.get("league_year_id", type=int)
    viewing_org_id = request.args.get("viewing_org_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400
    if not viewing_org_id:
        return jsonify(error="missing_param",
                       message="viewing_org_id query param is required"), 400

    engine = get_engine()
    from services.ifa_signing import get_ifa_eligible_players
    with engine.connect() as conn:
        players = get_ifa_eligible_players(conn, league_year_id, viewing_org_id)
    return jsonify(players)


# ── Prospects, a page at a time ───────────────────────────────────────

@ifa_signing_bp.route("/ifa/prospects", methods=["GET"])
def ifa_prospects():
    """GET /ifa/prospects?league_year_id=X&viewing_org_id=Y

    The eligible pool with paging, filters and ordering, instead of
    /ifa/eligible's whole list. Optional: page, per_page (at most 100),
    ptype, stars, area, search, min_age, max_age,
    status (available | auction | shortlist), sort (stars | name | age |
    area), direction (asc | desc)."""
    league_year_id = request.args.get("league_year_id", type=int)
    viewing_org_id = request.args.get("viewing_org_id", type=int)
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400
    if not viewing_org_id:
        return jsonify(error="missing_param",
                       message="viewing_org_id query param is required"), 400

    engine = get_engine()
    from services.ifa_signing import get_ifa_prospects
    try:
        with engine.connect() as conn:
            result = get_ifa_prospects(
                conn, league_year_id, viewing_org_id,
                page=request.args.get("page", default=1, type=int),
                per_page=request.args.get("per_page", default=50, type=int),
                ptype=request.args.get("ptype"),
                stars=request.args.get("stars", type=int),
                area=request.args.get("area"),
                search=request.args.get("search"),
                min_age=request.args.get("min_age", type=int),
                max_age=request.args.get("max_age", type=int),
                status=request.args.get("status"),
                sort=request.args.get("sort", default="stars"),
                direction=request.args.get("direction"),
            )
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ── Shortlist ─────────────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/shortlist/<int:org_id>", methods=["GET"])
def ifa_shortlist(org_id):
    """GET /ifa/shortlist/<org_id> — the player ids a club has shortlisted."""
    engine = get_engine()
    from services.ifa_signing import get_ifa_shortlist_ids, shortlist_installed
    with engine.connect() as conn:
        return jsonify(org_id=org_id, installed=shortlist_installed(conn),
                       player_ids=get_ifa_shortlist_ids(conn, org_id))


@ifa_signing_bp.route("/ifa/shortlist", methods=["POST"])
def ifa_set_shortlist():
    """POST /ifa/shortlist {org_id, player_id, on}

    A club action, checked by the club token like an offer. ``on`` false
    takes the player off; it defaults to true."""
    data = request.get_json(force=True)
    for field in ("org_id", "player_id"):
        if field not in data:
            return jsonify({"error": f"Missing field: {field}"}), 400
    from services.org_auth import check_org_request
    denied = check_org_request(data.get("org_id"))
    if denied:
        return denied

    engine = get_engine()
    from services.ifa_signing import set_ifa_shortlist
    try:
        with engine.begin() as conn:
            result = set_ifa_shortlist(conn, int(data["org_id"]), int(data["player_id"]),
                                       bool(data.get("on", True)))
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ── Start auction ─────────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/auction/start", methods=["POST"])
def ifa_start_auction():
    """POST /ifa/auction/start {player_id, league_year_id, org_id, bonus?}

    A club action: the club showing interest opens the auction. Checked by
    the club token (X-Org-Token, ORG_TOKEN_MODE) like free agency offers.

    With ``bonus`` the club's opening offer is placed in the same
    transaction, so a rejected offer leaves no empty auction behind. The
    response then carries the offer under ``offer``."""
    data = request.get_json(force=True)
    for field in ("player_id", "league_year_id"):
        if field not in data:
            return jsonify({"error": f"Missing field: {field}"}), 400
    opening_bonus = data.get("bonus")
    if opening_bonus is not None and not data.get("org_id"):
        return jsonify({"error": "org_id required to open with an offer"}), 400
    from services.org_auth import check_org_request
    denied = check_org_request(data.get("org_id"))
    if denied:
        return denied

    engine = get_engine()
    from services.ifa_signing import start_ifa_auction, submit_ifa_offer, get_ifa_state

    try:
        with engine.begin() as conn:
            state = get_ifa_state(conn, data["league_year_id"])
            current_week = state.get("current_week", 1)
            result = start_ifa_auction(
                conn,
                player_id=data["player_id"],
                league_year_id=data["league_year_id"],
                current_week=current_week,
                org_id=data.get("org_id"),
            )
            if opening_bonus is not None:
                result["offer"] = submit_ifa_offer(
                    conn,
                    auction_id=result["auction_id"],
                    org_id=data["org_id"],
                    bonus=Decimal(str(opening_bonus)),
                    league_year_id=data["league_year_id"],
                    current_week=current_week,
                    executed_by=data.get("executed_by", "user"),
                )
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ── Submit/update offer ──────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/auction/<int:auction_id>/offer", methods=["POST"])
def ifa_submit_offer(auction_id):
    """POST /ifa/auction/<id>/offer {org_id, bonus, league_year_id}"""
    data = request.get_json(force=True)
    for field in ("org_id", "bonus", "league_year_id"):
        if field not in data:
            return jsonify({"error": f"Missing field: {field}"}), 400
    from services.org_auth import check_org_request
    denied = check_org_request(data.get("org_id"))
    if denied:
        return denied

    engine = get_engine()
    from services.ifa_signing import submit_ifa_offer, get_ifa_state

    try:
        with engine.begin() as conn:
            state = get_ifa_state(conn, data["league_year_id"])
            result = submit_ifa_offer(
                conn,
                auction_id=auction_id,
                org_id=data["org_id"],
                bonus=Decimal(str(data["bonus"])),
                league_year_id=data["league_year_id"],
                current_week=state.get("current_week", 1),
                executed_by=data.get("executed_by", "user"),
            )
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ── Withdraw offer ───────────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/auction/<int:auction_id>/offer/<int:org_id>", methods=["DELETE"])
def ifa_withdraw_offer(auction_id, org_id):
    """DELETE /ifa/auction/<id>/offer/<org_id>"""
    from services.org_auth import check_org_request
    denied = check_org_request(org_id)
    if denied:
        return denied
    engine = get_engine()
    from services.ifa_signing import withdraw_ifa_offer

    try:
        with engine.begin() as conn:
            result = withdraw_ifa_offer(conn, auction_id, org_id)
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ── Advance week (admin) ─────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/advance-week", methods=["POST"])
def ifa_advance_week():
    """POST /ifa/advance-week {league_year_id}"""
    data = request.get_json(force=True)
    league_year_id = data.get("league_year_id")
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import advance_ifa_week

    try:
        with engine.begin() as conn:
            result = advance_ifa_week(conn, league_year_id)
        return jsonify(result)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ── Reset window (admin) ──────────────────────────────────────────────

@ifa_signing_bp.route("/ifa/reset", methods=["POST"])
def ifa_reset():
    """POST /ifa/reset {league_year_id}
    Reset the IFA window back to week 0, reversing all signings."""
    data = request.get_json(force=True)
    league_year_id = data.get("league_year_id")
    if not league_year_id:
        return jsonify({"error": "league_year_id required"}), 400

    engine = get_engine()
    from services.ifa_signing import reset_ifa_window

    with engine.begin() as conn:
        result = reset_ifa_window(conn, league_year_id)
    return jsonify(result)
