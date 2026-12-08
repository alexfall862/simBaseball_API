# awards/__init__.py
"""
Awards API — admin entry of player trophies + read endpoints for player career
awards and per-season award boards.

Endpoints (all under /api/v1):
    GET    /awards/types                  — award catalog (labels/config for UI)
    GET    /awards/player/<player_id>     — one player's career awards
    GET    /awards/season/<league_year_id>— a season's full award slate
    GET    /awards/history                — every season's results + career leaders
    POST   /awards                        — record/update one award (admin)
    POST   /awards/team                   — give a whole roster one award (pennant/ring)
    POST   /awards/sync-postseason        — backfill pennant/world_series from playoff_series
    DELETE /awards/<award_id>             — revoke one award (admin)

The champions' crown (services/champion_crown.py):
    GET    /awards/crown                  — the reigning crown and who wears it
    GET    /awards/crown/image/<ly_id>    — a season's artwork
    POST   /awards/crown/display          — the champion club switches it on/off
    POST   /awards/crown/image/<ly_id>    — upload a season's artwork (admin)
"""

from flask import Blueprint, Response, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from db import get_engine
from services.awards import (
    list_award_types,
    record_award,
    record_team_award,
    sync_postseason_awards,
    revoke_award,
    get_player_awards,
    get_season_awards,
    get_awards_history,
)
from services import champion_crown

awards_bp = Blueprint("awards", __name__)


@awards_bp.get("/awards/types")
def get_award_types():
    """Return the catalog of award types (codes, labels, config flags)."""
    engine = get_engine()
    try:
        with engine.begin() as conn:  # begin(): first call may create/seed tables
            return jsonify(award_types=list_award_types(conn)), 200
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.get("/awards/player/<int:player_id>")
def get_awards_for_player(player_id: int):
    """All awards a player has won/received across every season."""
    engine = get_engine()
    try:
        with engine.begin() as conn:
            return jsonify(get_player_awards(conn, player_id)), 200
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


def _flag(name: str) -> bool:
    return (request.args.get(name, "") or "").strip().lower() in ("1", "true", "yes")


@awards_bp.get("/awards/history")
def get_awards_history_route():
    """
    Year-over-year award results across every season, plus career leaders.

    Query params (all optional):
      league_level        default 9
      award_code          comma list to restrict, e.g. mvp,cy_young
      from_year, to_year  inclusive bounds on league_years.league_year
      include_finalists   1 -> individual awards also list rank>1 rows
      include_rosters     1 -> championship teams carry their player list
      include_selections  1 -> all-star buckets carry their player list
      leaders_limit       cap on leaders.players (default 25, 0 = no cap)
    """
    codes = request.args.get("award_code")
    # type=int falls back to the default on a malformed value (no 400), like
    # the other awards/stats endpoints.
    league_level = request.args.get("league_level", default=9, type=int)
    from_year = request.args.get("from_year", type=int)
    to_year = request.args.get("to_year", type=int)
    leaders_limit = request.args.get("leaders_limit", default=25, type=int)

    engine = get_engine()
    try:
        with engine.begin() as conn:
            result = get_awards_history(
                conn,
                league_level=league_level,
                award_codes=codes.split(",") if codes else None,
                from_year=from_year,
                to_year=to_year,
                include_finalists=_flag("include_finalists"),
                include_rosters=_flag("include_rosters"),
                include_selections=_flag("include_selections"),
                leaders_limit=leaders_limit,
            )
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation_error", message=str(e)), 400
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.get("/awards/season/<int:league_year_id>")
def get_awards_for_season(league_year_id: int):
    """A season's full award slate, grouped by award."""
    league_level = request.args.get("league_level", default=9, type=int)
    engine = get_engine()
    try:
        with engine.begin() as conn:
            return jsonify(get_season_awards(conn, league_year_id, league_level)), 200
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.post("/awards")
def post_award():
    """
    Record (or update) a single award.

    Body: {
      player_id, league_year_id, award_code,
      sub_league?      ("AL"/"NL", required for league-split awards),
      position_code?   (required for per-position awards: silver_slugger/gold_glove),
      rank?            (default 1 = winner; >1 = finalist),
      is_winner?, league_level? (default 9), team_id? (auto-snapshotted if omitted),
      vote_points?, vote_share?, metadata?, created_by?
    }
    """
    data = request.get_json(force=True) or {}
    try:
        player_id = int(data["player_id"])
        league_year_id = int(data["league_year_id"])
        award_code = str(data["award_code"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="validation_error",
                       message="player_id, league_year_id, award_code are required"), 400

    engine = get_engine()
    try:
        with engine.begin() as conn:
            result = record_award(
                conn,
                player_id=player_id,
                league_year_id=league_year_id,
                award_code=award_code,
                sub_league=data.get("sub_league", ""),
                position_code=data.get("position_code", ""),
                rank=int(data.get("rank", 1)),
                is_winner=data.get("is_winner"),
                league_level=int(data.get("league_level", 9)),
                team_id=data.get("team_id"),
                vote_points=data.get("vote_points"),
                vote_share=data.get("vote_share"),
                metadata=data.get("metadata"),
                created_by=data.get("created_by"),
            )
        return jsonify(result), 201
    except ValueError as e:
        return jsonify(error="validation_error", message=str(e)), 400
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.post("/awards/team")
def post_team_award():
    """
    Give every player on a team's current active roster the same award.
    Only multi-recipient, non-positional types qualify (pennant, world_series,
    all_star).

    Body: {
      team_id, league_year_id, award_code,
      sub_league?     ("AL"/"NL" — required for pennant, must be empty for world_series),
      league_level?   (default 9),
      player_ids?     (override the roster snapshot with an explicit list),
      metadata?, created_by?
    }
    """
    data = request.get_json(force=True) or {}
    try:
        team_id = int(data["team_id"])
        league_year_id = int(data["league_year_id"])
        award_code = str(data["award_code"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="validation_error",
                       message="team_id, league_year_id, award_code are required"), 400

    player_ids = data.get("player_ids")
    if player_ids is not None and not isinstance(player_ids, list):
        return jsonify(error="validation_error", message="player_ids must be a list"), 400

    engine = get_engine()
    try:
        with engine.begin() as conn:
            result = record_team_award(
                conn,
                league_year_id=league_year_id,
                team_id=team_id,
                award_code=award_code,
                sub_league=data.get("sub_league", ""),
                league_level=int(data.get("league_level", 9)),
                player_ids=[int(p) for p in player_ids] if player_ids is not None else None,
                metadata=data.get("metadata"),
                created_by=data.get("created_by") or "admin",
            )
        return jsonify(result), 201
    except ValueError as e:
        return jsonify(error="validation_error", message=str(e)), 400
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.post("/awards/sync-postseason")
def post_sync_postseason():
    """
    Backfill pennant (CS winners) and world_series (WS winner) awards from the
    completed series in playoff_series. Idempotent. The in-sim hook records
    these automatically when a series clinches; use this if that was missed.

    Body: {league_year_id, league_level? (default 9)}
    """
    data = request.get_json(force=True) or {}
    try:
        league_year_id = int(data["league_year_id"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="validation_error", message="league_year_id is required"), 400

    engine = get_engine()
    try:
        with engine.begin() as conn:
            result = sync_postseason_awards(
                conn, league_year_id, int(data.get("league_level", 9)))
        return jsonify(result), 200
    except ValueError as e:
        return jsonify(error="validation_error", message=str(e)), 400
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.delete("/awards/<int:award_id>")
def delete_award(award_id: int):
    """Revoke (delete) a single award row."""
    engine = get_engine()
    try:
        with engine.begin() as conn:
            removed = revoke_award(conn, award_id)
        if not removed:
            return jsonify(error="not_found", message="Award not found"), 404
        return jsonify(deleted=True, award_id=award_id), 200
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


# -----------------------------------------------------------------------
# The champions' crown
# -----------------------------------------------------------------------

@awards_bp.get("/awards/crown")
def get_crown_route():
    """The reigning champions' crown: whose it is, whether they show it, the
    artwork to draw and the players who wear it."""
    engine = get_engine()
    try:
        with engine.begin() as conn:  # begin(): first call may create awards tables
            return jsonify(champion_crown.get_crown(conn)), 200
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.get("/awards/crown/image/<int:league_year_id>")
def get_crown_image_route(league_year_id: int):
    """A season's crown artwork. The interface asks with ?v=<version>, so a
    reply can be kept for good: new artwork comes under a new address."""
    engine = get_engine()
    try:
        with engine.connect() as conn:
            found = champion_crown.get_image(conn, league_year_id)
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500
    if not found:
        return jsonify(error="not_found", message="No crown artwork for that season"), 404
    data, mime = found
    resp = Response(data, mimetype=mime)
    resp.headers["Cache-Control"] = (
        "public, max-age=31536000, immutable" if request.args.get("v")
        else "public, max-age=300")
    return resp


@awards_bp.post("/awards/crown/display")
def post_crown_display():
    """
    The reigning champion club switches the crown on its players on or off.
    A club action, checked by the club token (X-Org-Token, ORG_TOKEN_MODE)
    like free agency offers; 403 for any club but the champion.

    Body: {org_id, enabled}
    """
    data = request.get_json(force=True) or {}
    try:
        org_id = int(data["org_id"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="validation_error", message="org_id is required"), 400
    if not isinstance(data.get("enabled"), bool):
        return jsonify(error="validation_error", message="enabled must be true or false"), 400

    from services.org_auth import check_org_request
    denied = check_org_request(org_id)
    if denied:
        return denied

    engine = get_engine()
    try:
        with engine.begin() as conn:
            return jsonify(champion_crown.set_enabled(conn, org_id, data["enabled"])), 200
    except PermissionError as e:
        return jsonify(error="forbidden", message=str(e)), 403
    except ValueError as e:
        return jsonify(error="validation_error", message=str(e)), 400
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500


@awards_bp.post("/awards/crown/image/<int:league_year_id>")
def post_crown_image(league_year_id: int):
    """
    Upload a season's crown artwork (admin; on the admin route guard).
    multipart/form-data with the file in `image`: a PNG or WebP with a
    transparent background, at most 2 MB.
    """
    upload = request.files.get("image")
    if upload is None:
        return jsonify(error="validation_error", message="send the file as 'image'"), 400
    # One byte past the limit is enough to know the file is too large.
    data = upload.stream.read(champion_crown.MAX_IMAGE_BYTES + 1)

    engine = get_engine()
    try:
        with engine.begin() as conn:
            return jsonify(champion_crown.save_image(conn, league_year_id, data)), 201
    except ValueError as e:
        return jsonify(error="validation_error", message=str(e)), 400
    except SQLAlchemyError as e:
        return jsonify(error="database_error", message=str(e)), 500
