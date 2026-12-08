# admin/__init__.py
import os, re, logging, time
from flask import Blueprint, request, jsonify, session, render_template
from sqlalchemy import text
from flask import current_app

# This module expects your app.py to create an `engine` in create_app()
# We'll get the engine via current_app in handlers.
from flask import current_app as cap

admin_bp = Blueprint(
    "admin",
    __name__,
    url_prefix="/admin",
    template_folder="templates/admin",
    static_folder="static/admin",
    static_url_path="/static/admin",
)


@admin_bp.after_request
def admin_no_cache(response):
    """Prevent browser from caching admin HTML/JS so deploys take effect immediately."""
    if response.content_type and (
        "text/html" in response.content_type
        or "javascript" in response.content_type
    ):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# Allowed statement patterns
SQL_READ_ALLOWED  = re.compile(r"^\s*(SELECT|SHOW|DESCRIBE|EXPLAIN)\b", re.I)
SQL_WRITE_ALLOWED = re.compile(r"^\s*(INSERT|UPDATE|DELETE|ALTER|CREATE|DROP|TRUNCATE|RENAME|REPLACE)\b", re.I)
SQL_SELECT_ONLY = re.compile(r"^\s*SELECT\b", re.I)

# Preset queries (you can move to JSON later)
PRESET_QUERIES = {
    "tables": {
        "label": "List tables",
        "sql": "SHOW TABLES",
        "mode": "read",
    },
    "sizes": {
        "label": "Table sizes",
        "sql": """
            SELECT TABLE_NAME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
        """,
        "mode": "read",
    },
    "recent_users": {
        "label": "Recent users",
        "sql": "SELECT id, name, email, created_at FROM users ORDER BY created_at DESC",
        "mode": "read",
    },
}

def _mask(sql: str) -> str:
    s = re.sub(r"password\s*=\s*'[^']*'", "password='***'", sql, flags=re.I)
    return s[:1000] + ("..." if len(s) > 1000 else "")

def _writes_allowed() -> bool:
    """Check if destructive writes are enabled (env var OR session toggle)."""
    if os.getenv("ADMIN_ALLOW_WRITE", "false").lower() == "true":
        return True
    return session.get("admin_write_mode") is True

def _require_admin():
    if session.get("admin") is True:
        return None
    return jsonify(error="unauthorized"), 401

def _asset_version() -> str:
    """Cache-busting token: git sha when available, else process start time."""
    global _ASSET_V
    if _ASSET_V:
        return _ASSET_V
    v = os.getenv("SOURCE_COMMIT") or os.getenv("GIT_SHA") or ""
    if not v:
        try:
            import subprocess
            v = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"],
                                        stderr=subprocess.DEVNULL, timeout=2).decode().strip()
        except Exception:  # noqa: BLE001
            v = ""
    if not v:
        v = f"{int(time.time()):x}"
    _ASSET_V = v
    return v


_ASSET_V = ""


def _admin_flags() -> dict:
    """Feature flags exposed to the SPA as window.ADMIN_FLAGS."""
    raw = os.getenv("ADMIN_FLAGS", "")
    flags = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        k, _, v = part.partition("=")
        flags[k.strip()] = (v.strip().lower() not in ("0", "false", "off")) if v else True
    return flags


@admin_bp.get("/")
def admin_index():
    return render_template("index.html", asset_v=_asset_version(), admin_flags=_admin_flags())


@admin_bp.get("/legacy")
def admin_legacy_index():
    """The previous single-file admin UI, kept until every section is ported."""
    return render_template("legacy.html")

@admin_bp.post("/login")
def admin_login():
    want = (request.json or {}).get("password", "")
    # If ADMIN_PASSWORD is empty: allow login with no password (convenient for local)
    needed = os.getenv("ADMIN_PASSWORD", "")
    if needed and want != needed:
        return jsonify(ok=False, error="bad_password"), 401
    session["admin"] = True
    return jsonify(ok=True)

@admin_bp.post("/logout")
def admin_logout():
    session.clear()
    return jsonify(ok=True)

@admin_bp.get("/me")
def admin_me():
    from flask import current_app
    return jsonify(
       admin=session.get("admin"),
       secure=current_app.config.get("SESSION_COOKIE_SECURE"),
       samesite=current_app.config.get("SESSION_COOKIE_SAMESITE"),
       write_mode=_writes_allowed(),
    )

@admin_bp.post("/write-mode")
def admin_toggle_write_mode():
    """Toggle write mode on/off for the current admin session."""
    guard = _require_admin()
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    enabled = bool(body.get("enabled", False))
    session["admin_write_mode"] = enabled
    return jsonify(ok=True, write_mode=enabled)

@admin_bp.get("/api/injury-diagnostics")
def admin_injury_diagnostics():
    """
    Diagnostic snapshot of the injury system.
    Returns counts, sample rows, and a per-player malus check so you can
    immediately see whether injuries exist and whether maluses are populated.

    GET /admin/api/injury-diagnostics
    GET /admin/api/injury-diagnostics?league_year_id=123&sample_players=5
    """
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine

    engine = get_engine()
    league_year_id = request.args.get("league_year_id", type=int)
    sample_players = request.args.get("sample_players", default=10, type=int)

    with engine.connect() as conn:
        # 1. player_injury_state counts
        state_counts = conn.execute(text(
            "SELECT status, COUNT(*) as cnt FROM player_injury_state GROUP BY status"
        )).mappings().all()

        # 2. player_injury_events breakdown
        event_stats = conn.execute(text("""
            SELECT
                COUNT(*) as total_events,
                SUM(weeks_remaining > 0) as active_events,
                SUM(weeks_remaining > 0 AND (malus_json IS NULL OR malus_json = '{}')) as active_empty_malus,
                SUM(weeks_remaining > 0 AND malus_json != '{}' AND malus_json IS NOT NULL) as active_with_malus
            FROM player_injury_events
        """)).mappings().first()

        # 3. Sample of recent active events
        sample_events = conn.execute(text("""
            SELECT pie.id, pie.player_id, pie.injury_type_id, pie.weeks_assigned,
                   pie.weeks_remaining, pie.malus_json,
                   pis.status as state_status,
                   it.code as injury_code, it.name as injury_name,
                   it.impact_template_json
            FROM player_injury_events pie
            LEFT JOIN player_injury_state pis ON pis.player_id = pie.player_id
            LEFT JOIN injury_types it ON it.id = pie.injury_type_id
            WHERE pie.weeks_remaining > 0
            ORDER BY pie.id DESC
            LIMIT :lim
        """), {"lim": sample_players}).mappings().all()

        # 4. Injury types with templates
        injury_types = conn.execute(text("""
            SELECT id, code, name,
                   (impact_template_json IS NOT NULL AND impact_template_json != '{}') as has_template,
                   impact_template_json
            FROM injury_types
            LIMIT 20
        """)).mappings().all()

        # 5. gamelist — do game rows have random_seed?
        seed_stats_q = "SELECT COUNT(*) as total, SUM(random_seed IS NOT NULL) as has_seed FROM gamelist"
        if league_year_id:
            seed_stats = conn.execute(text(
                seed_stats_q.replace("FROM gamelist", "FROM gamelist WHERE league_year_id = :ly")
            ), {"ly": league_year_id}).mappings().first()
        else:
            seed_stats = conn.execute(text(seed_stats_q)).mappings().first()

        # 6. What does get_active_injury_malus_bulk return for players with active events?
        malus_sample = []
        if sample_events:
            from services.injuries import get_active_injury_malus_bulk
            pids = list({int(r["player_id"]) for r in sample_events})[:sample_players]
            malus_result = get_active_injury_malus_bulk(conn, pids)
            malus_sample = [
                {"player_id": pid, "malus": malus_result.get(pid, {})}
                for pid in pids
            ]

    return jsonify(
        injury_state_counts=[dict(r) for r in state_counts],
        event_stats=dict(event_stats) if event_stats else {},
        sample_active_events=[dict(r) for r in sample_events],
        injury_types=[dict(r) for r in injury_types],
        gamelist_seed_stats=dict(seed_stats) if seed_stats else {},
        malus_by_player=malus_sample,
    )


@admin_bp.get("/presets")
def admin_presets():
    guard = _require_admin()
    if guard: return guard
    presets = [{"key": k, "label": v["label"], "mode": v["mode"]} for k, v in PRESET_QUERIES.items()]
    return jsonify(presets=presets)

@admin_bp.get("/run_preset")
def admin_run_preset():
    guard = _require_admin()
    if guard: return guard

    key = request.args.get("key")
    p = PRESET_QUERIES.get(key)
    if not p:
        return jsonify(error="preset_not_found"), 404
    return _run_sql_internal(p["sql"], p["mode"], limit=int(os.getenv("ADMIN_MAX_ROWS", "500")), dry_run=False)

@admin_bp.post("/run_sql")
def admin_run_sql():
    guard = _require_admin()
    if guard: return guard

    body = request.get_json(force=True, silent=True) or {}
    sql = (body.get("sql") or "").strip()
    mode = (body.get("mode") or "read").lower()
    limit = max(1, min(int(body.get("limit", 100)), int(os.getenv("ADMIN_MAX_ROWS", "500"))))
    dry_run = bool(body.get("dry_run", True))
    return _run_sql_internal(sql, mode, limit, dry_run)


@admin_bp.post("/clear-caches")
def admin_clear_caches():
    """
    Clear all in-memory caches to force fresh data from the database.

    Use this after making direct database changes to configuration tables
    (level_catch_rates, level_rules, injury_types, etc.) to ensure the
    API returns updated values.

    Response:
    {
        "ok": true,
        "cleared": {
            "game_payload": {"core_tables": true, "level_config": true, ...},
            "rosters": {"tables": true, "player_col_cats": false}
        }
    }

    Example:
        POST /admin/clear-caches
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from services.game_payload import clear_game_payload_caches
        from rosters import clear_rosters_caches
        from gameplanning import clear_gameplanning_caches

        cleared = {
            "game_payload": clear_game_payload_caches(),
            "rosters": clear_rosters_caches(),
            "gameplanning": clear_gameplanning_caches(),
        }

        logging.getLogger("app").info(
            "admin_clear_caches",
            extra={"cleared": cleared}
        )

        return jsonify(ok=True, cleared=cleared)

    except Exception as e:
        logging.exception("admin_clear_caches failed")
        return jsonify(ok=False, error="clear_caches_failed", message=str(e)), 500

# ---------------------------------------------------------------------------
# Rating scale config management
# ---------------------------------------------------------------------------

@admin_bp.post("/rating-config/seed")
def admin_seed_rating_config():
    """
    Compute mean/stddev for every attribute at every level from current
    player data and UPSERT into rating_scale_config.

    POST /admin/rating-config/seed

    Levels with no players (e.g. 1-3 before import) are skipped.
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from services.rating_config import seed_rating_config, invalidate_rating_config_cache

        engine = get_engine()
        with engine.connect() as conn:
            result = seed_rating_config(conn)
            conn.commit()

        invalidate_rating_config_cache()
        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_seed_rating_config failed")
        return jsonify(ok=False, error="seed_failed", message=str(e)), 500


@admin_bp.get("/rating-config")
def admin_get_rating_config():
    """
    Return current rating_scale_config contents.

    GET /admin/rating-config
    GET /admin/rating-config?level=9
    GET /admin/rating-config?ptype=Pitcher

    Response groups by ptype then level_id, each with attribute_key -> {mean, std}.
    """
    guard = _require_admin()
    if guard:
        return guard

    level_id = request.args.get("level", type=int)
    ptype = request.args.get("ptype")

    try:
        from db import get_engine
        from services.rating_config import get_rating_config

        engine = get_engine()
        with engine.connect() as conn:
            config = get_rating_config(conn, level_id=level_id, ptype=ptype)

        # Convert int keys to strings for JSON
        out = {}
        for pt, levels in config.items():
            out[pt] = {str(k): v for k, v in levels.items()}
        return jsonify(ok=True, levels=out)

    except Exception as e:
        logging.exception("admin_get_rating_config failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


@admin_bp.put("/rating-config")
def admin_update_rating_config():
    """
    Update mean_value / std_dev for specific config rows.

    PUT /admin/rating-config
    Body: { "updates": [ { "level_id": 9, "ptype": "Pitcher", "attribute_key": "power_base", "mean_value": 50.0, "std_dev": 15.0 }, ... ] }
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    updates = body.get("updates")
    if not updates or not isinstance(updates, list):
        return jsonify(ok=False, error="missing_updates", message="Body must contain 'updates' list"), 400

    try:
        from db import get_engine
        from services.rating_config import update_config_rows

        engine = get_engine()
        with engine.connect() as conn:
            count = update_config_rows(conn, updates)
            conn.commit()

        return jsonify(ok=True, updated=count)

    except Exception as e:
        logging.exception("admin_update_rating_config failed")
        return jsonify(ok=False, error="update_failed", message=str(e)), 500


@admin_bp.put("/rating-config/levels")
def admin_update_level_config():
    """
    Set mean / std per level + ptype (applied to ALL attributes at that level).

    PUT /admin/rating-config/levels
    Body: { "levels": [
        { "level_id": 9, "ptype": "Pitcher", "mean_value": 50.0, "std_dev": 15.0 },
        { "level_id": 9, "ptype": "Position", "mean_value": 50.0, "std_dev": 15.0 },
        ...
    ]}
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    levels = body.get("levels")
    if not levels or not isinstance(levels, list):
        return jsonify(ok=False, error="missing_levels",
                       message="Body must contain 'levels' list"), 400

    try:
        from db import get_engine
        from services.rating_config import bulk_set_config

        engine = get_engine()
        total = 0
        with engine.connect() as conn:
            for entry in levels:
                level_id = entry.get("level_id")
                ptype = entry.get("ptype")
                mean_val = entry.get("mean_value")
                std_val = entry.get("std_dev")
                if level_id is None or not ptype or mean_val is None or std_val is None:
                    continue
                total += bulk_set_config(conn, int(level_id), ptype, float(mean_val), float(std_val))
            conn.commit()

        return jsonify(ok=True, updated=total)

    except Exception as e:
        logging.exception("admin_update_level_config failed")
        return jsonify(ok=False, error="update_failed", message=str(e)), 500


# NOTE: GET/PUT /admin/rating-config/overall-weights were deleted in the
# weight UI unification. The Weight Calibration profile editor is now the
# single source of truth for all 13 rating types (including pitcher_overall
# and position_overall). Use:
#   GET  /admin/calibration/profiles/<id>     — view profile weights
#   PUT  /admin/calibration/profiles/<id>/weights — edit profile weights
#   POST /admin/calibration/activate/<id>    — activate edited profile


# ---------------------------------------------------------------------------
# Engine diagnostics
# ---------------------------------------------------------------------------

@admin_bp.get("/engine-diagnostics")
def admin_get_engine_diagnostics():
    """
    Return engine simulation diagnostic logs.

    GET /admin/engine-diagnostics?league_year_id=1&season_week=5
    GET /admin/engine-diagnostics?problems_only=1

    Response: { ok: true, diagnostics: [...] }
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from sqlalchemy import text as sa_text
        engine = get_engine()

        league_year_id = request.args.get("league_year_id", type=int)
        season_week = request.args.get("season_week", type=int)
        problems_only = request.args.get("problems_only", "0") == "1"
        limit = min(request.args.get("limit", 100, type=int), 500)

        where_clauses = []
        params = {"lim": limit}

        if league_year_id:
            where_clauses.append("edl.league_year_id = :lyid")
            params["lyid"] = league_year_id
        if season_week:
            where_clauses.append("edl.season_week = :sw")
            params["sw"] = season_week
        if problems_only:
            where_clauses.append(
                "(edl.games_sent != edl.results_received "
                "OR edl.results_received != edl.results_stored "
                "OR edl.missing_game_ids IS NOT NULL "
                "OR edl.error_message IS NOT NULL)"
            )

        where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        with engine.connect() as conn:
            rows = conn.execute(sa_text(f"""
                SELECT edl.id, edl.league_year_id, edl.season_week, edl.subweek,
                       edl.league_level, edl.games_sent, edl.results_received,
                       edl.results_stored, edl.missing_game_ids,
                       edl.error_message, edl.engine_response_ms,
                       edl.created_at
                FROM engine_diagnostic_log edl
                {where_sql}
                ORDER BY edl.created_at DESC
                LIMIT :lim
            """), params).mappings().all()

        import json as _json
        diagnostics = []
        for r in rows:
            missing = r["missing_game_ids"]
            if missing and isinstance(missing, str):
                missing = _json.loads(missing)
            diagnostics.append({
                "id": int(r["id"]),
                "league_year_id": int(r["league_year_id"]),
                "season_week": int(r["season_week"]),
                "subweek": r["subweek"],
                "league_level": int(r["league_level"]) if r["league_level"] else None,
                "games_sent": int(r["games_sent"]),
                "results_received": int(r["results_received"]),
                "results_stored": int(r["results_stored"]),
                "missing_game_ids": missing,
                "error_message": r["error_message"],
                "engine_response_ms": int(r["engine_response_ms"]) if r["engine_response_ms"] else None,
                "created_at": str(r["created_at"]) if r["created_at"] else None,
                "has_problems": (
                    int(r["games_sent"]) != int(r["results_received"])
                    or int(r["results_received"]) != int(r["results_stored"])
                    or missing is not None
                    or r["error_message"] is not None
                ),
            })

        return jsonify(ok=True, diagnostics=diagnostics)

    except Exception as e:
        logging.exception("admin_get_engine_diagnostics failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


# ---------------------------------------------------------------------------
# Stamina recovery configuration
# ---------------------------------------------------------------------------

@admin_bp.get("/stamina-config")
def admin_get_stamina_config():
    """
    Return stamina recovery settings for all levels.

    GET /admin/stamina-config

    Response: { ok: true, levels: [ { league_level, stamina_recovery_per_subweek, ... } ] }
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from sqlalchemy import text as sa_text
        engine = get_engine()
        with engine.connect() as conn:
            rows = conn.execute(sa_text(
                "SELECT league_level, stamina_recovery_per_subweek, "
                "stamina_recovery_pitcher_per_subweek, "
                "durability_mult_iron_man, durability_mult_dependable, "
                "durability_mult_normal, durability_mult_undependable, "
                "durability_mult_tires_easily "
                "FROM level_game_config ORDER BY league_level"
            )).mappings().all()

        levels = [{
            "league_level": int(r["league_level"]),
            "stamina_recovery_per_subweek": float(r["stamina_recovery_per_subweek"]),
            "stamina_recovery_pitcher_per_subweek": float(r["stamina_recovery_pitcher_per_subweek"]),
            "durability_mult_iron_man": float(r["durability_mult_iron_man"]),
            "durability_mult_dependable": float(r["durability_mult_dependable"]),
            "durability_mult_normal": float(r["durability_mult_normal"]),
            "durability_mult_undependable": float(r["durability_mult_undependable"]),
            "durability_mult_tires_easily": float(r["durability_mult_tires_easily"]),
        } for r in rows]

        return jsonify(ok=True, levels=levels)

    except Exception as e:
        logging.exception("admin_get_stamina_config failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


@admin_bp.put("/stamina-config")
def admin_update_stamina_config():
    """
    Update stamina recovery settings per level.

    PUT /admin/stamina-config
    Body: { "levels": [
        {
            "league_level": 9,
            "stamina_recovery_per_subweek": 5.0,
            "durability_mult_iron_man": 1.5,
            "durability_mult_dependable": 1.25,
            "durability_mult_normal": 1.0,
            "durability_mult_undependable": 0.75,
            "durability_mult_tires_easily": 0.5
        }
    ]}
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    levels = body.get("levels")
    if not levels or not isinstance(levels, list):
        return jsonify(ok=False, error="missing_levels",
                       message="Body must contain 'levels' list"), 400

    try:
        from db import get_engine
        from sqlalchemy import text as sa_text
        engine = get_engine()
        count = 0
        with engine.connect() as conn:
            for entry in levels:
                ll = entry.get("league_level")
                if ll is None:
                    continue
                conn.execute(sa_text("""
                    UPDATE level_game_config SET
                        stamina_recovery_per_subweek = :recovery,
                        stamina_recovery_pitcher_per_subweek = :recovery_pitcher,
                        durability_mult_iron_man = :im,
                        durability_mult_dependable = :dep,
                        durability_mult_normal = :norm,
                        durability_mult_undependable = :undep,
                        durability_mult_tires_easily = :te
                    WHERE league_level = :ll
                """), {
                    "ll": int(ll),
                    "recovery": float(entry.get("stamina_recovery_per_subweek", 5.0)),
                    "recovery_pitcher": float(entry.get("stamina_recovery_pitcher_per_subweek", 5.0)),
                    "im": float(entry.get("durability_mult_iron_man", 1.5)),
                    "dep": float(entry.get("durability_mult_dependable", 1.25)),
                    "norm": float(entry.get("durability_mult_normal", 1.0)),
                    "undep": float(entry.get("durability_mult_undependable", 0.75)),
                    "te": float(entry.get("durability_mult_tires_easily", 0.5)),
                })
                count += 1
            conn.commit()

        return jsonify(ok=True, updated=count)

    except Exception as e:
        logging.exception("admin_update_stamina_config failed")
        return jsonify(ok=False, error="update_failed", message=str(e)), 500


# ---------------------------------------------------------------------------
# Gameplan audit
# ---------------------------------------------------------------------------

@admin_bp.get("/gameplan-audit")
def admin_gameplan_audit():
    """
    Audit all teams' gameplan configurations.

    GET /admin/gameplan-audit
    GET /admin/gameplan-audit?org_id=1
    GET /admin/gameplan-audit?level=9
    GET /admin/gameplan-audit?team_id=6

    Returns per-team summary of all gameplan areas with last-updated timestamps
    and configuration details.
    """
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    org_id = request.args.get("org_id", type=int)
    level = request.args.get("level", type=int)
    team_id = request.args.get("team_id", type=int)

    engine = get_engine()

    try:
        with engine.connect() as conn:
            # 1. Get all teams with org/level context
            team_where = []
            team_params = {}
            if org_id:
                team_where.append("t.orgID = :org_id")
                team_params["org_id"] = org_id
            if level:
                team_where.append("t.team_level = :level")
                team_params["level"] = level
            if team_id:
                team_where.append("t.id = :team_id")
                team_params["team_id"] = team_id

            team_filter = (" WHERE " + " AND ".join(team_where)) if team_where else ""

            teams = conn.execute(sa_text(f"""
                SELECT t.id AS team_id, t.team_abbrev, t.team_level,
                       o.id AS org_id, o.org_abbrev,
                       l.league_level AS level_name
                FROM teams t
                JOIN organizations o ON o.id = t.orgID
                JOIN levels l ON l.id = t.team_level
                {team_filter}
                ORDER BY t.team_level DESC, o.org_abbrev
            """), team_params).mappings().all()

            if not teams:
                return jsonify(ok=True, teams=[]), 200

            all_team_ids = [int(t["team_id"]) for t in teams]
            tid_ph = ", ".join(f":t{i}" for i in range(len(all_team_ids)))
            tid_params = {f"t{i}": tid for i, tid in enumerate(all_team_ids)}

            # 2. Defense / position plan (with player names)
            defense_rows = conn.execute(sa_text(f"""
                SELECT tpp.team_id, tpp.position_code, tpp.vs_hand,
                       tpp.player_id, p.firstName, p.lastName,
                       tpp.target_weight, tpp.priority, tpp.locked,
                       tpp.lineup_role, tpp.min_order, tpp.max_order,
                       tpp.updated_at
                FROM team_position_plan tpp
                JOIN simbbPlayers p ON p.id = tpp.player_id
                WHERE tpp.team_id IN ({tid_ph})
                ORDER BY tpp.team_id, tpp.position_code, tpp.priority
            """), tid_params).mappings().all()

            defense_by_team = {}
            defense_updated_by_team = {}
            for r in defense_rows:
                tid = int(r["team_id"])
                defense_by_team.setdefault(tid, []).append({
                    "position_code": r["position_code"],
                    "vs_hand": r["vs_hand"],
                    "player_id": int(r["player_id"]),
                    "player_name": f"{r['firstName']} {r['lastName']}",
                    "target_weight": float(r["target_weight"]),
                    "priority": int(r["priority"]),
                    "locked": bool(r["locked"]),
                    "lineup_role": r.get("lineup_role"),
                    "min_order": r.get("min_order"),
                    "max_order": r.get("max_order"),
                })
                if r["updated_at"]:
                    prev = defense_updated_by_team.get(tid)
                    if not prev or str(r["updated_at"]) > prev:
                        defense_updated_by_team[tid] = str(r["updated_at"])

            # 3. Pitching rotation (with player names)
            rotation_rows = conn.execute(sa_text(f"""
                SELECT tpr.team_id, tpr.rotation_size, tpr.updated_at AS rotation_updated,
                       tprs.slot, tprs.player_id,
                       p.firstName, p.lastName,
                       trs.current_slot, trs.last_game_id, trs.last_updated_at AS state_updated
                FROM team_pitching_rotation tpr
                LEFT JOIN team_pitching_rotation_slots tprs ON tprs.rotation_id = tpr.id
                LEFT JOIN simbbPlayers p ON p.id = tprs.player_id
                LEFT JOIN team_rotation_state trs ON trs.team_id = tpr.team_id
                WHERE tpr.team_id IN ({tid_ph})
                ORDER BY tpr.team_id, tprs.slot
            """), tid_params).mappings().all()

            rotation_by_team = {}
            for r in rotation_rows:
                tid = int(r["team_id"])
                if tid not in rotation_by_team:
                    rotation_by_team[tid] = {
                        "rotation_size": int(r["rotation_size"]),
                        "current_slot": int(r["current_slot"]) if r["current_slot"] is not None else 0,
                        "last_game_id": int(r["last_game_id"]) if r["last_game_id"] else None,
                        "rotation_updated": str(r["rotation_updated"]) if r["rotation_updated"] else None,
                        "state_updated": str(r["state_updated"]) if r["state_updated"] else None,
                        "slots": [],
                    }
                if r["slot"] is not None:
                    rotation_by_team[tid]["slots"].append({
                        "slot": int(r["slot"]),
                        "player_id": int(r["player_id"]),
                        "player_name": f"{r['firstName']} {r['lastName']}",
                    })

            # 4. Bullpen order (with player names)
            bullpen_rows = conn.execute(sa_text(f"""
                SELECT tbo.team_id, tbo.slot, tbo.player_id, tbo.role,
                       p.firstName, p.lastName
                FROM team_bullpen_order tbo
                JOIN simbbPlayers p ON p.id = tbo.player_id
                WHERE tbo.team_id IN ({tid_ph})
                ORDER BY tbo.team_id, tbo.slot
            """), tid_params).mappings().all()

            bullpen_by_team = {}
            for r in bullpen_rows:
                tid = int(r["team_id"])
                bullpen_by_team.setdefault(tid, []).append({
                    "slot": int(r["slot"]),
                    "player_id": int(r["player_id"]),
                    "player_name": f"{r['firstName']} {r['lastName']}",
                    "role": r["role"],
                })

            # 5. Team strategy
            strategy_rows = conn.execute(sa_text(f"""
                SELECT ts.team_id, ts.outfield_spacing, ts.infield_spacing,
                       ts.bullpen_cutoff, ts.bullpen_priority,
                       ts.emergency_pitcher_id, ts.intentional_walk_list,
                       ts.updated_at,
                       ep.firstName AS ep_first, ep.lastName AS ep_last
                FROM team_strategy ts
                LEFT JOIN simbbPlayers ep ON ep.id = ts.emergency_pitcher_id
                WHERE ts.team_id IN ({tid_ph})
            """), tid_params).mappings().all()

            strategy_by_team = {}
            for r in strategy_rows:
                import json as _json
                tid = int(r["team_id"])
                iwl = r["intentional_walk_list"]
                if iwl and isinstance(iwl, str):
                    try:
                        iwl = _json.loads(iwl)
                    except Exception:
                        iwl = []
                strategy_by_team[tid] = {
                    "outfield_spacing": r["outfield_spacing"],
                    "infield_spacing": r["infield_spacing"],
                    "bullpen_cutoff": int(r["bullpen_cutoff"]) if r["bullpen_cutoff"] else 100,
                    "bullpen_priority": r["bullpen_priority"],
                    "emergency_pitcher_id": int(r["emergency_pitcher_id"]) if r["emergency_pitcher_id"] else None,
                    "emergency_pitcher_name": f"{r['ep_first']} {r['ep_last']}" if r["ep_first"] else None,
                    "intentional_walk_list": iwl or [],
                    "updated_at": str(r["updated_at"]) if r["updated_at"] else None,
                }

            # 6. Lineup roles
            lineup_rows = conn.execute(sa_text(f"""
                SELECT tlr.team_id, tlr.slot, tlr.role,
                       tlr.locked_player_id, tlr.updated_at,
                       p.firstName, p.lastName
                FROM team_lineup_roles tlr
                LEFT JOIN simbbPlayers p ON p.id = tlr.locked_player_id
                WHERE tlr.team_id IN ({tid_ph})
                ORDER BY tlr.team_id, tlr.slot
            """), tid_params).mappings().all()

            lineup_by_team = {}
            lineup_updated_by_team = {}
            for r in lineup_rows:
                tid = int(r["team_id"])
                lineup_by_team.setdefault(tid, []).append({
                    "slot": int(r["slot"]),
                    "role": r["role"],
                    "locked_player_id": int(r["locked_player_id"]) if r["locked_player_id"] else None,
                    "locked_player_name": f"{r['firstName']} {r['lastName']}" if r["firstName"] else None,
                })
                if r["updated_at"]:
                    prev = lineup_updated_by_team.get(tid)
                    if not prev or str(r["updated_at"]) > prev:
                        lineup_updated_by_team[tid] = str(r["updated_at"])

            # 7. Player strategy counts per team (summary, not full dump)
            strat_rows = conn.execute(sa_text(f"""
                SELECT c.current_level, t.id AS team_id,
                       COUNT(*) AS strategy_count,
                       SUM(CASE WHEN ps.usage_preference != 'normal' THEN 1 ELSE 0 END) AS custom_usage,
                       SUM(CASE WHEN ps.plate_approach != 'normal' THEN 1 ELSE 0 END) AS custom_plate,
                       SUM(CASE WHEN ps.pitching_approach != 'normal' THEN 1 ELSE 0 END) AS custom_pitching,
                       SUM(CASE WHEN ps.baserunning_approach != 'normal' THEN 1 ELSE 0 END) AS custom_baserunning
                FROM playerStrategies ps
                JOIN contracts c ON c.playerID = ps.playerID AND c.isActive = 1
                JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
                JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
                JOIN teams t ON t.orgID = cts.orgID AND t.team_level = c.current_level
                WHERE t.id IN ({tid_ph})
                GROUP BY t.id
            """), tid_params).mappings().all()

            strat_summary_by_team = {}
            for r in strat_rows:
                strat_summary_by_team[int(r["team_id"])] = {
                    "total_strategies": int(r["strategy_count"]),
                    "custom_usage_preference": int(r["custom_usage"]),
                    "custom_plate_approach": int(r["custom_plate"]),
                    "custom_pitching_approach": int(r["custom_pitching"]),
                    "custom_baserunning_approach": int(r["custom_baserunning"]),
                }

        # Assemble per-team response
        result = []
        for t in teams:
            tid = int(t["team_id"])
            defense = defense_by_team.get(tid, [])
            rotation = rotation_by_team.get(tid)
            bullpen = bullpen_by_team.get(tid, [])
            strategy = strategy_by_team.get(tid)
            lineup = lineup_by_team.get(tid, [])
            strat_summary = strat_summary_by_team.get(tid)

            # Compute completeness flags
            has_defense = len(defense) > 0
            has_rotation = rotation is not None and len(rotation.get("slots", [])) > 0
            has_bullpen = len(bullpen) > 0
            has_strategy = strategy is not None
            has_lineup_roles = len(lineup) > 0
            has_player_strategies = strat_summary is not None and strat_summary["total_strategies"] > 0

            # Most recent update across all gameplan areas
            timestamps = [
                defense_updated_by_team.get(tid),
                rotation["rotation_updated"] if rotation else None,
                strategy["updated_at"] if strategy else None,
                lineup_updated_by_team.get(tid),
            ]
            valid_ts = [ts for ts in timestamps if ts]
            most_recent_update = max(valid_ts) if valid_ts else None

            result.append({
                "team_id": tid,
                "team_abbrev": t["team_abbrev"],
                "team_level": int(t["team_level"]),
                "level_name": t["level_name"],
                "org_id": int(t["org_id"]),
                "org_abbrev": t["org_abbrev"],
                "most_recent_update": most_recent_update,
                "completeness": {
                    "defense": has_defense,
                    "rotation": has_rotation,
                    "bullpen": has_bullpen,
                    "team_strategy": has_strategy,
                    "lineup_roles": has_lineup_roles,
                    "player_strategies": has_player_strategies,
                },
                "defense": {
                    "assignments": defense,
                    "position_count": len(set(d["position_code"] for d in defense)),
                    "last_updated": defense_updated_by_team.get(tid),
                },
                "rotation": rotation or {"rotation_size": 0, "slots": [], "current_slot": 0},
                "bullpen": {
                    "pitchers": bullpen,
                    "pitcher_count": len(bullpen),
                },
                "team_strategy": strategy,
                "lineup_roles": {
                    "slots": lineup,
                    "last_updated": lineup_updated_by_team.get(tid),
                },
                "player_strategies": strat_summary or {
                    "total_strategies": 0,
                    "custom_usage_preference": 0,
                    "custom_plate_approach": 0,
                    "custom_pitching_approach": 0,
                    "custom_baserunning_approach": 0,
                },
            })

        return jsonify(ok=True, teams=result, count=len(result)), 200

    except Exception as e:
        logging.exception("admin_gameplan_audit failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


@admin_bp.get("/gameplan-audit/roster")
def admin_gameplan_roster():
    """Return active roster for a team (for populating editor dropdowns)."""
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    team_id = request.args.get("team_id", type=int)
    if not team_id:
        return jsonify(ok=False, error="missing_param", message="team_id required"), 400

    engine = get_engine()
    try:
        with engine.connect() as conn:
            rows = conn.execute(sa_text("""
                SELECT p.id, p.firstName, p.lastName, p.ptype
                FROM simbbPlayers p
                JOIN contracts c ON c.playerID = p.id AND c.isActive = 1
                JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
                JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
                JOIN teams t ON t.orgID = cts.orgID AND t.team_level = c.current_level
                WHERE t.id = :tid
                ORDER BY p.ptype, p.lastName, p.firstName
            """), {"tid": team_id}).mappings().all()

        players = [{"id": int(r["id"]), "name": f"{r['firstName']} {r['lastName']}",
                     "ptype": r["ptype"]} for r in rows]
        return jsonify(ok=True, team_id=team_id, players=players)

    except Exception as e:
        logging.exception("admin_gameplan_roster failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


@admin_bp.get("/gameplan-audit/player-strategies")
def admin_gameplan_player_strategies():
    """
    Return full player strategy details for a specific team.

    GET /admin/gameplan-audit/player-strategies?team_id=6

    This is a separate endpoint to avoid bloating the main audit response
    with per-player detail for every team.
    """
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    team_id = request.args.get("team_id", type=int)
    if not team_id:
        return jsonify(ok=False, error="missing_param",
                       message="team_id is required"), 400

    engine = get_engine()

    try:
        with engine.connect() as conn:
            rows = conn.execute(sa_text("""
                SELECT ps.playerID, ps.orgID,
                       p.firstName, p.lastName, p.ptype,
                       ps.plate_approach, ps.pitching_approach,
                       ps.baserunning_approach, ps.usage_preference,
                       ps.stealfreq, ps.pickofffreq,
                       ps.pitchchoices, ps.pitchpull, ps.pulltend
                FROM playerStrategies ps
                JOIN simbbPlayers p ON p.id = ps.playerID
                JOIN contracts c ON c.playerID = ps.playerID AND c.isActive = 1
                JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
                JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
                JOIN teams t ON t.orgID = cts.orgID AND t.team_level = c.current_level
                WHERE t.id = :tid
                ORDER BY p.ptype, p.lastName, p.firstName
            """), {"tid": team_id}).mappings().all()

        import json as _json
        strategies = []
        for r in rows:
            pc = r["pitchchoices"]
            if pc and isinstance(pc, str):
                try:
                    pc = _json.loads(pc)
                except Exception:
                    pc = None
            strategies.append({
                "player_id": int(r["playerID"]),
                "player_name": f"{r['firstName']} {r['lastName']}",
                "ptype": r["ptype"],
                "plate_approach": r["plate_approach"] or "normal",
                "pitching_approach": r["pitching_approach"] or "normal",
                "baserunning_approach": r["baserunning_approach"] or "normal",
                "usage_preference": r["usage_preference"] or "normal",
                "stealfreq": float(r["stealfreq"]) if r["stealfreq"] is not None else 1.87,
                "pickofffreq": float(r["pickofffreq"]) if r["pickofffreq"] is not None else 1.0,
                "pitchchoices": pc,
                "pitchpull": int(r["pitchpull"]) if r["pitchpull"] is not None else None,
                "pulltend": r["pulltend"] or None,
            })

        return jsonify(ok=True, team_id=team_id, strategies=strategies, count=len(strategies)), 200

    except Exception as e:
        logging.exception("admin_gameplan_player_strategies failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


# ---------------------------------------------------------------------------
# Growth curves management
# ---------------------------------------------------------------------------

@admin_bp.get("/growth-curves")
def admin_get_growth_curves():
    """
    Return all growth_curves rows grouped by grade.

    GET /admin/growth-curves
    GET /admin/growth-curves?grade=A

    Response: { ok: true, grades: ["A+","A",...], curves: { "A+": [{age, prog_min, prog_mode, prog_max}, ...], ... } }
    """
    guard = _require_admin()
    if guard:
        return guard

    grade_filter = request.args.get("grade")

    try:
        from db import get_engine

        engine = get_engine()
        with engine.connect() as conn:
            query = "SELECT grade, age, prog_min, prog_mode, prog_max FROM growth_curves"
            params = {}
            if grade_filter:
                query += " WHERE grade = :grade"
                params["grade"] = grade_filter
            query += " ORDER BY grade, age"
            rows = conn.execute(text(query), params).mappings().all()

        curves = {}
        for r in rows:
            g = r["grade"]
            if g not in curves:
                curves[g] = []
            curves[g].append({
                "age": int(r["age"]),
                "prog_min": float(r["prog_min"]),
                "prog_mode": float(r["prog_mode"]),
                "prog_max": float(r["prog_max"]),
            })

        return jsonify(ok=True, grades=sorted(curves.keys()), curves=curves)

    except Exception as e:
        logging.exception("admin_get_growth_curves failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


@admin_bp.put("/growth-curves")
def admin_update_growth_curves():
    """
    Bulk update growth_curves rows.

    PUT /admin/growth-curves
    Body: { "updates": [ { "grade": "A+", "age": 20, "prog_min": 1.0, "prog_mode": 3.0, "prog_max": 5.0 }, ... ] }
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    updates = body.get("updates")
    if not updates or not isinstance(updates, list):
        return jsonify(ok=False, error="missing_updates", message="Body must contain 'updates' list"), 400

    try:
        from db import get_engine

        engine = get_engine()
        count = 0
        with engine.connect() as conn:
            for entry in updates:
                grade = entry.get("grade")
                age = entry.get("age")
                prog_min = entry.get("prog_min")
                prog_mode = entry.get("prog_mode")
                prog_max = entry.get("prog_max")
                if grade is None or age is None:
                    continue
                conn.execute(
                    text("""
                        UPDATE growth_curves
                        SET prog_min = :prog_min, prog_mode = :prog_mode, prog_max = :prog_max
                        WHERE grade = :grade AND age = :age
                    """),
                    {"grade": grade, "age": int(age),
                     "prog_min": float(prog_min), "prog_mode": float(prog_mode), "prog_max": float(prog_max)},
                )
                count += 1
            conn.commit()

        return jsonify(ok=True, updated=count)

    except Exception as e:
        logging.exception("admin_update_growth_curves failed")
        return jsonify(ok=False, error="update_failed", message=str(e)), 500


@admin_bp.post("/migrations/fix-amateur-contracts")
def admin_fix_amateur_contracts():
    """
    Fix HS/College contract years and current_year for class year derivation.

    POST /admin/migrations/fix-amateur-contracts

    Moves 18yo USA players from College to HS, sets correct years/current_year
    based on age, and rebuilds contractDetails + contractTeamShare.
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from migrations.fix_amateur_contract_years import migrate_amateur_contract_years

        engine = get_engine()
        result = migrate_amateur_contract_years(engine)
        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_fix_amateur_contracts failed")
        return jsonify(ok=False, error="migration_failed", message=str(e)), 500


@admin_bp.post("/migrations/add-recruiting-columns")
def admin_add_recruiting_columns():
    """
    Add signing_tendency + recruit_stars columns and backfill.

    POST /admin/migrations/add-recruiting-columns
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from migrations.add_recruiting_columns import migrate_add_recruiting_columns

        engine = get_engine()
        result = migrate_add_recruiting_columns(engine)
        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_add_recruiting_columns failed")
        return jsonify(ok=False, error="migration_failed", message=str(e)), 500


@admin_bp.post("/migrations/add-ncaa-tournament")
def admin_add_ncaa_tournament():
    """
    Create playoff_seeds (if missing) and add the multi-stage tracking columns
    to cws_bracket for the 64-team NCAA college postseason.  Idempotent.

    POST /admin/migrations/add-ncaa-tournament
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from migrations.add_ncaa_tournament import migrate_add_ncaa_tournament

        engine = get_engine()
        result = migrate_add_ncaa_tournament(engine)
        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_add_ncaa_tournament failed")
        return jsonify(ok=False, error="migration_failed", message=str(e)), 500


@admin_bp.post("/debug/cancel-orphan-auction/<int:player_id>")
def admin_cancel_orphan_auction(player_id):
    """
    Cancel any active auction for a player who already has an active held contract.
    POST /admin/debug/cancel-orphan-auction/52480
    """
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    engine = get_engine()
    try:
        with engine.begin() as conn:
            # Check if player has an active held contract
            held = conn.execute(sa_text("""
                SELECT c.id, c.current_level, o.org_abbrev
                FROM contracts c
                JOIN contractDetails cd ON cd.contractID = c.id
                JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
                JOIN organizations o ON o.id = cts.orgID
                WHERE c.playerID = :pid AND c.isFinished = 0 AND cts.isHolder = 1
                LIMIT 1
            """), {"pid": player_id}).mappings().first()

            if not held:
                return jsonify(ok=False, error="no_active_contract",
                               message="Player has no active held contract — auction may be legitimate"), 400

            # Find and cancel active auctions
            active = conn.execute(sa_text("""
                SELECT id, phase FROM fa_auction
                WHERE player_id = :pid AND phase IN ('open', 'listening', 'finalize')
            """), {"pid": player_id}).mappings().all()

            if not active:
                return jsonify(ok=True, message="No active auctions found", cancelled=0)

            cancelled_ids = [a["id"] for a in active]
            ph = ", ".join(f":a{i}" for i in range(len(cancelled_ids)))
            a_params = {f"a{i}": aid for i, aid in enumerate(cancelled_ids)}
            conn.execute(sa_text(
                f"UPDATE fa_auction SET phase = 'completed', winning_offer_id = NULL "
                f"WHERE id IN ({ph})"
            ), a_params)
            conn.execute(sa_text(
                f"UPDATE fa_auction_offers SET status = 'lost' "
                f"WHERE auction_id IN ({ph}) AND status = 'active'"
            ), a_params)

            return jsonify(
                ok=True,
                message=f"Cancelled {len(cancelled_ids)} orphan auction(s)",
                cancelled_auction_ids=cancelled_ids,
                player_held_by=held["org_abbrev"],
                contract_id=held["id"],
            )

    except Exception as e:
        logging.exception("cancel_orphan_auction failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.get("/debug/player-state/<int:player_id>")
def admin_debug_player_state(player_id):
    """
    Diagnostic view of a player's full contract, auction, and transaction state.
    GET /admin/debug/player-state/52480
    """
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    engine = get_engine()
    try:
        with engine.connect() as conn:
            # Player bio
            player = conn.execute(sa_text(
                "SELECT id, firstName, lastName, ptype, age FROM simbbPlayers WHERE id = :pid"
            ), {"pid": player_id}).mappings().first()
            if not player:
                return jsonify(ok=False, error="player_not_found"), 404

            # All contracts
            contracts = conn.execute(sa_text("""
                SELECT c.id, c.years, c.current_year, c.current_level,
                       c.isFinished, c.isExtension, c.isBuyout, c.onIR,
                       c.signingOrg, c.leagueYearSigned, c.bonus
                FROM contracts c
                WHERE c.playerID = :pid
                ORDER BY c.id DESC
            """), {"pid": player_id}).mappings().all()

            # Shares for all contracts in one query
            contract_shares = {}
            cids = [c["id"] for c in contracts]
            if cids:
                ph = ", ".join(f":c{i}" for i in range(len(cids)))
                c_params = {f"c{i}": cid for i, cid in enumerate(cids)}
                share_rows = conn.execute(sa_text(f"""
                    SELECT cd.contractID, cd.id AS detail_id, cd.year, cd.salary,
                           cts.orgID, cts.isHolder, cts.salary_share,
                           o.org_abbrev
                    FROM contractDetails cd
                    JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id
                    JOIN organizations o ON o.id = cts.orgID
                    WHERE cd.contractID IN ({ph})
                    ORDER BY cd.contractID, cd.year, cts.orgID
                """), c_params).mappings().all()
                for s in share_rows:
                    d = dict(s)
                    cid = d.pop("contractID")
                    contract_shares.setdefault(cid, []).append(d)

            # Active auctions
            auctions = conn.execute(sa_text("""
                SELECT a.id, a.phase, a.league_year_id, a.entered_week,
                       a.phase_started_week, a.winning_offer_id,
                       a.min_aav, a.war_at_entry
                FROM fa_auction a
                WHERE a.player_id = :pid
                ORDER BY a.id DESC
            """), {"pid": player_id}).mappings().all()

            # Offers for all auctions in one query
            auction_offers = {}
            aids = [a["id"] for a in auctions]
            if aids:
                ph = ", ".join(f":a{i}" for i in range(len(aids)))
                a_params = {f"a{i}": aid for i, aid in enumerate(aids)}
                offer_rows = conn.execute(sa_text(f"""
                    SELECT ao.auction_id, ao.id, ao.org_id, ao.years, ao.aav,
                           ao.bonus, ao.total_value, ao.status, o.org_abbrev
                    FROM fa_auction_offers ao
                    JOIN organizations o ON o.id = ao.org_id
                    WHERE ao.auction_id IN ({ph})
                    ORDER BY ao.auction_id, ao.total_value DESC
                """), a_params).mappings().all()
                for o in offer_rows:
                    d = dict(o)
                    aid = d.pop("auction_id")
                    auction_offers.setdefault(aid, []).append(d)

            # Demands
            demands = conn.execute(sa_text("""
                SELECT id, demand_type, min_aav, min_years, max_years,
                       war_snapshot, league_year_id
                FROM player_demands
                WHERE player_id = :pid
                ORDER BY id DESC
            """), {"pid": player_id}).mappings().all()

            # Recent transaction log entries
            tx_logs = conn.execute(sa_text("""
                SELECT id, transaction_type, primary_org_id, secondary_org_id,
                       contract_id, player_id, details, notes,
                       executed_at, executed_by
                FROM transaction_log
                WHERE player_id = :pid
                ORDER BY id DESC
                LIMIT 20
            """), {"pid": player_id}).mappings().all()

            # Waiver claims
            waivers = []
            try:
                waivers = conn.execute(sa_text("""
                    SELECT * FROM waiver_claims WHERE player_id = :pid ORDER BY id DESC
                """), {"pid": player_id}).mappings().all()
                waivers = [dict(w) for w in waivers]
            except Exception:
                pass

        # Serialize
        import json
        def _ser(obj):
            from datetime import datetime
            from decimal import Decimal
            if isinstance(obj, Decimal):
                return float(obj)
            if isinstance(obj, datetime):
                return obj.isoformat()
            if isinstance(obj, bytes):
                return obj.decode("utf-8", errors="replace")
            return str(obj)

        return jsonify(
            ok=True,
            player=dict(player),
            contracts=[{**dict(c), "shares": contract_shares.get(c["id"], [])}
                       for c in contracts],
            auctions=[{**dict(a), "offers": auction_offers.get(a["id"], [])}
                      for a in auctions],
            demands=[dict(d) for d in demands],
            waivers=waivers,
            transaction_log=[
                {**{k: _ser(v) if not isinstance(v, (int, str, type(None))) else v
                    for k, v in dict(t).items()},
                 "details": json.loads(t["details"]) if t["details"] and isinstance(t["details"], str) else t["details"]}
                for t in tx_logs
            ],
        )

    except Exception as e:
        logging.exception("debug_player_state failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.post("/migrations/add-waiver-tables")
def admin_add_waiver_tables():
    """
    Create waiver wire tables and extend transaction_log enum.

    POST /admin/migrations/add-waiver-tables
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from migrations.add_waiver_tables import migrate_add_waiver_tables

        engine = get_engine()
        result = migrate_add_waiver_tables(engine)
        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_add_waiver_tables failed")
        return jsonify(ok=False, error="migration_failed", message=str(e)), 500


@admin_bp.post("/populate-college-orgs")
def admin_populate_college_orgs():
    """
    Generate players and college contracts for specific org IDs.

    POST /admin/populate-college-orgs
    Body: {
        "org_ids": [341, 342],
        "pitchers_per_org": 17,
        "batters_per_org": 17
    }
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    org_ids = body.get("org_ids")
    if not org_ids or not isinstance(org_ids, list):
        return jsonify(ok=False, error="missing_params",
                       message="org_ids (list of ints) is required"), 400

    try:
        from seeding.amateur_contracts_seed import populate_college_orgs
        from db import get_engine

        result = populate_college_orgs(
            org_ids=[int(o) for o in org_ids],
            pitchers_per_org=int(body.get("pitchers_per_org", 17)),
            batters_per_org=int(body.get("batters_per_org", 17)),
            engine=get_engine(),
        )
        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_populate_college_orgs failed")
        return jsonify(ok=False, error="populate_failed", message=str(e)), 500


# ---------------------------------------------------------------------------
# Schedule generator endpoints
# ---------------------------------------------------------------------------

@admin_bp.get("/schedule/report")
def admin_schedule_report():
    """
    Summary of existing schedules across all levels and seasons.

    GET /admin/schedule/report
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from services.schedule_generator import _get_tables, schedule_report

        engine = get_engine()
        tables = _get_tables(engine)
        with engine.connect() as conn:
            report = schedule_report(conn, tables)

        return jsonify(ok=True, **report)

    except Exception as e:
        logging.exception("admin_schedule_report failed")
        return jsonify(ok=False, error="report_failed", message=str(e)), 500


@admin_bp.get("/schedule/validate")
def admin_schedule_validate():
    """
    Validate prerequisites for schedule generation.

    GET /admin/schedule/validate?league_year=2027&league_level=9
    """
    guard = _require_admin()
    if guard:
        return guard

    league_year = request.args.get("league_year", type=int)
    league_level = request.args.get("league_level", type=int)

    if not league_year or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year and league_level are required"), 400

    try:
        from db import get_engine
        from services.schedule_generator import (
            _get_tables, _resolve_season_id, validate_schedule_generation,
        )

        engine = get_engine()
        tables = _get_tables(engine)
        with engine.connect() as conn:
            season_id = _resolve_season_id(conn, tables, league_year)
            result = validate_schedule_generation(conn, tables, season_id, league_level)

        return jsonify(ok=True, **result)

    except ValueError as e:
        return jsonify(ok=False, error="validation_error", message=str(e)), 400
    except Exception as e:
        logging.exception("admin_schedule_validate failed")
        return jsonify(ok=False, error="validate_failed", message=str(e)), 500


@admin_bp.post("/schedule/generate")
def admin_schedule_generate():
    """
    Generate a schedule for the given level and year.

    POST /admin/schedule/generate
    Body: { "league_year": 2027, "league_level": 9, "start_week": 1, "seed": null, "clear_existing": false }
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    league_year = body.get("league_year")
    league_level = body.get("league_level")
    start_week = body.get("start_week", 1)
    seed = body.get("seed")
    clear_existing = bool(body.get("clear_existing", False))

    if not league_year or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year and league_level are required"), 400

    try:
        from db import get_engine
        from services.schedule_generator import (
            LEVEL_MLB, LEVEL_COLLEGE, MINOR_LEVELS,
            generate_mlb_schedule,
            generate_college_schedule,
            generate_minor_league_schedule,
        )

        engine = get_engine()
        league_level = int(league_level)

        if league_level == LEVEL_MLB:
            result = generate_mlb_schedule(
                engine, int(league_year), seed=seed, clear_existing=clear_existing,
            )
        elif league_level == LEVEL_COLLEGE:
            result = generate_college_schedule(
                engine, int(league_year), start_week=int(start_week),
                seed=seed, clear_existing=clear_existing,
            )
        elif league_level in MINOR_LEVELS:
            result = generate_minor_league_schedule(
                engine, int(league_year), level=league_level,
                start_week=int(start_week), seed=seed,
                clear_existing=clear_existing,
            )
        else:
            return jsonify(ok=False, error="invalid_level",
                           message="Level %d is not supported" % league_level), 400

        return jsonify(ok=True, **result)

    except ValueError as e:
        return jsonify(ok=False, error="generation_error", message=str(e)), 400
    except RuntimeError as e:
        from services.schedule_generator import ScheduleTimeout
        if isinstance(e, ScheduleTimeout):
            return jsonify(ok=False, error="generation_timeout", message=str(e)), 504
        return jsonify(ok=False, error="generation_failed", message=str(e)), 500
    except Exception as e:
        logging.exception("admin_schedule_generate failed")
        return jsonify(ok=False, error="schedule_generate_failed", message=str(e)), 500


@admin_bp.post("/schedule/clear")
def admin_schedule_clear():
    """
    Clear an existing schedule for a given level and year.

    POST /admin/schedule/clear
    Body: { "league_year": 2027, "league_level": 9 }
    """
    guard = _require_admin()
    if guard:
        return guard

    if not _writes_allowed():
        return jsonify(ok=False, error="write_disabled"), 403

    body = request.get_json(force=True, silent=True) or {}
    league_year = body.get("league_year")
    league_level = body.get("league_level")

    if not league_year or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year and league_level are required"), 400

    try:
        from db import get_engine
        from services.schedule_generator import (
            _get_tables, _resolve_season_id, _clear_existing_schedule,
        )

        engine = get_engine()
        tables = _get_tables(engine)
        with engine.begin() as conn:
            season_id = _resolve_season_id(conn, tables, int(league_year))
            deleted = _clear_existing_schedule(conn, tables, season_id, int(league_level))

        return jsonify(ok=True, deleted=deleted)

    except ValueError as e:
        return jsonify(ok=False, error="clear_error", message=str(e)), 400
    except Exception as e:
        logging.exception("admin_schedule_clear failed")
        return jsonify(ok=False, error="clear_failed", message=str(e)), 500


@admin_bp.post("/schedule/add-series")
def admin_schedule_add_series():
    """
    Insert a single series into the schedule.

    POST /admin/schedule/add-series
    Body: { "league_year": 2027, "league_level": 9, "home_team_id": 1, "away_team_id": 5, "week": 53, "games": 4 }
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    league_year = body.get("league_year")
    league_level = body.get("league_level")
    home_team_id = body.get("home_team_id")
    away_team_id = body.get("away_team_id")
    week = body.get("week")
    games = body.get("games", 3)

    missing = []
    if not league_year: missing.append("league_year")
    if not league_level: missing.append("league_level")
    if not home_team_id: missing.append("home_team_id")
    if not away_team_id: missing.append("away_team_id")
    if not week: missing.append("week")
    if missing:
        return jsonify(ok=False, error="missing_params",
                       message="Missing: %s" % ", ".join(missing)), 400

    try:
        from db import get_engine
        from services.schedule_generator import add_series

        engine = get_engine()
        result = add_series(
            engine, int(league_year), int(league_level),
            int(home_team_id), int(away_team_id), int(week), int(games),
        )

        return jsonify(ok=True, **result)

    except ValueError as e:
        return jsonify(ok=False, error="add_series_error", message=str(e)), 400
    except Exception as e:
        logging.exception("admin_schedule_add_series failed")
        return jsonify(ok=False, error="add_series_failed", message=str(e)), 500


@admin_bp.post("/schedule/swap-ooc")
def admin_schedule_swap_ooc():
    """
    Swap OOC opponents so two specified teams play each other instead.

    POST /admin/schedule/swap-ooc
    Body: {
        "team_a_id": 101,
        "team_b_id": 202,
        "season_week": 3,
        "season_subweek": "a"
    }

    If team A plays X and team B plays Y in that slot, after the swap:
    - team A plays team B
    - team X plays team Y
    """
    guard = _require_admin()
    if guard:
        return guard

    if not _writes_allowed():
        return jsonify(ok=False, error="write_disabled"), 403

    body = request.get_json(force=True, silent=True) or {}
    team_a_id = body.get("team_a_id")
    team_b_id = body.get("team_b_id")
    season_week = body.get("season_week")
    season_subweek = body.get("season_subweek")

    missing = []
    if not team_a_id:
        missing.append("team_a_id")
    if not team_b_id:
        missing.append("team_b_id")
    if season_week is None:
        missing.append("season_week")
    if not season_subweek:
        missing.append("season_subweek")
    if missing:
        return jsonify(ok=False, error="missing_params",
                       message="Missing: %s" % ", ".join(missing)), 400

    team_a_id = int(team_a_id)
    team_b_id = int(team_b_id)
    season_week = int(season_week)

    if team_a_id == team_b_id:
        return jsonify(ok=False, error="same_team",
                       message="team_a_id and team_b_id must be different"), 400

    try:
        from db import get_engine
        from sqlalchemy import text as sa_text

        engine = get_engine()

        with engine.begin() as conn:
            # Find both teams' games in this (week, subweek)
            rows = conn.execute(
                sa_text("""
                    SELECT id, home_team, away_team, is_conference
                    FROM gamelist
                    WHERE season_week = :week
                      AND season_subweek = :subweek
                      AND (home_team IN (:ta, :tb) OR away_team IN (:ta, :tb))
                """),
                {"week": season_week, "subweek": season_subweek,
                 "ta": team_a_id, "tb": team_b_id},
            ).fetchall()

            # Find game for team A and game for team B
            game_a = None
            game_b = None
            for r in rows:
                row = dict(r._mapping)
                if row["home_team"] == team_a_id or row["away_team"] == team_a_id:
                    game_a = row
                if row["home_team"] == team_b_id or row["away_team"] == team_b_id:
                    game_b = row

            if not game_a:
                return jsonify(ok=False, error="no_game",
                               message="Team %d has no game in week %d subweek %s"
                               % (team_a_id, season_week, season_subweek)), 404
            if not game_b:
                return jsonify(ok=False, error="no_game",
                               message="Team %d has no game in week %d subweek %s"
                               % (team_b_id, season_week, season_subweek)), 404

            # If they already play each other, nothing to do
            if game_a["id"] == game_b["id"]:
                return jsonify(ok=True, message="Teams already play each other in this slot",
                               swapped=False)

            # Both must be OOC
            if game_a.get("is_conference"):
                return jsonify(ok=False, error="conference_game",
                               message="Team %d's game is a conference game — cannot swap"
                               % team_a_id), 400
            if game_b.get("is_conference"):
                return jsonify(ok=False, error="conference_game",
                               message="Team %d's game is a conference game — cannot swap"
                               % team_b_id), 400

            # Check neither game has results
            played = conn.execute(
                sa_text("""
                    SELECT game_id FROM game_results
                    WHERE game_id IN (:ga, :gb)
                """),
                {"ga": game_a["id"], "gb": game_b["id"]},
            ).fetchall()
            if played:
                return jsonify(ok=False, error="already_played",
                               message="Cannot swap — one or both games already have results"), 400

            # Determine opponents
            opp_a = (game_a["away_team"] if game_a["home_team"] == team_a_id
                     else game_a["home_team"])
            opp_b = (game_b["away_team"] if game_b["home_team"] == team_b_id
                     else game_b["home_team"])

            # Swap: game_a becomes team_a vs team_b, game_b becomes opp_a vs opp_b
            # Preserve home/away: team_a keeps home/away status from game_a,
            # opp_a keeps home/away status from game_a's opponent slot
            if game_a["home_team"] == team_a_id:
                new_a_home, new_a_away = team_a_id, team_b_id
            else:
                new_a_home, new_a_away = team_b_id, team_a_id

            if game_b["home_team"] == team_b_id:
                # opp_b was away in game_b, so opp_a takes the away slot
                new_b_home, new_b_away = opp_b, opp_a
            else:
                new_b_home, new_b_away = opp_a, opp_b

            conn.execute(
                sa_text("UPDATE gamelist SET home_team = :h, away_team = :a WHERE id = :id"),
                {"h": new_a_home, "a": new_a_away, "id": game_a["id"]},
            )
            conn.execute(
                sa_text("UPDATE gamelist SET home_team = :h, away_team = :a WHERE id = :id"),
                {"h": new_b_home, "a": new_b_away, "id": game_b["id"]},
            )

        return jsonify(
            ok=True,
            swapped=True,
            game_1={"game_id": game_a["id"], "home": new_a_home, "away": new_a_away},
            game_2={"game_id": game_b["id"], "home": new_b_home, "away": new_b_away},
            week=season_week,
            subweek=season_subweek,
        )

    except Exception as e:
        logging.exception("admin_schedule_swap_ooc failed")
        return jsonify(ok=False, error="swap_failed", message=str(e)), 500


# ── Schedule Viewer endpoints ────────────────────────────────────────

@admin_bp.get("/schedule/viewer")
def admin_schedule_viewer():
    """
    View schedule data with filtering and pagination.

    GET /admin/schedule/viewer?season_year=2027&league_level=9&team_id=1&week_start=1&week_end=10&page=1&page_size=200
    """
    guard = _require_admin()
    if guard:
        return guard

    season_year = request.args.get("season_year", type=int)
    if not season_year:
        return jsonify(ok=False, error="missing_params",
                       message="season_year is required"), 400

    league_level = request.args.get("league_level", type=int)
    team_id = request.args.get("team_id", type=int)
    week_start = request.args.get("week_start", type=int)
    week_end = request.args.get("week_end", type=int)
    page = request.args.get("page", 1, type=int)
    page_size = min(request.args.get("page_size", 200, type=int), 1000)

    try:
        from db import get_engine
        from services.schedule_generator import _get_tables, schedule_viewer

        engine = get_engine()
        tables = _get_tables(engine)
        with engine.connect() as conn:
            result = schedule_viewer(
                conn, tables,
                season_year=season_year,
                league_level=league_level,
                team_id=team_id,
                week_start=week_start,
                week_end=week_end,
                page=page,
                page_size=page_size,
            )

        return jsonify(ok=True, **result)

    except ValueError as e:
        return jsonify(ok=False, error="viewer_error", message=str(e)), 400
    except Exception as e:
        logging.exception("admin_schedule_viewer failed")
        return jsonify(ok=False, error="viewer_failed", message=str(e)), 500


@admin_bp.get("/schedule/quality")
def admin_schedule_quality():
    """
    Schedule quality metrics (games per team, home/away balance).

    GET /admin/schedule/quality?season_year=2027&league_level=9
    """
    guard = _require_admin()
    if guard:
        return guard

    season_year = request.args.get("season_year", type=int)
    league_level = request.args.get("league_level", type=int)

    if not season_year or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="season_year and league_level are required"), 400

    try:
        from db import get_engine
        from services.schedule_generator import _get_tables, schedule_quality_metrics

        engine = get_engine()
        tables = _get_tables(engine)
        with engine.connect() as conn:
            result = schedule_quality_metrics(conn, tables, season_year, league_level)

        return jsonify(ok=True, **result)

    except ValueError as e:
        return jsonify(ok=False, error="quality_error", message=str(e)), 400
    except Exception as e:
        logging.exception("admin_schedule_quality failed")
        return jsonify(ok=False, error="quality_failed", message=str(e)), 500


@admin_bp.put("/schedule/game/<int:game_id>")
def admin_update_game(game_id: int):
    """
    Update a single game in the schedule.

    PUT /admin/schedule/game/123
    Body: { "home_team": 5, "away_team": 10, "season_week": 3, "season_subweek": "b" }
    Only provided fields are updated.
    """
    guard = _require_admin()
    if guard:
        return guard

    if not _writes_allowed():
        return jsonify(ok=False, error="write_disabled"), 403

    body = request.get_json(force=True, silent=True) or {}
    allowed_fields = {"home_team", "away_team", "season_week", "season_subweek", "random_seed"}
    updates = {k: v for k, v in body.items() if k in allowed_fields}

    if not updates:
        return jsonify(ok=False, error="no_updates",
                       message="No valid fields to update"), 400

    try:
        from db import get_engine
        from sqlalchemy import text as sa_text

        engine = get_engine()
        set_clause = ", ".join("%s = :%s" % (k, k) for k in updates)
        updates["game_id"] = game_id

        with engine.begin() as conn:
            result = conn.execute(
                sa_text("UPDATE gamelist SET %s WHERE id = :game_id" % set_clause),
                updates,
            )
            if result.rowcount == 0:
                return jsonify(ok=False, error="not_found",
                               message="Game %d not found" % game_id), 404

        return jsonify(ok=True, updated=game_id)

    except Exception as e:
        logging.exception("admin_update_game failed")
        return jsonify(ok=False, error="update_failed", message=str(e)), 500


def _run_sql_internal(sql: str, mode: str, limit: int, dry_run: bool):
    if not sql:
        return jsonify(error="missing_sql"), 400

    # Guardrails
    if mode == "read":
        if not SQL_READ_ALLOWED.match(sql):
            return jsonify(error="read_only_violation",
                           message="Only SELECT/SHOW/DESCRIBE/EXPLAIN allowed in read mode."), 400
    elif mode == "write":
        if not _writes_allowed():
            return jsonify(error="write_disabled"), 403
        if not (SQL_READ_ALLOWED.match(sql) or SQL_WRITE_ALLOWED.match(sql)):
            return jsonify(error="write_violation", message="Statement type not allowed."), 400
    else:
        return jsonify(error="bad_mode"), 400

    logging.getLogger("app").info(
        "admin_sql",
        extra={"sql_preview": _mask(sql), "mode": mode, "dry_run": dry_run}
    )

    # Enforce LIMIT for SELECTs if missing
    if SQL_SELECT_ONLY.match(sql) and not re.search(r"\bLIMIT\s+\d+\b", sql, flags=re.I):
        sql = f"{sql.rstrip(';')} LIMIT {limit}"

    try:
        engine = getattr(current_app, "engine", None)
        if engine is None:
            return jsonify(error="db_not_configured"), 503

        with engine.connect() as conn:
            if dry_run and SQL_WRITE_ALLOWED.match(sql):
                # EXPLAIN DML when possible
                try:
                    plan = [dict(r._mapping) for r in conn.execute(text(f"EXPLAIN {sql}"))]
                    return jsonify(ok=True, dry_run=True, explain=plan)
                except Exception as e:
                    return jsonify(ok=False, dry_run=True, message=f"EXPLAIN failed: {str(e)}"), 400

            result = conn.execute(text(sql))
            if result.returns_rows:
                rows = [dict(r._mapping) for r in result]
                return jsonify(ok=True, count=len(rows), rows=rows[:limit])
            else:
                return jsonify(ok=True, rowcount=result.rowcount)
    except Exception as e:
        logging.exception("admin_sql_failed")
        return jsonify(ok=False, error="admin_sql_failed", message=str(e)), 500


# ---------------------------------------------------------------------------
# Analytics endpoints
# ---------------------------------------------------------------------------


@admin_bp.get("/players/search")
def admin_players_search():
    """
    Name search over players on active rosters, for admin pickers (awards).

    Query: q (>= 2 chars), league_level (default 9), league_year_id (optional —
    adds the player's most-used fielding position that season), limit (<= 50).
    Returns [{player_id, name, ptype, age, team_id, team_abbrev, primary_pos}].
    """
    guard = _require_admin()
    if guard:
        return guard
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify(ok=True, players=[])
    try:
        level = int(request.args.get("league_level", 9))
        limit = max(1, min(int(request.args.get("limit", 20)), 50))
        lyid = request.args.get("league_year_id")
        lyid = int(lyid) if lyid else None
    except (TypeError, ValueError):
        return jsonify(ok=False, error="bad_request"), 400

    pos_join = ""
    params = {"level": level, "limit": limit,
              "q": f"%{q}%", "qfull": f"%{q.replace(' ', '%')}%"}
    if lyid:
        pos_join = """
            LEFT JOIN (
                SELECT fs.player_id, fs.position_code
                FROM player_fielding_stats fs
                JOIN (SELECT player_id, MAX(games) AS mg FROM player_fielding_stats
                      WHERE league_year_id = :lyid AND position_code <> 'bench'
                      GROUP BY player_id) mx
                  ON mx.player_id = fs.player_id AND mx.mg = fs.games
                WHERE fs.league_year_id = :lyid AND fs.position_code <> 'bench'
                GROUP BY fs.player_id, fs.position_code
            ) pp ON pp.player_id = p.id
        """
        params["lyid"] = lyid
    sql = f"""
        SELECT p.id AS player_id, p.firstName, p.lastName, p.ptype, p.age,
               t.id AS team_id, t.team_abbrev
               {", MIN(pp.position_code) AS primary_pos" if lyid else ", NULL AS primary_pos"}
        FROM contracts c
        JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
        JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
        JOIN teams t ON t.orgID = cts.orgID AND t.team_level = c.current_level
        JOIN simbbPlayers p ON p.id = c.playerID
        {pos_join}
        WHERE c.isActive = 1 AND t.team_level = :level
          AND (p.lastName LIKE :q OR p.firstName LIKE :q
               OR CONCAT(p.firstName, ' ', p.lastName) LIKE :qfull)
        GROUP BY p.id, p.firstName, p.lastName, p.ptype, p.age, t.id, t.team_abbrev
        ORDER BY p.lastName, p.firstName
        LIMIT :limit
    """
    try:
        from db import get_engine
        from sqlalchemy import text as _t
        with get_engine().connect() as conn:
            rows = conn.execute(_t(sql), params).mappings().all()
        return jsonify(ok=True, players=[{
            "player_id": int(r["player_id"]),
            "name": f"{r['firstName']} {r['lastName']}".strip(),
            "ptype": r["ptype"],
            "age": r["age"],
            "team_id": int(r["team_id"]) if r["team_id"] is not None else None,
            "team_abbrev": r["team_abbrev"],
            "primary_pos": r["primary_pos"],
        } for r in rows])
    except Exception as e:
        logging.exception("players_search_failed")
        return jsonify(ok=False, error="search_error", message=str(e)), 500


@admin_bp.get("/analytics/league-years")
def admin_analytics_league_years():
    guard = _require_admin()
    if guard:
        return guard
    try:
        from db import get_engine
        from services.analytics import get_league_years
        engine = get_engine()
        with engine.connect() as conn:
            data = get_league_years(conn)
        return jsonify(ok=True, league_years=data)
    except Exception as e:
        logging.exception("analytics_league_years_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/teams")
def admin_analytics_teams():
    guard = _require_admin()
    if guard:
        return guard
    try:
        from db import get_engine
        from sqlalchemy import text as sa_text
        engine = get_engine()
        with engine.connect() as conn:
            rows = conn.execute(sa_text(
                "SELECT id, team_abbrev, team_level FROM teams ORDER BY team_level, team_abbrev"
            )).mappings().all()
        teams = [{"id": int(r["id"]), "team_abbrev": r["team_abbrev"], "team_level": int(r["team_level"])} for r in rows]
        return jsonify(ok=True, teams=teams)
    except Exception as e:
        logging.exception("analytics_teams_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/batting-correlations")
def admin_batting_correlations():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    min_ab = request.args.get("min_ab", 50, type=int)
    drill_attr = request.args.get("drill_attr")
    drill_stat = request.args.get("drill_stat")
    try:
        from db import get_engine
        from services.analytics import batting_correlations
        engine = get_engine()
        with engine.connect() as conn:
            result = batting_correlations(
                conn, league_year_id, league_level, min_ab,
                drill_attr, drill_stat,
            )
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("batting_correlations_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/pitching-correlations")
def admin_pitching_correlations():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    min_ipo = request.args.get("min_ipo", 60, type=int)
    drill_attr = request.args.get("drill_attr")
    drill_stat = request.args.get("drill_stat")
    try:
        from db import get_engine
        from services.analytics import pitching_correlations
        engine = get_engine()
        with engine.connect() as conn:
            result = pitching_correlations(
                conn, league_year_id, league_level, min_ipo,
                drill_attr, drill_stat,
            )
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("pitching_correlations_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/defensive-analysis")
def admin_defensive_analysis():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    position_code = request.args.get("position_code")
    min_innings = request.args.get("min_innings", 50, type=int)
    drill_attr = request.args.get("drill_attr")
    drill_stat = request.args.get("drill_stat")
    try:
        from db import get_engine
        from services.analytics import defensive_correlations
        engine = get_engine()
        with engine.connect() as conn:
            result = defensive_correlations(
                conn, league_year_id, league_level,
                position_code, min_innings,
                drill_attr, drill_stat,
            )
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("defensive_analysis_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/war-leaderboard")
def admin_war_leaderboard():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    replacement_pct = request.args.get("replacement_pct", 0.80, type=float)
    min_ab = request.args.get("min_ab", 50, type=int)
    min_ipo = request.args.get("min_ipo", 60, type=int)
    page = request.args.get("page", 1, type=int)
    page_size = min(request.args.get("page_size", 50, type=int), 200)
    weights = {
        "batting": request.args.get("w_batting", 1.0, type=float),
        "baserunning": request.args.get("w_baserunning", 1.0, type=float),
        "fielding": request.args.get("w_fielding", 1.0, type=float),
        "pitching": request.args.get("w_pitching", 1.0, type=float),
    }
    try:
        from db import get_engine
        from services.analytics import war_leaderboard
        engine = get_engine()
        with engine.connect() as conn:
            result = war_leaderboard(
                conn, league_year_id, league_level,
                replacement_pct, min_ab, min_ipo, weights,
                page, page_size,
            )
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("war_leaderboard_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/multi-regression")
def admin_multi_regression():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    category = request.args.get("category", "batting")
    target_stat = request.args.get("target_stat")
    min_threshold = request.args.get("min_threshold", 50, type=int)
    if not league_year_id or not league_level or not target_stat:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import multi_regression
        engine = get_engine()
        with engine.connect() as conn:
            result = multi_regression(conn, category, league_year_id, league_level, target_stat, min_threshold)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("multi_regression_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/sensitivity")
def admin_sensitivity():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    category = request.args.get("category", "batting")
    target_stat = request.args.get("target_stat")
    attribute = request.args.get("attribute")
    min_threshold = request.args.get("min_threshold", 50, type=int)
    num_buckets = request.args.get("num_buckets", 10, type=int)
    if not league_year_id or not league_level or not target_stat or not attribute:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import sensitivity_curves
        engine = get_engine()
        with engine.connect() as conn:
            result = sensitivity_curves(conn, category, league_year_id, league_level, target_stat, attribute, min_threshold, num_buckets)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("sensitivity_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/isolation")
def admin_isolation():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    category = request.args.get("category", "batting")
    target_stat = request.args.get("target_stat")
    test_attr = request.args.get("test_attr")
    control_attrs = request.args.getlist("control_attr")
    min_threshold = request.args.get("min_threshold", 50, type=int)
    if not league_year_id or not league_level or not target_stat or not test_attr:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import attribute_isolation
        engine = get_engine()
        with engine.connect() as conn:
            result = attribute_isolation(conn, category, league_year_id, league_level, target_stat, test_attr, control_attrs, min_threshold)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("isolation_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/xstats")
def admin_xstats():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    category = request.args.get("category", "batting")
    min_threshold = request.args.get("min_threshold", 50, type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import xstats_analysis
        engine = get_engine()
        with engine.connect() as conn:
            result = xstats_analysis(conn, category, league_year_id, league_level, min_threshold)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("xstats_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/interactions")
def admin_interactions():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    category = request.args.get("category", "batting")
    target_stat = request.args.get("target_stat")
    attr_a = request.args.get("attr_a")
    attr_b = request.args.get("attr_b")
    min_threshold = request.args.get("min_threshold", 50, type=int)
    if not all([league_year_id, league_level, target_stat, attr_a, attr_b]):
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import interaction_analysis
        engine = get_engine()
        with engine.connect() as conn:
            result = interaction_analysis(conn, category, league_year_id, league_level, target_stat, attr_a, attr_b, min_threshold)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("interactions_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/stat-dashboard")
def admin_stat_dashboard():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    category = request.args.get("category", "batting")
    target_stat = request.args.get("target_stat")
    min_threshold = request.args.get("min_threshold", 50, type=int)
    if not league_year_id or not league_level or not target_stat:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import stat_tuning_dashboard
        engine = get_engine()
        with engine.connect() as conn:
            result = stat_tuning_dashboard(conn, category, league_year_id, league_level, target_stat, min_threshold)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("stat_dashboard_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/archetypes")
def admin_archetypes():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    min_ab = request.args.get("min_ab", 50, type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import archetype_validation
        engine = get_engine()
        with engine.connect() as conn:
            result = archetype_validation(conn, league_year_id, league_level, min_ab)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("archetypes_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/pitch-types")
def admin_pitch_types():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    min_ipo = request.args.get("min_ipo", 60, type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import pitch_type_analysis
        engine = get_engine()
        with engine.connect() as conn:
            result = pitch_type_analysis(conn, league_year_id, league_level, min_ipo)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("pitch_types_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/defensive-positions")
def admin_defensive_positions():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    min_innings = request.args.get("min_innings", 50, type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params"), 400
    try:
        from db import get_engine
        from services.analytics import defensive_position_importance
        engine = get_engine()
        with engine.connect() as conn:
            result = defensive_position_importance(conn, league_year_id, league_level, min_innings)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("defensive_positions_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/db-storage")
def admin_db_storage():
    guard = _require_admin()
    if guard:
        return guard
    try:
        from db import get_engine
        engine = get_engine()
        with engine.connect() as conn:
            rows = conn.execute(sa_text("""
                SELECT
                    table_name,
                    table_rows,
                    ROUND(data_length / 1024 / 1024, 2) AS data_mb,
                    ROUND(index_length / 1024 / 1024, 2) AS index_mb,
                    ROUND((data_length + index_length) / 1024 / 1024, 2) AS total_mb,
                    ROUND(data_free / 1024 / 1024, 2) AS free_mb
                FROM information_schema.tables
                WHERE table_schema = DATABASE()
                ORDER BY (data_length + index_length) DESC
            """)).mappings().all()
            tables = [dict(r) for r in rows]
            total_data = sum(float(t["data_mb"] or 0) for t in tables)
            total_index = sum(float(t["index_mb"] or 0) for t in tables)
            total_size = sum(float(t["total_mb"] or 0) for t in tables)
            total_rows = sum(int(t["table_rows"] or 0) for t in tables)
        return jsonify(ok=True, tables=tables, summary={
            "table_count": len(tables),
            "total_rows": total_rows,
            "total_data_mb": round(total_data, 2),
            "total_index_mb": round(total_index, 2),
            "total_mb": round(total_size, 2),
        })
    except Exception as e:
        logging.exception("db_storage_failed")
        return jsonify(ok=False, error="db_storage_error", message=str(e)), 500


# ---------------------------------------------------------------------------
# Stamina Reports
# ---------------------------------------------------------------------------

# ── Progression diagnostics (true values from player_rating_snapshots) ──

def _prog_call(fn, *args, **kwargs):
    guard = _require_admin()
    if guard:
        return guard
    try:
        from db import get_engine
        engine = get_engine()
        with engine.connect() as conn:
            data = fn(conn, *args, **kwargs)
        return jsonify(ok=True, **data) if isinstance(data, dict) else jsonify(ok=True, rows=data)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        logging.exception("progression analytics failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.get("/analytics/progression-years")
def admin_progression_years():
    from services.progression_snapshots import snapshot_years
    return _prog_call(lambda conn: {"years": snapshot_years(conn)})


@admin_bp.get("/analytics/progression-curves")
def admin_progression_curves():
    from services.progression_snapshots import table_vs_actual
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(ok=False, error="missing_params"), 400
    return _prog_call(table_vs_actual, lyid, request.args.get("grade") or None)


@admin_bp.get("/analytics/progression-age-profile")
def admin_progression_age_profile():
    from services.progression_snapshots import age_profile
    return _prog_call(age_profile, request.args.get("level", type=int))


@admin_bp.get("/analytics/progression-drift")
def admin_progression_drift():
    from services.progression_snapshots import drift
    return _prog_call(drift)


@admin_bp.get("/analytics/progression-outliers")
def admin_progression_outliers():
    from services.progression_snapshots import outliers
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(ok=False, error="missing_params"), 400
    return _prog_call(outliers, lyid, request.args.get("n", default=25, type=int))


@admin_bp.get("/analytics/progression-player/<int:player_id>")
def admin_progression_player(player_id: int):
    from services.progression_snapshots import player_trajectory
    return _prog_call(player_trajectory, player_id)


@admin_bp.get("/analytics/progression-camp")
def admin_progression_camp():
    from services.progression_snapshots import camp_effects
    from services.training_camp import admin_summary
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        return jsonify(ok=False, error="missing_params"), 400

    def _both(conn):
        return {"summary": admin_summary(conn, lyid), "effects": camp_effects(conn, lyid)}
    return _prog_call(_both)


@admin_bp.get("/analytics/fa-outcomes")
def admin_fa_outcomes():
    """Free agency outcomes: by outcome, price vs ask, falling asks, failed
    signings, unsigned players, active auctions by year, market rate."""
    from services.fa_auction import fa_outcomes
    return _prog_call(fa_outcomes, request.args.get("league_year_id", type=int))


@admin_bp.get("/org-tokens")
def admin_org_tokens_list():
    """Which MLB orgs have an API token (hint and last use only)."""
    from services import org_auth
    return _prog_call(lambda conn: {"mode": org_auth.mode(), "header": org_auth.HEADER,
                                    "orgs": org_auth.list_tokens(conn)})


@admin_bp.post("/org-tokens/<int:org_id>/rotate")
def admin_org_token_rotate(org_id: int):
    """Issue or rotate an org's API token. The token is shown only in this response."""
    guard = _require_admin()
    if guard:
        return guard
    if not 1 <= org_id <= 30:
        return jsonify(ok=False, error="org_id must be an MLB org (1-30)"), 400
    from db import get_engine
    from services import org_auth
    with get_engine().begin() as conn:
        out = org_auth.issue_token(conn, org_id)
    return jsonify(ok=True, **out)


@admin_bp.delete("/org-tokens/<int:org_id>")
def admin_org_token_revoke(org_id: int):
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    from services import org_auth
    with get_engine().begin() as conn:
        removed = org_auth.revoke_token(conn, org_id)
    return jsonify(ok=True, removed=removed)


@admin_bp.post("/training-camp/apply")
def admin_training_camp_apply():
    """Preseason training camp for a season (default: the current one).
    Body: {league_year_id?, force?}. One-shot; a repeat returns the stored run."""
    admin_pw = os.getenv("ADMIN_PASSWORD")
    if admin_pw and session.get("admin") is not True \
            and request.headers.get("X-Admin-Password") != admin_pw:
        return jsonify(error="unauthorized", message="Invalid admin password."), 401
    body = request.get_json(silent=True) or {}
    from db import get_engine
    from services import training_camp as tc
    try:
        with get_engine().begin() as conn:
            lyid = body.get("league_year_id") or tc.current_league_year_id(conn)
            if not lyid:
                return jsonify(ok=False, error="league_year_id is required (no current season)"), 400
            result = tc.apply_camp(conn, int(lyid), force=bool(body.get("force")))
        return jsonify(ok=True, **result)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        logging.exception("training camp apply failed")
        return jsonify(ok=False, error=str(e)), 500


# ---------------------------------------------------------------------------
# Positional familiarity (services/familiarity.py)
# ---------------------------------------------------------------------------

@admin_bp.get("/familiarity/config")
def admin_familiarity_config():
    """Intensity dial, level lines / caps, the transfer matrix in force (with
    its defaults and the overridden cells) and the fixed tables."""
    from services.familiarity import admin_config
    return _prog_call(admin_config)


@admin_bp.put("/familiarity/config")
def admin_familiarity_config_set():
    """Body: {intensity?, practice_share?, camp_points?, lineup_weight?,
    practice_attr_steps?, levels?: [{level, ready_line?, cap?, season_games?,
    intensity_override?}], transfer?: {from: {to: 0..1 | null}},
    transfer_reset?: true}. A null transfer cell goes back to its default.
    Takes effect on the next simulated week."""
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    from services.familiarity import set_admin_config
    try:
        with get_engine().begin() as conn:
            out = set_admin_config(conn, request.get_json(silent=True) or {})
        return jsonify(ok=True, **out)
    except (ValueError, KeyError, TypeError) as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        logging.exception("familiarity config update failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.get("/familiarity/status")
def admin_familiarity_status():
    """Which resolution steps have run (backfill, weekly practice with gaps,
    camp drills, decay) and how many players carry familiarity."""
    from services.familiarity import admin_status
    return _prog_call(admin_status, request.args.get("league_year_id", type=int))


@admin_bp.post("/familiarity/backfill")
def admin_familiarity_backfill():
    """One-time seeding of every player's familiarity. Body: {force?}. With
    force it runs again but only fills players who have no rows."""
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    from services.familiarity import backfill
    body = request.get_json(silent=True) or {}
    try:
        with get_engine().begin() as conn:
            out = backfill(conn, force=bool(body.get("force")))
        return jsonify(ok=True, **out)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400
    except Exception as e:
        logging.exception("familiarity backfill failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.post("/familiarity/practice-week")
def admin_familiarity_practice_week():
    """Catch-up for a regular-season week whose practice was not resolved
    (advance_week does this automatically). Body: {league_year_id, week}."""
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    from services.familiarity import run_weekly_practice
    body = request.get_json(silent=True) or {}
    try:
        with get_engine().begin() as conn:
            out = run_weekly_practice(conn, int(body["league_year_id"]), int(body["week"]))
        return jsonify(ok=True, **out)
    except (ValueError, KeyError, TypeError) as e:
        return jsonify(ok=False, error=f"league_year_id and week are required: {e}"), 400
    except Exception as e:
        logging.exception("familiarity practice week failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.get("/analytics/stamina-overview")
def admin_stamina_overview():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify(ok=False, error="missing_params"), 400
    league_level = request.args.get("league_level", type=int)
    try:
        from db import get_engine
        from services.analytics import stamina_league_overview
        engine = get_engine()
        with engine.connect() as conn:
            result = stamina_league_overview(conn, league_year_id, league_level)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("stamina_overview_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/stamina-team")
def admin_stamina_team():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    team_id = request.args.get("team_id", type=int)
    if not league_year_id or not team_id:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and team_id are required"), 400
    try:
        from db import get_engine
        from services.analytics import stamina_team_detail
        engine = get_engine()
        with engine.connect() as conn:
            result = stamina_team_detail(conn, league_year_id, team_id)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("stamina_team_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/stamina-availability")
def admin_stamina_availability():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify(ok=False, error="missing_params"), 400
    league_level = request.args.get("league_level", type=int)
    try:
        from db import get_engine
        from services.analytics import stamina_availability_report
        engine = get_engine()
        with engine.connect() as conn:
            result = stamina_availability_report(conn, league_year_id, league_level)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("stamina_availability_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/stamina-consumption")
def admin_stamina_consumption():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify(ok=False, error="missing_params"), 400
    league_level = request.args.get("league_level", type=int)
    try:
        from db import get_engine
        from services.analytics import stamina_consumption_analysis
        engine = get_engine()
        with engine.connect() as conn:
            result = stamina_consumption_analysis(conn, league_year_id, league_level)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("stamina_consumption_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/injury-log")
def admin_injury_log():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id is required"), 400
    league_level = request.args.get("league_level", type=int)
    team_id = request.args.get("team_id", type=int)
    source = request.args.get("source", type=str)
    if source not in (None, "", "pregame", "ingame"):
        return jsonify(ok=False, error="invalid_source",
                       message="source must be 'pregame' or 'ingame'"), 400
    season_week = request.args.get("season_week", type=int)
    limit = request.args.get("limit", default=500, type=int)
    try:
        from db import get_engine
        from services.analytics import injury_log_report
        engine = get_engine()
        with engine.connect() as conn:
            result = injury_log_report(
                conn,
                league_year_id=league_year_id,
                league_level=league_level,
                team_id=team_id,
                source=source if source else None,
                season_week=season_week,
                limit=limit,
            )
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("injury_log_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/stamina-flow")
def admin_stamina_flow():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    if not league_year_id:
        return jsonify(ok=False, error="missing_params"), 400
    team_id = request.args.get("team_id", type=int)
    try:
        from db import get_engine
        from services.analytics import stamina_flow_history
        engine = get_engine()
        with engine.connect() as conn:
            result = stamina_flow_history(conn, league_year_id, team_id)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("stamina_flow_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


# ---- Rankings endpoints ----

@admin_bp.get("/analytics/rankings-elo")
def admin_rankings_elo():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    k_factor = request.args.get("k_factor", 32, type=int)
    try:
        from db import get_engine
        from services.rankings import compute_elo_ratings
        engine = get_engine()
        with engine.connect() as conn:
            result = compute_elo_ratings(conn, league_year_id, league_level, k_factor)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("rankings_elo_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/rankings-rpi")
def admin_rankings_rpi():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    try:
        from db import get_engine
        from services.rankings import compute_rpi
        engine = get_engine()
        with engine.connect() as conn:
            result = compute_rpi(conn, league_year_id, league_level)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("rankings_rpi_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/rankings-pythagorean")
def admin_rankings_pythagorean():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    exponent = request.args.get("exponent", 1.83, type=float)
    try:
        from db import get_engine
        from services.rankings import compute_pythagorean
        engine = get_engine()
        with engine.connect() as conn:
            result = compute_pythagorean(conn, league_year_id, league_level, exponent)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("rankings_pythagorean_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/rankings-power")
def admin_rankings_power():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    recent_weeks = request.args.get("recent_weeks", 3, type=int)
    try:
        from db import get_engine
        from services.rankings import compute_power_rankings
        engine = get_engine()
        with engine.connect() as conn:
            result = compute_power_rankings(conn, league_year_id, league_level,
                                            recent_weeks=recent_weeks)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("rankings_power_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/rankings-race")
def admin_rankings_race():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    try:
        from db import get_engine
        from services.rankings import compute_race_chart
        engine = get_engine()
        with engine.connect() as conn:
            result = compute_race_chart(conn, league_year_id, league_level)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("rankings_race_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/contact-breakdown")
def admin_contact_breakdown():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    min_ab = request.args.get("min_ab", 30, type=int)
    try:
        from db import get_engine
        from services.analytics import contact_type_breakdown
        engine = get_engine()
        with engine.connect() as conn:
            result = contact_type_breakdown(conn, league_year_id, league_level, min_ab)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("contact_breakdown_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


@admin_bp.get("/analytics/hr-depth")
def admin_hr_depth():
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    league_level = request.args.get("league_level", type=int)
    if not league_year_id or not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level are required"), 400
    game_type = request.args.get("game_type", "regular")
    try:
        from db import get_engine
        from services.analytics import hr_depth_analysis
        engine = get_engine()
        with engine.connect() as conn:
            result = hr_depth_analysis(conn, league_year_id, league_level, game_type)
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("hr_depth_analysis_failed")
        return jsonify(ok=False, error="analytics_error", message=str(e)), 500


# ── Batting Lab ──────────────────────────────────────────────────────

@admin_bp.get("/batting-lab/runs")
def admin_batting_lab_runs():
    guard = _require_admin()
    if guard:
        return guard
    try:
        from db import get_engine
        from services.batting_lab import list_runs
        engine = get_engine()
        with engine.connect() as conn:
            runs = list_runs(conn)
        return jsonify(ok=True, runs=runs)
    except Exception as e:
        logging.exception("batting_lab_list_failed")
        return jsonify(ok=False, error="batting_lab_error", message=str(e)), 500


@admin_bp.get("/batting-lab/results/<int:run_id>")
def admin_batting_lab_results(run_id: int):
    guard = _require_admin()
    if guard:
        return guard
    try:
        from db import get_engine
        from services.batting_lab import get_run_results
        engine = get_engine()
        with engine.connect() as conn:
            result = get_run_results(conn, run_id)
        if result is None:
            return jsonify(ok=False, error="not_found"), 404
        return jsonify(ok=True, **result)
    except Exception as e:
        logging.exception("batting_lab_results_failed")
        return jsonify(ok=False, error="batting_lab_error", message=str(e)), 500


@admin_bp.post("/batting-lab/run")
def admin_batting_lab_run():
    guard = _require_admin()
    if guard:
        return guard

    data = request.get_json(force=True, silent=True) or {}
    league_level = data.get("league_level")
    games_per_tier = data.get("games_per_tier", 50)
    label = data.get("label", "")

    if not league_level:
        return jsonify(ok=False, error="missing_params",
                       message="league_level required"), 400

    games_per_tier = max(1, min(500, int(games_per_tier)))

    try:
        from db import get_engine
        from services.batting_lab import execute_batting_lab_run
        engine = get_engine()

        # Create the run record
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO batting_lab_runs (label, league_level, games_per_scenario, scenario_type) "
                "VALUES (:label, :ll, :gpt, 'tier_sweep')"
            ), {"label": label, "ll": int(league_level), "gpt": games_per_tier})
            row = conn.execute(text("SELECT LAST_INSERT_ID()")).scalar()
            run_id = int(row)

        # Execute synchronously (engine calls are fast for small batches)
        result = execute_batting_lab_run(run_id, int(league_level), games_per_tier)

        return jsonify(ok=True, run_id=run_id, message=f"Completed {len(result.get('tiers', {}))} tiers")

    except Exception as e:
        logging.exception("batting_lab_run_failed")
        return jsonify(ok=False, error="batting_lab_error", message=str(e)), 500


# ---------------------------------------------------------------------------
# Listed Positions — manual fill
# ---------------------------------------------------------------------------

@admin_bp.post("/fill-listed-positions")
def admin_fill_listed_positions():
    """Derive and upsert listed positions for every team with active rosters."""
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from services.listed_position import refresh_all_teams, _resolve_league_year_id

        engine = get_engine()
        with engine.begin() as conn:
            league_year_id = _resolve_league_year_id(conn)
            total = refresh_all_teams(conn, league_year_id)

        return jsonify(ok=True, total=total,
                       message=f"Listed positions filled for {total} players")

    except Exception as e:
        logging.exception("admin_fill_listed_positions failed")
        return jsonify(ok=False, error="fill_failed", message=str(e)), 500


# ---------------------------------------------------------------------------
# Default Gameplan Generation
# ---------------------------------------------------------------------------

@admin_bp.post("/generate-default-gameplans")
def admin_generate_default_gameplans():
    """Generate default gameplans (defense, rotation, bullpen) for all teams at a level."""
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    team_level = body.get("team_level")
    league_year_id = body.get("league_year_id")
    overwrite = bool(body.get("overwrite", False))

    if team_level is None or league_year_id is None:
        return jsonify(ok=False, error="missing_params",
                       message="team_level and league_year_id are required"), 400

    try:
        from db import get_engine
        from services.default_gameplan import generate_default_gameplans, _VERSION

        engine = get_engine()
        with engine.begin() as conn:
            result = generate_default_gameplans(
                conn,
                team_level=int(team_level),
                league_year_id=int(league_year_id),
                overwrite=overwrite,
            )

        return jsonify(ok=True, _code_version=_VERSION, **result)

    except Exception as e:
        logging.exception("admin_generate_default_gameplans failed")
        return jsonify(ok=False, error="generation_failed",
                       message=str(e), _code_version="unknown"), 500


# ---------------------------------------------------------------------------
# Season Archive
# ---------------------------------------------------------------------------

@admin_bp.post("/season/archive")
def admin_season_archive():
    """Archive a completed season's ephemeral data."""
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    league_year_id = body.get("league_year_id")
    dry_run = body.get("dry_run", True)

    if league_year_id is None:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id is required"), 400

    try:
        from db import get_engine
        from services.season_archive import archive_season

        engine = get_engine()
        result = archive_season(
            engine,
            league_year_id=int(league_year_id),
            dry_run=bool(dry_run),
        )

        # A step that failed is reported in warnings; do not call that ok.
        return jsonify(ok=not result.get("warnings"), **result)

    except ValueError as e:
        return jsonify(ok=False, error="validation", message=str(e)), 400
    except Exception as e:
        logging.exception("admin_season_archive failed")
        return jsonify(ok=False, error="archive_failed",
                       message=str(e)), 500


# ---------------------------------------------------------------------------
# Weight Calibration
# ---------------------------------------------------------------------------

@admin_bp.post("/calibration/run")
def admin_calibration_run():
    """Run OLS regression calibration to derive position weights from game data."""
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    league_year_id = body.get("league_year_id")
    league_level = body.get("league_level")

    if league_year_id is None or league_level is None:
        return jsonify(ok=False, error="missing_params",
                       message="league_year_id and league_level required"), 400

    config = body.get("config", {})
    config["name"] = body.get("name", config.get("name"))

    try:
        from db import get_engine
        from services.weight_calibration import run_calibration

        engine = get_engine()
        with engine.begin() as conn:
            result = run_calibration(
                conn, int(league_year_id), int(league_level), config
            )

        # Clean up positions for JSON (strip large lists)
        positions_summary = {}
        for rt, cal in result.get("positions", {}).items():
            positions_summary[rt] = {
                "position_code": cal.get("position_code"),
                "n": cal.get("n", 0),
                "offense_r2": cal.get("offense_r2"),
                "defense_r2": cal.get("defense_r2"),
                "r2": cal.get("r2"),
                "skipped": cal.get("skipped", False),
                "warnings": cal.get("warnings", []),
                "weights": cal.get("weights", {}),
            }

        return jsonify(ok=True, profile_id=result["profile_id"],
                       name=result["name"], positions=positions_summary)

    except Exception as e:
        logging.exception("admin_calibration_run failed")
        return jsonify(ok=False, error="calibration_failed", message=str(e)), 500


@admin_bp.get("/calibration/profiles")
def admin_calibration_profiles():
    """List all weight profiles."""
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from services.weight_calibration import get_profiles

        engine = get_engine()
        with engine.connect() as conn:
            profiles = get_profiles(conn)

        # Convert datetimes to strings
        for p in profiles:
            if p.get("created_at"):
                p["created_at"] = str(p["created_at"])

        return jsonify(ok=True, profiles=profiles)

    except Exception as e:
        logging.exception("admin_calibration_profiles failed")
        return jsonify(ok=False, error="load_failed", message=str(e)), 500


@admin_bp.get("/calibration/profiles/<int:profile_id>")
def admin_calibration_profile_detail(profile_id):
    """Get a single profile with full weight breakdown."""
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from services.weight_calibration import get_profile_detail

        engine = get_engine()
        with engine.connect() as conn:
            detail = get_profile_detail(conn, profile_id)

        if not detail:
            return jsonify(ok=False, error="not_found"), 404

        if detail.get("created_at"):
            detail["created_at"] = str(detail["created_at"])

        return jsonify(ok=True, profile=detail)

    except Exception as e:
        logging.exception("admin_calibration_profile_detail failed")
        return jsonify(ok=False, error="load_failed", message=str(e)), 500


@admin_bp.get("/calibration/compare")
def admin_calibration_compare():
    """Compare two profiles side-by-side."""
    guard = _require_admin()
    if guard:
        return guard

    a = request.args.get("a", type=int)
    b = request.args.get("b", type=int)
    if not a or not b:
        return jsonify(ok=False, error="missing_params",
                       message="a and b profile IDs required"), 400

    try:
        from db import get_engine
        from services.weight_calibration import compare_profiles

        engine = get_engine()
        with engine.connect() as conn:
            result = compare_profiles(conn, a, b)

        if "error" in result:
            return jsonify(ok=False, error=result["error"]), 404

        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_calibration_compare failed")
        return jsonify(ok=False, error="compare_failed", message=str(e)), 500


@admin_bp.post("/calibration/activate/<int:profile_id>")
def admin_calibration_activate(profile_id):
    """Activate a weight profile — writes to rating_overall_weights, recomputes displayovr."""
    guard = _require_admin()
    if guard:
        return guard

    try:
        from db import get_engine
        from services.weight_calibration import activate_profile
        from services.ovr_core import recompute_stored_displayovr, invalidate_caches
        from services.rating_config import invalidate_rating_config_cache

        engine = get_engine()
        with engine.begin() as conn:
            result = activate_profile(conn, profile_id)
            invalidate_caches()
            ovr_result = recompute_stored_displayovr(conn)
            result["displayovr_updated"] = ovr_result.get("updated", 0)
            result["breakpoints"] = ovr_result.get("by_level", {})

        invalidate_rating_config_cache()
        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_calibration_activate failed")
        return jsonify(ok=False, error="activate_failed", message=str(e)), 500


@admin_bp.put("/calibration/profiles/<int:profile_id>/weights")
def admin_calibration_update_weights(profile_id):
    """
    Update weights in an existing profile.

    If the edited profile is currently active, the new weights are immediately
    pushed to rating_overall_weights and the displayovr breakpoints + stored
    values are recomputed so changes propagate to all read paths in one call.
    """
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    weights = body.get("weights")
    if not weights or not isinstance(weights, dict):
        return jsonify(ok=False, error="missing_params",
                       message="weights dict required"), 400

    try:
        from db import get_engine
        from sqlalchemy import text as sa_text
        from services.weight_calibration import update_profile_weights, activate_profile
        from services.ovr_core import recompute_stored_displayovr, invalidate_caches

        engine = get_engine()
        recompute_result = None
        with engine.begin() as conn:
            count = update_profile_weights(conn, profile_id, weights)

            # If this profile is currently active, re-push to rating_overall_weights
            # and recompute displayovr so the edits take effect immediately.
            is_active_row = conn.execute(sa_text(
                "SELECT is_active FROM weight_profiles WHERE id = :pid"
            ), {"pid": profile_id}).first()
            is_active = bool(is_active_row[0]) if is_active_row else False

            if is_active:
                activate_profile(conn, profile_id)
                invalidate_caches()
                try:
                    recompute_result = recompute_stored_displayovr(conn)
                except Exception:
                    logging.exception(
                        "recompute_stored_displayovr after profile weight update failed"
                    )

        return jsonify(ok=True, updated=count, recompute=recompute_result,
                       activated=is_active)

    except ValueError as e:
        return jsonify(ok=False, error="not_found", message=str(e)), 404
    except Exception as e:
        logging.exception("admin_calibration_update_weights failed")
        return jsonify(ok=False, error="update_failed", message=str(e)), 500


@admin_bp.post("/calibration/recompute-displayovr")
def admin_recompute_displayovr():
    """Batch recompute displayovr for all players using active weight profile."""
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    level = body.get("level")

    try:
        from db import get_engine
        from services.ovr_core import recompute_stored_displayovr, invalidate_caches

        engine = get_engine()
        with engine.begin() as conn:
            invalidate_caches()
            result = recompute_stored_displayovr(conn, level=int(level) if level else None)

        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_recompute_displayovr failed")
        return jsonify(ok=False, error="recompute_failed", message=str(e)), 500


@admin_bp.get("/calibration/player-preview/filters")
def admin_player_preview_filters():
    """Cascading filter data for player preview."""
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    level = request.args.get("level", type=int)
    org_id = request.args.get("org_id", type=int)
    team_id = request.args.get("team_id", type=int)

    engine = get_engine()
    try:
        with engine.connect() as conn:
            result = {}

            # Always return levels
            result["levels"] = [
                {"id": 9, "name": "MLB"}, {"id": 8, "name": "AAA"},
                {"id": 7, "name": "AA"}, {"id": 6, "name": "High-A"},
                {"id": 5, "name": "Low-A"}, {"id": 3, "name": "College"},
            ]

            # Orgs (filtered by level if provided)
            if level:
                orgs = conn.execute(sa_text("""
                    SELECT DISTINCT o.id, o.org_abbrev
                    FROM organizations o
                    JOIN teams t ON t.orgID = o.id AND t.team_level = :level
                    ORDER BY o.org_abbrev
                """), {"level": level}).mappings().all()
            else:
                orgs = conn.execute(sa_text(
                    "SELECT id, org_abbrev FROM organizations ORDER BY org_abbrev"
                )).mappings().all()
            result["orgs"] = [{"id": int(o["id"]), "abbrev": o["org_abbrev"]} for o in orgs]

            # Teams (filtered by org and/or level)
            if org_id:
                team_where = "t.orgID = :org_id"
                team_params = {"org_id": org_id}
                if level:
                    team_where += " AND t.team_level = :level"
                    team_params["level"] = level
                teams = conn.execute(sa_text(f"""
                    SELECT t.id, t.team_abbrev, t.team_level
                    FROM teams t WHERE {team_where}
                    ORDER BY t.team_level DESC, t.team_abbrev
                """), team_params).mappings().all()
                result["teams"] = [{"id": int(t["id"]), "abbrev": t["team_abbrev"],
                                    "level": int(t["team_level"])} for t in teams]

            # Players (filtered by team)
            if team_id:
                players = conn.execute(sa_text("""
                    SELECT p.id, p.firstName, p.lastName, p.ptype
                    FROM simbbPlayers p
                    JOIN contracts c ON c.playerID = p.id AND c.isActive = 1
                    JOIN contractDetails cd ON cd.contractID = c.id AND cd.year = c.current_year
                    JOIN contractTeamShare cts ON cts.contractDetailsID = cd.id AND cts.isHolder = 1
                    JOIN teams t ON t.orgID = cts.orgID AND t.team_level = c.current_level
                    WHERE t.id = :tid
                    ORDER BY p.ptype, p.lastName, p.firstName
                """), {"tid": team_id}).mappings().all()
                result["players"] = [{"id": int(p["id"]),
                                      "name": f"{p['firstName']} {p['lastName']}",
                                      "ptype": p["ptype"]} for p in players]

        return jsonify(ok=True, **result)

    except Exception as e:
        logging.exception("admin_player_preview_filters failed")
        return jsonify(ok=False, error="read_failed", message=str(e)), 500


@admin_bp.get("/calibration/player-preview")
def admin_player_preview():
    """
    Preview a player's ratings computed with active weights.

    GET /admin/calibration/player-preview?player_id=12345
    """
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    player_id = request.args.get("player_id", type=int)
    if not player_id:
        return jsonify(ok=False, error="missing_param",
                       message="player_id required"), 400

    engine = get_engine()
    try:
        with engine.connect() as conn:
            # Load player + level
            # Use subquery to avoid column name collisions between p.* and contracts
            row = conn.execute(sa_text("""
                SELECT p.*,
                       (SELECT c.current_level FROM contracts c
                        WHERE c.playerID = p.id AND c.isActive = 1 LIMIT 1
                       ) AS current_level
                FROM simbbPlayers p
                WHERE p.id = :pid
            """), {"pid": player_id}).mappings().first()

            if not row:
                return jsonify(ok=False, error="not_found",
                               message=f"Player {player_id} not found"), 404

            from services.rating_config import get_overall_weights, to_20_80, get_rating_config
            from rosters import _compute_derived_raw_ratings, _get_player_column_categories

            ptype = (row.get("ptype") or "").strip()
            player_level = int(row["current_level"])

            # Load active weights
            all_weights = get_overall_weights(conn)

            # Build a mock row for _compute_derived_raw_ratings
            # It expects a row-like object with _mapping attribute
            class _RowProxy:
                def __init__(self, data):
                    self._mapping = data
            proxy = _RowProxy(dict(row))

            # Position rating weights (exclude overalls)
            pos_weights = {k: v for k, v in all_weights.items()
                          if k not in ("pitcher_overall", "position_overall")}

            raw_ratings = _compute_derived_raw_ratings(proxy, pos_weights or None)

            # Load distributions for 20-80 scaling
            dist_config = get_rating_config(conn)
            ptype_key = ptype if ptype in ("Pitcher", "Position") else "Position"
            level_dists = dist_config.get(ptype_key, {}).get(player_level, {})

            # Scale each rating — use percentile scaling for derived ratings
            from services.rating_config import is_derived_rating, to_20_80_percentile

            position_ratings = {}
            for rating_name, raw_val in raw_ratings.items():
                # Skip rating types that have no raw value (e.g. dh_def_rating
                # is intentionally None — DH has no defensive responsibility).
                if raw_val is None:
                    continue
                d = level_dists.get(rating_name)
                if d and is_derived_rating(rating_name) and d.get("percentiles"):
                    scaled = to_20_80_percentile(raw_val, d["percentiles"])
                elif d and d.get("mean") is not None and d.get("std"):
                    scaled = to_20_80(raw_val, d["mean"], d["std"])
                else:
                    scaled = None
                position_ratings[rating_name] = {
                    "raw": round(raw_val, 2),
                    "scaled_20_80": scaled,
                }

            # Compute overall via canonical ovr_core pipeline. The pipeline
            # operates on _display (20-80 scaled) values everywhere, so we
            # convert this player's raw row through build_player_display first
            # to get their _display ratings dict (matching what live read
            # paths see).
            from services.ovr_core import (
                compute_raw_ovr, compute_displayovr,
                load_breakpoints, POS_CODE_TO_RATING,
            )
            from services.player_display import (
                load_display_context, build_player_display,
            )

            # Resolve this player's listed position
            ly_row = conn.execute(sa_text(
                "SELECT id FROM league_years WHERE league_year = "
                "(SELECT season FROM timestamp_state WHERE id = 1)"
            )).first()
            league_year_id = int(ly_row[0]) if ly_row else None

            listed_pos_code = None
            if league_year_id is not None:
                lp_row = conn.execute(sa_text(
                    "SELECT position_code FROM player_listed_position "
                    "WHERE player_id = :pid AND league_year_id = :lyid LIMIT 1"
                ), {"pid": player_id, "lyid": league_year_id}).first()
                if lp_row:
                    listed_pos_code = str(lp_row[0])

            # Determine which weight type was used for display
            if listed_pos_code and POS_CODE_TO_RATING.get(listed_pos_code) in all_weights:
                ovr_type = POS_CODE_TO_RATING[listed_pos_code]
            else:
                ovr_type = "pitcher_overall" if ptype == "Pitcher" else "position_overall"

            # Build the player's _display ratings dict
            display_ctx = load_display_context(conn)
            display_player = build_player_display(dict(row), display_ctx)
            display_ratings = display_player.get("ratings", {}) or {}

            # Raw weighted average using _display values (same scale as live)
            ovr_raw = compute_raw_ovr(
                display_ratings, ptype, listed_pos_code, all_weights,
                key_suffix="_display",
            )
            if ovr_raw is None:
                ovr_raw = 0.0

            # Percentile rank against the cached league-wide breakpoints
            breakpoints = load_breakpoints(conn)
            ovr_scaled = compute_displayovr(
                display_ratings, ptype, listed_pos_code, player_level,
                all_weights, breakpoints, key_suffix="_display",
                is_free_agent=False,
            )
            if ovr_scaled is None:
                ovr_scaled = 50

            peer_count = len(breakpoints.get((player_level, ptype), []))

            # Raw attributes
            col_cats = _get_player_column_categories()
            raw_attrs = {}
            for col in col_cats["rating"]:
                raw_attrs[col] = float(row.get(col, 0) or 0)

            return jsonify(ok=True, player={
                "id": int(row["id"]),
                "name": f"{row['firstname']} {row['lastname']}",
                "ptype": ptype,
                "level": player_level,
                "listed_position": listed_pos_code,
                "current_displayovr": row.get("displayovr"),
            }, raw_attributes=raw_attrs, position_ratings=position_ratings,
               overall={"type": ovr_type, "raw": round(ovr_raw, 2), "scaled_20_80": ovr_scaled,
                        "peer_count": peer_count},
               displayovr=ovr_scaled)

    except Exception as e:
        logging.exception("admin_player_preview failed")
        return jsonify(ok=False, error="preview_failed", message=str(e)), 500


@admin_bp.get("/calibration/displayovr-debug")
def admin_displayovr_debug():
    """
    Diagnostic: raw SQL queries only, no imports from attribute_visibility.

    GET /admin/calibration/displayovr-debug?player_id=123&org_id=5
    """
    guard = _require_admin()
    if guard:
        return guard

    from db import get_engine
    from sqlalchemy import text as sa_text

    player_id = request.args.get("player_id", type=int)
    org_id = request.args.get("org_id", type=int)
    if not player_id or not org_id:
        return jsonify(ok=False, error="missing_param",
                       message="player_id and org_id required"), 400

    engine = get_engine()
    try:
        with engine.connect() as conn:
            # 1) Does the player exist?
            player_row = conn.execute(sa_text(
                "SELECT id, displayovr, ptype, firstname, lastname "
                "FROM simbbPlayers WHERE id = :pid"
            ), {"pid": player_id}).mappings().first()

            # 2) Scouting actions for this org + player
            action_rows = conn.execute(sa_text(
                "SELECT id, org_id, player_id, action_type, points_spent, created_at "
                "FROM scouting_actions "
                "WHERE org_id = :org AND player_id = :pid "
                "ORDER BY created_at"
            ), {"org": org_id, "pid": player_id}).mappings().all()

            # 3) ALL scouting actions for this player (any org)
            all_action_rows = conn.execute(sa_text(
                "SELECT id, org_id, action_type, created_at "
                "FROM scouting_actions "
                "WHERE player_id = :pid "
                "ORDER BY created_at"
            ), {"pid": player_id}).mappings().all()

            # 4) Listed position
            lp_row = conn.execute(sa_text(
                "SELECT position_code, source "
                "FROM player_listed_position "
                "WHERE player_id = :pid "
                "LIMIT 1"
            ), {"pid": player_id}).mappings().first()

            # Test batch query directly
            from services.attribute_visibility import (
                _load_scouting_actions_batch,
                _load_scouting_actions_single,
            )
            batch_result = _load_scouting_actions_batch(conn, org_id, [player_id])
            single_result = _load_scouting_actions_single(conn, org_id, player_id)

            return jsonify(ok=True, debug={
                "player_exists": player_row is not None,
                "player": dict(player_row) if player_row else None,
                "scouting_actions_for_org": [dict(r) for r in action_rows],
                "scouting_actions_all_orgs": [dict(r) for r in all_action_rows],
                "listed_position": dict(lp_row) if lp_row else None,
                "batch_query_result": {
                    str(k): sorted(v) for k, v in batch_result.items()
                },
                "single_query_result": sorted(single_result),
                "batch_finds_player": player_id in batch_result,
            })

    except Exception as e:
        logging.exception("displayovr debug failed")
        return jsonify(ok=False, error="exception", message=str(e)), 500


@admin_bp.post("/calibration/profiles")
def admin_calibration_create_manual():
    """Create a manual weight profile."""
    guard = _require_admin()
    if guard:
        return guard

    body = request.get_json(force=True, silent=True) or {}
    name = body.get("name")
    description = body.get("description", "")
    weights = body.get("weights")

    if not name or not weights:
        return jsonify(ok=False, error="missing_params",
                       message="name and weights required"), 400

    try:
        from db import get_engine
        from services.weight_calibration import create_manual_profile

        engine = get_engine()
        with engine.begin() as conn:
            profile_id = create_manual_profile(conn, name, description, weights)

        return jsonify(ok=True, profile_id=profile_id)

    except Exception as e:
        logging.exception("admin_calibration_create_manual failed")
        return jsonify(ok=False, error="create_failed", message=str(e)), 500


# ── FA Orphan Sweep ──────────────────────────────────────────────────

@admin_bp.get("/fa-orphan-scan")
def admin_fa_orphan_scan():
    """
    Scan for FA-eligible players stuck without an active contract,
    auction, or waiver claim.  Returns the list for preview (no changes made).
    """
    guard = _require_admin()
    if guard:
        return guard

    try:
        from sqlalchemy import text
        from db import get_engine
        engine = get_engine()
        FA_THRESHOLD = 6

        with engine.connect() as conn:
            # Get current league_year_id from timestamp
            ts_row = conn.execute(text(
                "SELECT season_id FROM timestamp_state LIMIT 1"
            )).first()
            if not ts_row:
                return jsonify(ok=False, error="no_timestamp"), 400
            league_year_id = ts_row[0]

            orphans = conn.execute(text("""
                SELECT st.player_id, p.firstName, p.lastName, p.age, p.ptype,
                       st.mlb_service_years,
                       (SELECT MAX(c.current_level) FROM contracts c
                        WHERE c.playerID = st.player_id) AS last_level
                FROM player_service_time st
                JOIN simbbPlayers p ON p.id = st.player_id
                WHERE st.mlb_service_years >= :fa_threshold
                  AND EXISTS (
                      SELECT 1 FROM contracts c_any WHERE c_any.playerID = st.player_id
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM contracts c2
                      JOIN contractDetails cd2 ON cd2.contractID = c2.id
                      JOIN contractTeamShare cts2 ON cts2.contractDetailsID = cd2.id
                      WHERE c2.playerID = st.player_id
                        AND c2.isFinished = 0 AND cts2.isHolder = 1
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM fa_auction fa
                      WHERE fa.player_id = st.player_id
                        AND fa.phase IN ('open', 'listening', 'finalize')
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM waiver_claims wc
                      WHERE wc.player_id = st.player_id
                        AND wc.status = 'active'
                  )
                ORDER BY st.mlb_service_years DESC, p.lastName ASC
            """), {"fa_threshold": FA_THRESHOLD}).mappings().all()

        return jsonify(
            ok=True,
            league_year_id=league_year_id,
            count=len(orphans),
            players=[
                {
                    "player_id": int(r["player_id"]),
                    "name": f"{r['firstName']} {r['lastName']}".strip(),
                    "age": int(r["age"]) if r["age"] else None,
                    "ptype": r["ptype"],
                    "service_years": int(r["mlb_service_years"]),
                    "last_level": int(r["last_level"]) if r["last_level"] else None,
                }
                for r in orphans
            ],
        )

    except Exception as e:
        logging.exception("admin_fa_orphan_scan failed")
        return jsonify(ok=False, error="scan_failed", message=str(e)), 500


# ─── Tutorial Content Management ────────────────────────────────────────────

import json as _json
from pathlib import Path as _Path

_TUTORIAL_DIR = _Path(__file__).resolve().parent.parent / "content" / "baseball-tutorial"


def _tutorial_manifest_path():
    return _TUTORIAL_DIR / "manifest.json"


def _load_tutorial_manifest():
    p = _tutorial_manifest_path()
    if not p.exists():
        return {"categories": [], "glossary": {}}
    return _json.loads(p.read_text(encoding="utf-8"))


def _save_tutorial_manifest(data):
    p = _tutorial_manifest_path()
    p.write_text(_json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _parse_tutorial_frontmatter(raw):
    """Extract YAML-like frontmatter and body from markdown."""
    fm = {}
    body = raw
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", raw, re.DOTALL)
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                fm[k.strip()] = v.strip()
        body = raw[m.end():]
    return fm, body


@admin_bp.get("/tutorial/manifest")
def tutorial_get_manifest():
    """Return the full tutorial manifest for the admin editor."""
    guard = _require_admin()
    if guard:
        return guard
    try:
        manifest = _load_tutorial_manifest()
        return jsonify(ok=True, manifest=manifest)
    except Exception as e:
        logging.exception("tutorial_get_manifest failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.get("/tutorial/article/<category_id>/<article_id>")
def tutorial_get_article(category_id, article_id):
    """Return article markdown content for editing."""
    guard = _require_admin()
    if guard:
        return guard
    try:
        manifest = _load_tutorial_manifest()
        cat = next((c for c in manifest["categories"] if c["id"] == category_id), None)
        if not cat:
            return jsonify(ok=False, error="category_not_found"), 404
        art = next((a for a in cat.get("articles", []) if a["id"] == article_id), None)
        if not art:
            return jsonify(ok=False, error="article_not_found"), 404

        fpath = _TUTORIAL_DIR / art["file"]
        if not fpath.exists():
            return jsonify(ok=True, article=art, markdown="", frontmatter={})

        raw = fpath.read_text(encoding="utf-8")
        fm, body = _parse_tutorial_frontmatter(raw)
        return jsonify(ok=True, article=art, markdown=body, frontmatter=fm)
    except Exception as e:
        logging.exception("tutorial_get_article failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.put("/tutorial/article/<category_id>/<article_id>")
def tutorial_save_article(category_id, article_id):
    """Save article markdown content and manifest metadata."""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        data = request.get_json(force=True)
        markdown = data.get("markdown", "")
        title = data.get("title", "")
        summary = data.get("summary", "")
        tags = data.get("tags", [])
        league_filter = data.get("leagueFilter")
        related = data.get("relatedArticles", [])
        last_updated = data.get("lastUpdated", "")

        manifest = _load_tutorial_manifest()
        cat = next((c for c in manifest["categories"] if c["id"] == category_id), None)
        if not cat:
            return jsonify(ok=False, error="category_not_found"), 404
        art = next((a for a in cat.get("articles", []) if a["id"] == article_id), None)
        if not art:
            return jsonify(ok=False, error="article_not_found"), 404

        # Update manifest metadata
        if title:
            art["title"] = title
        if summary:
            art["summary"] = summary
        art["tags"] = tags
        art["leagueFilter"] = league_filter
        art["relatedArticles"] = related

        _save_tutorial_manifest(manifest)

        # Write the markdown file with frontmatter
        fpath = _TUTORIAL_DIR / art["file"]
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fm_block = f"---\ntitle: {title or art['title']}\nlastUpdated: {last_updated}\n---\n\n"
        fpath.write_text(fm_block + markdown, encoding="utf-8")

        return jsonify(ok=True)
    except Exception as e:
        logging.exception("tutorial_save_article failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.post("/tutorial/article/<category_id>")
def tutorial_create_article(category_id):
    """Create a new article in a category."""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        data = request.get_json(force=True)
        article_id = data.get("id", "").strip()
        title = data.get("title", "").strip()
        summary = data.get("summary", "").strip()
        if not article_id or not title:
            return jsonify(ok=False, error="id and title are required"), 400

        # Validate slug
        if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", article_id):
            return jsonify(ok=False, error="id must be a URL-safe slug (lowercase, hyphens)"), 400

        manifest = _load_tutorial_manifest()
        cat = next((c for c in manifest["categories"] if c["id"] == category_id), None)
        if not cat:
            return jsonify(ok=False, error="category_not_found"), 404

        # Check for duplicate
        if any(a["id"] == article_id for a in cat.get("articles", [])):
            return jsonify(ok=False, error="article_id_already_exists"), 409

        file_path = f"{category_id}/{article_id}.md"
        max_order = max((a["order"] for a in cat.get("articles", [])), default=0)

        new_art = {
            "id": article_id,
            "file": file_path,
            "title": title,
            "summary": summary or title,
            "order": max_order + 1,
            "tags": data.get("tags", []),
            "leagueFilter": data.get("leagueFilter"),
            "relatedArticles": data.get("relatedArticles", []),
        }
        cat.setdefault("articles", []).append(new_art)
        _save_tutorial_manifest(manifest)

        # Create the markdown file
        fpath = _TUTORIAL_DIR / file_path
        fpath.parent.mkdir(parents=True, exist_ok=True)
        today = data.get("lastUpdated", "")
        fm_block = f"---\ntitle: {title}\nlastUpdated: {today}\n---\n\n"
        fpath.write_text(fm_block + data.get("markdown", ""), encoding="utf-8")

        return jsonify(ok=True, article=new_art), 201
    except Exception as e:
        logging.exception("tutorial_create_article failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.delete("/tutorial/article/<category_id>/<article_id>")
def tutorial_delete_article(category_id, article_id):
    """Delete an article from a category."""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        manifest = _load_tutorial_manifest()
        cat = next((c for c in manifest["categories"] if c["id"] == category_id), None)
        if not cat:
            return jsonify(ok=False, error="category_not_found"), 404

        art = next((a for a in cat.get("articles", []) if a["id"] == article_id), None)
        if not art:
            return jsonify(ok=False, error="article_not_found"), 404

        # Remove from manifest
        cat["articles"] = [a for a in cat["articles"] if a["id"] != article_id]
        _save_tutorial_manifest(manifest)

        # Delete the file
        fpath = _TUTORIAL_DIR / art["file"]
        if fpath.exists():
            fpath.unlink()

        return jsonify(ok=True)
    except Exception as e:
        logging.exception("tutorial_delete_article failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.post("/tutorial/category")
def tutorial_create_category():
    """Create a new category."""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        data = request.get_json(force=True)
        cat_id = data.get("id", "").strip()
        title = data.get("title", "").strip()
        if not cat_id or not title:
            return jsonify(ok=False, error="id and title are required"), 400

        if not re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", cat_id):
            return jsonify(ok=False, error="id must be a URL-safe slug"), 400

        manifest = _load_tutorial_manifest()
        if any(c["id"] == cat_id for c in manifest["categories"]):
            return jsonify(ok=False, error="category_id_already_exists"), 409

        max_order = max((c["order"] for c in manifest["categories"]), default=0)
        new_cat = {
            "id": cat_id,
            "title": title,
            "icon": data.get("icon", "compass"),
            "description": data.get("description", ""),
            "order": max_order + 1,
            "leagueFilter": data.get("leagueFilter"),
            "articles": [],
        }
        manifest["categories"].append(new_cat)
        _save_tutorial_manifest(manifest)

        # Create the directory
        (_TUTORIAL_DIR / cat_id).mkdir(parents=True, exist_ok=True)

        return jsonify(ok=True, category=new_cat), 201
    except Exception as e:
        logging.exception("tutorial_create_category failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.put("/tutorial/category/<category_id>")
def tutorial_update_category(category_id):
    """Update category metadata (title, icon, description, order, leagueFilter)."""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        data = request.get_json(force=True)
        manifest = _load_tutorial_manifest()
        cat = next((c for c in manifest["categories"] if c["id"] == category_id), None)
        if not cat:
            return jsonify(ok=False, error="category_not_found"), 404

        for field in ("title", "icon", "description", "order", "leagueFilter"):
            if field in data:
                cat[field] = data[field]

        _save_tutorial_manifest(manifest)
        return jsonify(ok=True, category=cat)
    except Exception as e:
        logging.exception("tutorial_update_category failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.delete("/tutorial/category/<category_id>")
def tutorial_delete_category(category_id):
    """Delete a category and all its articles."""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        manifest = _load_tutorial_manifest()
        cat = next((c for c in manifest["categories"] if c["id"] == category_id), None)
        if not cat:
            return jsonify(ok=False, error="category_not_found"), 404

        # Delete all article files
        for art in cat.get("articles", []):
            fpath = _TUTORIAL_DIR / art["file"]
            if fpath.exists():
                fpath.unlink()

        # Remove category directory if empty
        cat_dir = _TUTORIAL_DIR / category_id
        if cat_dir.is_dir():
            try:
                cat_dir.rmdir()
            except OSError:
                pass  # not empty, leave it

        manifest["categories"] = [c for c in manifest["categories"] if c["id"] != category_id]
        _save_tutorial_manifest(manifest)

        return jsonify(ok=True)
    except Exception as e:
        logging.exception("tutorial_delete_category failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.put("/tutorial/glossary")
def tutorial_update_glossary():
    """Replace the glossary in the manifest."""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        data = request.get_json(force=True)
        glossary = data.get("glossary", {})
        if not isinstance(glossary, dict):
            return jsonify(ok=False, error="glossary must be an object"), 400

        manifest = _load_tutorial_manifest()
        manifest["glossary"] = glossary
        _save_tutorial_manifest(manifest)
        return jsonify(ok=True)
    except Exception as e:
        logging.exception("tutorial_update_glossary failed")
        return jsonify(ok=False, error=str(e)), 500


@admin_bp.put("/tutorial/reorder")
def tutorial_reorder():
    """Reorder categories and/or articles. Body: { categories: [{id, order}], articles: {catId: [{id, order}]} }"""
    guard = _require_admin()
    if guard:
        return guard
    if not _writes_allowed():
        return jsonify(ok=False, error="write_mode_disabled"), 403
    try:
        data = request.get_json(force=True)
        manifest = _load_tutorial_manifest()

        # Reorder categories
        cat_orders = {item["id"]: item["order"] for item in data.get("categories", [])}
        for cat in manifest["categories"]:
            if cat["id"] in cat_orders:
                cat["order"] = cat_orders[cat["id"]]

        # Reorder articles within categories
        art_orders = data.get("articles", {})
        for cat in manifest["categories"]:
            if cat["id"] in art_orders:
                order_map = {item["id"]: item["order"] for item in art_orders[cat["id"]]}
                for art in cat.get("articles", []):
                    if art["id"] in order_map:
                        art["order"] = order_map[art["id"]]

        _save_tutorial_manifest(manifest)
        return jsonify(ok=True)
    except Exception as e:
        logging.exception("tutorial_reorder failed")
        return jsonify(ok=False, error=str(e)), 500


# ---------------------------------------------------------------------------
# Offseason Checklist (read-only status of the season rollover steps)
# ---------------------------------------------------------------------------

_OC_MLB_ROUNDS = ("WC", "DS", "CS", "WS")


def _oc_col_exists(conn, table: str, column: str) -> bool:
    from sqlalchemy import text as sa_text
    return bool(conn.execute(sa_text(
        "SELECT COUNT(*) FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c"
    ), {"t": table, "c": column}).scalar())


def _oc_step(key, order, title, fn, *, manual=False, action=None, not_built=False):
    """Run one detector; a failure becomes done=None with the error in detail
    instead of failing the whole checklist."""
    step = {
        "key": key, "order": order, "title": title,
        "done": None, "detail": "", "action": action, "manual": manual,
        "not_built": not_built,
    }
    try:
        done, detail, extra = fn()
        step["done"] = done
        step["detail"] = detail
        if extra:
            step.update(extra)
    except Exception as e:  # noqa: BLE001 - surfaced to the admin, not hidden
        logging.warning("offseason_checklist: step %s failed: %s", key, e)
        step["done"] = None
        step["detail"] = f"Could not evaluate: {e}"
    return step


def _build_offseason_checklist(conn, league_year_id: int) -> dict:
    from sqlalchemy import text as sa_text

    ly = conn.execute(sa_text(
        "SELECT id, league_year, weeks_in_season FROM league_years WHERE id = :id"
    ), {"id": league_year_id}).mappings().first()
    if not ly:
        raise ValueError(f"league_year_id {league_year_id} not found")
    L = int(ly["id"])
    Y = int(ly["league_year"])
    next_year = Y + 1

    # ---- shared context (each guarded) ----
    ts = None
    phase = None
    try:
        from services.timestamp import get_current_timestamp, get_current_phase
        ts = get_current_timestamp()
        if ts:
            phase = get_current_phase(ts)
    except Exception as e:  # noqa: BLE001
        logging.warning("offseason_checklist: timestamp unavailable: %s", e)

    ts_flags = None
    if ts:
        ts_flags = {
            "Season": ts.get("Season"),
            "SeasonID": ts.get("SeasonID"),
            "Week": ts.get("Week"),
            "IsOffSeason": ts.get("IsOffSeason"),
            "IsFreeAgencyLocked": ts.get("IsFreeAgencyLocked"),
            "IsDraftTime": ts.get("IsDraftTime"),
            "IsRecruitingLocked": ts.get("IsRecruitingLocked"),
            "FreeAgencyRound": ts.get("FreeAgencyRound"),
            "RunGames": ts.get("RunGames"),
        }

    next_ly = None
    try:
        next_ly = conn.execute(sa_text(
            "SELECT id, league_year, weeks_in_season FROM league_years WHERE league_year = :y"
        ), {"y": next_year}).mappings().first()
    except Exception as e:  # noqa: BLE001
        logging.warning("offseason_checklist: next league_years lookup failed: %s", e)
    next_ly_id = int(next_ly["id"]) if next_ly else None

    league_state = None
    try:
        league_state = conn.execute(sa_text(
            "SELECT current_league_year_id, current_game_week_id FROM league_state WHERE id = 1"
        )).mappings().first()
    except Exception as e:  # noqa: BLE001
        logging.warning("offseason_checklist: league_state unavailable: %s", e)

    ws_complete_holder = {"done": False}

    # ---- 1. World Series ----
    def s_world_series():
        rows = conn.execute(sa_text(
            "SELECT round, status, COUNT(*) AS n FROM playoff_series "
            "WHERE league_year_id = :L AND league_level = 9 GROUP BY round, status"
        ), {"L": L}).mappings().all()
        if not rows:
            return False, ("No MLB (level 9) bracket rows exist for this league year yet. "
                           "Create the bracket in Playoffs and sim it."), {"bracket_exists": False}
        per_round = {}
        for r in rows:
            d = per_round.setdefault(r["round"], {"total": 0, "complete": 0})
            d["total"] += int(r["n"])
            if r["status"] == "complete":
                d["complete"] += int(r["n"])
        parts = []
        for rnd in _OC_MLB_ROUNDS:
            d = per_round.get(rnd)
            parts.append(f"{rnd} {d['complete']}/{d['total']}" if d else f"{rnd} -/-")
        ws = per_round.get("WS", {"total": 0, "complete": 0})
        done = ws["complete"] > 0
        ws_complete_holder["done"] = done
        detail = ("World Series complete. " if done else "World Series not complete. ")
        detail += "Series complete per round: " + ", ".join(parts)
        return done, detail, {"bracket_exists": True, "rounds": per_round}

    # ---- 2. Postseason awards ----
    def s_awards():
        rows = conn.execute(sa_text(
            "SELECT award_code, COUNT(*) AS n FROM player_awards "
            "WHERE league_year_id = :L AND award_code IN ('world_series', 'pennant') "
            "GROUP BY award_code"
        ), {"L": L}).mappings().all()
        counts = {r["award_code"]: int(r["n"]) for r in rows}
        ws_n = counts.get("world_series", 0)
        pen_n = counts.get("pennant", 0)
        done = ws_n > 0
        detail = f"world_series awards: {ws_n}, pennant awards: {pen_n}. "
        if done:
            detail += "Recorded."
        elif not ws_complete_holder["done"]:
            detail += "Written automatically when the WS clinches; waiting on step 1."
        else:
            detail += "WS is complete but no world_series awards exist - run the backfill (idempotent)."
        return done, detail, {"counts": counts}

    # ---- 3/4. Books claim columns ----
    def _claim(col, label):
        def fn():
            if not _oc_col_exists(conn, "league_years", col):
                return False, (f"league_years.{col} column does not exist yet "
                               "(apply migrations/add_league_years_books_run_at.sql); treated as not run."), {"column_exists": False}
            val = conn.execute(sa_text(
                f"SELECT `{col}` FROM league_years WHERE id = :L"
            ), {"L": L}).scalar()
            if val:
                return True, f"{label} ran at {val}.", {"ran_at": str(val)}
            return False, f"{label} has not been run for {Y} (league_years.{col} is NULL).", {"ran_at": None}
        return fn

    # ---- 5. End season ----
    def s_end_season():
        if not _oc_col_exists(conn, "league_years", "season_ended_at"):
            hint = ""
            if ts_flags and ts_flags.get("IsOffSeason") and ts_flags.get("Season") == Y:
                hint = (" Timestamp is already in the offseason for this year, so it may have been "
                        "ended before the claim column existed.")
            return False, ("league_years.season_ended_at does not exist yet (end-season adds it lazily); "
                           "treated as not ended." + hint), {"column_exists": False}
        val = conn.execute(sa_text(
            "SELECT season_ended_at FROM league_years WHERE id = :L"
        ), {"L": L}).scalar()
        if val:
            return True, (f"Season ended at {val}. The End Regular Season card refuses a second run; "
                          "see the runbook if it must be re-run."), {"ended_at": str(val)}
        return False, ("Season not ended. Use the End Regular Season card above "
                       "(POST /api/v1/games/end-season). One-shot: refuses a second call; refuses while "
                       "the WS is incomplete unless force=true; applies the 16-week offseason injury tick."), {"ended_at": None}

    # ---- 6. Archive ----
    def s_archive():
        gbl = int(conn.execute(sa_text(
            "SELECT COUNT(*) FROM game_batting_lines WHERE league_year_id = :L"), {"L": L}).scalar() or 0)
        pfs = int(conn.execute(sa_text(
            "SELECT COUNT(*) FROM player_fatigue_state WHERE league_year_id = :L"), {"L": L}).scalar() or 0)
        done = gbl == 0 and pfs == 0
        if done:
            detail = ("No per-game batting lines or fatigue rows remain for this year "
                      "(archive has run, or nothing was ever simulated).")
        else:
            detail = (f"{gbl:,} game_batting_lines and {pfs:,} player_fatigue_state rows still present. "
                      "Use the Season Archive card (Dry Run unchecked) only after step 5.")
        return done, detail, {"game_batting_lines": gbl, "player_fatigue_state": pfs}

    # ---- 7-9. Phase-driven (manual confirm) ----
    def _flags_str():
        if not ts_flags:
            return "timestamp unavailable"
        return (f"phase={phase}, is_offseason={ts_flags['IsOffSeason']}, "
                f"is_free_agency_locked={ts_flags['IsFreeAgencyLocked']}, "
                f"free_agency_round={ts_flags['FreeAgencyRound']}, "
                f"is_draft_time={ts_flags['IsDraftTime']}, "
                f"is_recruiting_locked={ts_flags['IsRecruitingLocked']}")

    def s_free_agency():
        if not ts_flags:
            return None, "Timestamp unavailable; cannot show FA phase flags.", None
        if phase == "FREE_AGENCY":
            return None, (f"Free agency is OPEN now (round {ts_flags['FreeAgencyRound']}). "
                          f"Each 'Advance FA Round' moves active auctions one phase "
                          f"(open -> listening -> finalize -> signed). "
                          f"In progress - confirm complete manually. {_flags_str()}"), None
        return None, (f"No completion signal exists for FA; window is locked. Confirm "
                      f"manually that FA was run for {Y}. {_flags_str()}"), None

    def s_draft():
        if not ts_flags:
            return None, "Timestamp unavailable; cannot show draft phase flags.", None
        if phase == "DRAFT":
            return None, (f"Draft is OPEN now (is_draft_time=true). In progress - confirm complete "
                          f"manually. {_flags_str()}"), None
        return None, (f"No completion signal exists for the draft. Confirm manually that the draft "
                      f"was run for {Y}. {_flags_str()}"), None

    def s_recruiting():
        if not ts_flags:
            return None, "Timestamp unavailable; cannot show recruiting phase flags.", None
        if phase == "RECRUITING":
            return None, (f"Recruiting is OPEN now (is_recruiting_locked=false). In progress - "
                          f"confirm complete manually. {_flags_str()}"), None
        return None, (f"No completion signal exists for recruiting. Confirm manually that "
                      f"recruiting was run for {Y}. {_flags_str()}"), None

    # ---- 10. International signing window (offseason) ----
    def s_ifa():
        if not next_ly_id:
            return False, (f"league_years row for {next_year} does not exist yet; End Season creates it "
                           "together with the international signing window and bonus pools."), None
        row = conn.execute(sa_text(
            "SELECT status, current_week, total_weeks FROM ifa_state WHERE league_year_id = :id"
        ), {"id": next_ly_id}).mappings().first()
        pools = int(conn.execute(sa_text(
            "SELECT COUNT(*) FROM ifa_bonus_pools WHERE league_year_id = :id"
        ), {"id": next_ly_id}).scalar() or 0)
        extra = {"ifa_status": row["status"] if row else None,
                 "ifa_week": int(row["current_week"]) if row else None,
                 "ifa_total_weeks": int(row["total_weeks"]) if row else None,
                 "ifa_pools": pools}
        if not row:
            return False, (f"No international signing window for {next_year} yet: End Season (step 5) "
                           "creates it with the bonus pools."), extra
        week, total = int(row["current_week"]), int(row["total_weeks"])
        if row["status"] == "complete":
            return True, (f"International signing window for {next_year} complete (week {week} of {total}). "
                          "Unsigned players stay in the international pool for next year."), extra
        if row["status"] == "pending":
            return False, (f"Window for {next_year} not started ({pools} bonus pools ready, ranked by {Y} "
                           f"standings). Advance once to open it; then advance it week by week to {total}. "
                           "Auction stages last 3 weeks each; bonuses are charged when a player signs."), extra
        return False, (f"Window for {next_year} open: week {week} of {total}. Advance it week by week; "
                       f"at week {total} the last auctions are settled and the window closes."), extra

    # ---- 11. Retirements / amateur class ----
    def s_retirements():
        # Automatic since 2026-11-08: graduation, retirements and the new HS/INTAM
        # classes run inside end-season; walk-ons are placed when the draft completes.
        try:
            retired = int(conn.execute(sa_text(
                "SELECT COUNT(*) FROM player_retirements WHERE league_year_id = :lyid"
            ), {"lyid": league_year_id}).scalar() or 0)
        except Exception:
            return None, ("player_retirements table missing: apply "
                          "migrations/season2_amateur_pipeline.sql before end-season."), None
        ended = False
        if _oc_col_exists(conn, "league_years", "season_ended_at"):
            ended = bool(conn.execute(sa_text(
                "SELECT season_ended_at FROM league_years WHERE id = :L"), {"L": L}).scalar())
        if ended or retired:
            return True, (f"Done inside End Season: {retired} retirement(s) recorded for this year; "
                          "HS/college graduation and the new amateur classes ran with it."), {
                "retired": retired}
        return False, ("Runs automatically as part of End Season (step 5); nothing to do here. "
                       "Sizes/thresholds: league_config."), {"retired": retired}

    # ---- 12. Next league year ----
    def s_next_year():
        if not next_ly:
            return False, (f"league_years row for {next_year} does not exist. End Season (step 5) "
                           "creates it automatically (row + game_weeks) and moves the calendar to "
                           f"{next_year}; the Create button below does the same ahead of time."), {
                "next_league_year_id": None}
        gw = int(conn.execute(sa_text(
            "SELECT COUNT(*) FROM game_weeks WHERE league_year_id = :id"), {"id": next_ly_id}).scalar() or 0)
        need = int(next_ly["weeks_in_season"] or 0)
        done = gw >= need and need > 0
        detail = f"league_years id={next_ly_id} for {next_year} exists; game_weeks {gw}/{need}."
        if not done:
            detail += (" game_weeks are short - the initialize endpoint refuses to re-run once the "
                       "row exists; insert the missing weeks by hand.")
        return done, detail, {"next_league_year_id": next_ly_id, "game_weeks": gw, "weeks_in_season": need}

    # ---- 13. Schedule ----
    def s_schedule():
        season_id = conn.execute(sa_text(
            "SELECT id FROM seasons WHERE year = :y"), {"y": next_year}).scalar()
        if season_id is None:
            return False, (f"No seasons row with year={next_year}; the schedule generator cannot "
                           "target it until one exists."), {"season_id": None, "games": 0}
        rows = conn.execute(sa_text(
            "SELECT league_level, COUNT(*) AS n FROM gamelist WHERE season = :s "
            "GROUP BY league_level ORDER BY league_level"
        ), {"s": int(season_id)}).mappings().all()
        total = sum(int(r["n"]) for r in rows)
        by_level = {str(r["league_level"]): int(r["n"]) for r in rows}
        if total == 0:
            return False, (f"No gamelist rows for season id {season_id} ({next_year}). Generate "
                           "schedules in Schedule Generator (POST /admin/schedule/generate, "
                           f"league_year={next_year}) for every level."), {"season_id": int(season_id), "games": 0}
        lv = ", ".join(f"L{k}: {v:,}" for k, v in by_level.items())
        return True, (f"{total:,} games scheduled for {next_year} (season id {season_id}). "
                      f"Per level - {lv}."), {"season_id": int(season_id), "games": total, "by_level": by_level}

    # ---- 14. Preseason training camp ----
    def s_camp():
        if not next_ly_id:
            return False, (f"league_years row for {next_year} does not exist yet; camp for {next_year} "
                           "runs after it is created (step 12)."), None
        from services.training_camp import camp_run
        run = camp_run(conn, next_ly_id)
        if run:
            return True, (f"Camp for {next_year} applied at {run['applied_at']}: {run['applied']} player(s), "
                          f"{run['skipped']} skipped (focus set by an org that no longer holds the player)."), {
                "camp_applied": run["applied"], "camp_skipped": run["skipped"]}
        try:
            pending = int(conn.execute(sa_text(
                "SELECT COUNT(*) FROM training_camp_focus WHERE league_year_id = :id"
            ), {"id": next_ly_id}).scalar() or 0)
        except Exception:
            return None, ("training_camp_focus table missing: apply "
                          "migrations/season2_progression_camp.sql."), None
        try:
            drills = int(conn.execute(sa_text(
                "SELECT COUNT(*) FROM player_practice WHERE league_year_id = :id "
                "AND camp_position IS NOT NULL"), {"id": next_ly_id}).scalar() or 0)
        except Exception:
            drills = None
        drill_txt = ("position drills unavailable (apply migrations/season2_position_familiarity.sql)"
                     if drills is None else f"{drills} position drill(s)")
        return False, (f"{pending} focus skill(s) and {drill_txt} set for {next_year}. Run after free "
                       "agency, trades and the draft are settled and before opening day: it replays this "
                       "offseason's progression dice at the camp grade for each focus skill, grants the "
                       f"position drills and locks both for {next_year}. If this step is skipped, Start "
                       "New Season runs it automatically."), {
            "pending_focus": pending, "pending_position_drills": drills}

    # ---- 15. Start new season ----
    def s_start_new():
        if not ts_flags:
            return None, "Timestamp unavailable.", None
        ts_ok = ts_flags.get("Season") == next_year and not ts_flags.get("IsOffSeason")
        ls_id = None
        if league_state and league_state.get("current_league_year_id") is not None:
            ls_id = int(league_state["current_league_year_id"])
        ls_ok = next_ly_id is not None and ls_id == next_ly_id
        extra = {"league_state_league_year_id": ls_id}
        if ts_ok and ls_ok:
            return True, f"Regular season {next_year} is under way (week {ts_flags.get('Week')}); league_state.current_league_year_id={ls_id}.", extra
        if ts_flags.get("Season") == next_year and ts_flags.get("IsOffSeason"):
            return False, (f"Calendar is on {next_year} (offseason, phase {phase}). Finish FA, draft and "
                           f"recruiting, generate the schedule, then use the Start New Season card with "
                           f"league_year_id={next_ly_id}."), extra
        if ts_ok and not ls_ok:
            return False, (f"Timestamp is on {next_year} but league_state.current_league_year_id={ls_id} "
                           f"(expected {next_ly_id})."), extra
        target = next_ly_id if next_ly_id else "<create it in step 12>"
        return False, (f"Timestamp is still on {ts_flags.get('Season')} (phase {phase}); "
                       f"league_state.current_league_year_id={ls_id}. Use the Start New Season card "
                       f"with league_year_id={target}."), extra

    pw = {"header": "X-Admin-Password"}
    steps = [
        _oc_step("world_series", 1, "World Series complete", s_world_series),
        _oc_step("postseason_awards", 2, "Postseason awards recorded", s_awards,
                 action={"method": "POST", "url": "/api/v1/awards/sync-postseason",
                         "body": {"league_year_id": L}, "label": "Backfill awards"}),
        _oc_step("playoff_revenue", 3, "Playoff revenue books",
                 _claim("playoff_revenue_run_at", "Playoff revenue"),
                 action={"method": "POST", "url": "/admin/run-playoff-revenue",
                         "body": {"league_year": Y}, "label": "Run playoff revenue", **pw}),
        _oc_step("year_end_interest", 4, "Year-end interest",
                 _claim("interest_run_at", "Year-end interest"),
                 action={"method": "POST", "url": "/admin/run-year-end-interest",
                         "body": {"league_year": Y}, "label": "Run interest", **pw}),
        _oc_step("end_season", 5, "End Season", s_end_season),
        _oc_step("archive_season", 6, "Archive Season", s_archive),
        _oc_step("free_agency", 7, "Free Agency", s_free_agency, manual=True),
        _oc_step("draft", 8, "Draft", s_draft, manual=True),
        _oc_step("recruiting", 9, "Recruiting", s_recruiting, manual=True),
        _oc_step("ifa_window", 10, f"International signing window for {next_year}", s_ifa,
                 action=None if not next_ly_id else {
                     "method": "POST", "url": "/api/v1/ifa/advance-week",
                     "body": {"league_year_id": next_ly_id}, "label": "Advance IFA week", **pw}),
        _oc_step("retirements", 11, "Retirements and new amateur class", s_retirements),
        _oc_step("next_league_year", 12, f"Initialize league year {next_year}", s_next_year,
                 action=None if next_ly else {
                     "method": "POST", "url": "/admin/initialize-next-league-year",
                     "body": {"league_year": Y}, "label": f"Create {next_year}",
                     "confirm": True, **pw}),
        _oc_step("schedule", 13, f"Generate {next_year} schedule", s_schedule),
        _oc_step("training_camp", 14, f"Training camp for {next_year}", s_camp,
                 action=None if not next_ly_id else {
                     "method": "POST", "url": "/admin/training-camp/apply",
                     "body": {"league_year_id": next_ly_id}, "label": "Apply training camp",
                     "confirm": True, **pw}),
        _oc_step("start_new_season", 15, "Start New Season", s_start_new),
    ]

    # Enforce order in the card: hide/annotate Run buttons whose prerequisites
    # are not met, and drop the button once a step is done.
    by_key = {s["key"]: s for s in steps}
    if not by_key["world_series"]["done"]:
        for k in ("postseason_awards", "playoff_revenue"):
            if by_key[k]["action"]:
                by_key[k]["action"] = dict(by_key[k]["action"], blocked="World Series is not complete")
    for k in ("training_camp", "ifa_window"):
        if by_key["end_season"]["done"] is not True and by_key[k]["action"]:
            by_key[k]["action"] = dict(by_key[k]["action"], blocked="End Season has not run")
    for s in steps:
        if s["done"] is True and s["action"]:
            s["action"] = None

    league_years = [
        {"id": int(r["id"]), "league_year": int(r["league_year"])}
        for r in conn.execute(sa_text(
            "SELECT id, league_year FROM league_years ORDER BY league_year")).mappings().all()
    ]

    return {
        "league_year_id": L,
        "league_year": Y,
        "next_league_year": next_year,
        "next_league_year_id": next_ly_id,
        "phase": phase,
        "timestamp": ts_flags,
        "league_state": dict(league_state) if league_state else None,
        "league_years": league_years,
        "steps": steps,
    }


@admin_bp.get("/offseason/checklist")
def admin_offseason_checklist():
    """
    Read-only status of the ordered season-rollover steps.

    GET /admin/offseason/checklist?league_year_id=L
    Defaults to league_state.current_league_year_id, then the timestamp's
    Season, then the highest league_years.id.
    """
    guard = _require_admin()
    if guard:
        return guard
    league_year_id = request.args.get("league_year_id", type=int)
    try:
        from db import get_engine
        from sqlalchemy import text as sa_text
        engine = get_engine()
        with engine.connect() as conn:
            if not league_year_id:
                try:
                    league_year_id = conn.execute(sa_text(
                        "SELECT current_league_year_id FROM league_state WHERE id = 1")).scalar()
                except Exception:  # noqa: BLE001
                    league_year_id = None
            if not league_year_id:
                try:
                    from services.timestamp import get_current_timestamp
                    ts = get_current_timestamp() or {}
                    if ts.get("Season"):
                        league_year_id = conn.execute(sa_text(
                            "SELECT id FROM league_years WHERE league_year = :y"),
                            {"y": ts["Season"]}).scalar()
                except Exception:  # noqa: BLE001
                    league_year_id = None
            if not league_year_id:
                league_year_id = conn.execute(sa_text("SELECT MAX(id) FROM league_years")).scalar()
            if not league_year_id:
                return jsonify(ok=False, error="no_league_years", message="league_years is empty"), 404
            result = _build_offseason_checklist(conn, int(league_year_id))
        return jsonify(ok=True, **result)
    except ValueError as e:
        return jsonify(ok=False, error="not_found", message=str(e)), 404
    except Exception as e:
        logging.exception("offseason_checklist_failed")
        return jsonify(ok=False, error="checklist_error", message=str(e)), 500


# ---------------------------------------------------------------------------
# Route modules split out of this file (registered on admin_bp at import).
# ---------------------------------------------------------------------------
from admin import routes_summary  # noqa: E402,F401
from admin import routes_jobs  # noqa: E402,F401
from admin import routes_timeline  # noqa: E402,F401
from admin import routes_assignments  # noqa: E402,F401
from admin import routes_progression  # noqa: E402,F401
from admin import routes_discord  # noqa: E402,F401


# ---------------------------------------------------------------------------
# Roster rules: limits and injured-list terms (services/roster_rules.py)
# ---------------------------------------------------------------------------

@admin_bp.get("/roster-rules")
def admin_roster_rules():
    """The roster rules as set, and whether they are turned on."""
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    from services import roster_rules
    with get_engine().connect() as conn:
        return jsonify(installed=roster_rules.installed(conn),
                       settings=roster_rules.get_settings(conn),
                       clock=roster_rules.season_clock(conn)), 200


@admin_bp.post("/roster-rules")
def admin_roster_rules_save():
    """Change the roster rules. Body: any of enforce_limits, il_min_weeks,
    il_requires_injury."""
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    from services import roster_rules
    try:
        with get_engine().begin() as conn:
            settings = roster_rules.save_settings(conn, request.get_json(silent=True) or {})
        return jsonify(ok=True, settings=settings), 200
    except ValueError as e:
        return jsonify(ok=False, error="validation", message=str(e)), 400


# ---------------------------------------------------------------------------
# Staff history: who ran each organization (services/staff_history.py)
# ---------------------------------------------------------------------------

def _staff_call(build, *, write=False):
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    try:
        engine = get_engine()
        with (engine.begin() if write else engine.connect()) as conn:
            return jsonify(ok=True, **build(conn)), 200
    except ValueError as e:
        return jsonify(ok=False, error="validation", message=str(e)), 400


@admin_bp.get("/staff-history")
def admin_staff_history():
    """Every staff term. Query: league_year_id, org_id (both optional)."""
    from services import staff_history
    return _staff_call(lambda conn: {
        "installed": staff_history.installed(conn),
        "roles": staff_history.ROLE_LABELS,
        **staff_history.choices(conn),
        "terms": staff_history.list_terms(conn, request.args.get("league_year_id", type=int),
                                          request.args.get("org_id", type=int)),
    })


@admin_bp.post("/staff-history")
def admin_staff_history_add():
    """Add a term. Body: org_id, league_year_id, role, username, first_week?,
    last_week?, note?"""
    from services import staff_history
    body = request.get_json(silent=True) or {}
    if not body.get("org_id") or not body.get("league_year_id"):
        return jsonify(ok=False, error="validation", message="org_id and league_year_id are required"), 400
    return _staff_call(lambda conn: {"term": staff_history.add_term(
        conn, int(body["org_id"]), int(body["league_year_id"]), body, "admin")}, write=True)


@admin_bp.put("/staff-history/<int:term_id>")
def admin_staff_history_update(term_id: int):
    """Change a term. Body: role, username, first_week?, last_week?, note?"""
    from services import staff_history
    body = request.get_json(silent=True) or {}
    return _staff_call(lambda conn: {"term": staff_history.update_term(
        conn, term_id, body, "admin")}, write=True)


@admin_bp.delete("/staff-history/<int:term_id>")
def admin_staff_history_delete(term_id: int):
    from services import staff_history
    return _staff_call(lambda conn: {"deleted": staff_history.delete_term(conn, term_id)}, write=True)


@admin_bp.post("/staff-history/backfill")
def admin_staff_history_backfill():
    """Fill a past season from the seats as they stand now. Body:
    league_year_id, dry_run (default true)."""
    from services import staff_history
    body = request.get_json(silent=True) or {}
    if not body.get("league_year_id"):
        return jsonify(ok=False, error="validation", message="league_year_id is required"), 400
    return _staff_call(lambda conn: staff_history.backfill(
        conn, int(body["league_year_id"]), dry_run=bool(body.get("dry_run", True))), write=True)


@admin_bp.post("/staff-history/record")
def admin_staff_history_record():
    """Record the seats as they stand now against the current season."""
    from services import staff_history
    return _staff_call(lambda conn: staff_history.record_now(conn), write=True)


# ---------------------------------------------------------------------------
# College five-for-five: the one-time move to five seasons of eligibility
# (services/college_classes.py, docs/college_five_for_five.md)
# ---------------------------------------------------------------------------

@admin_bp.post("/college-five-for-five")
def admin_college_five_for_five():
    """Move every college contract to five seasons and relabel this year's
    draft pool. Body: dry_run (default true). Safe to run again: a contract
    is only ever converted once."""
    guard = _require_admin()
    if guard:
        return guard
    from db import get_engine
    from services import college_classes
    body = request.get_json(silent=True) or {}
    dry_run = bool(body.get("dry_run", True))
    try:
        with get_engine().begin() as conn:
            return jsonify(ok=True, **college_classes.convert_to_five(
                conn, dry_run=dry_run, executed_by="admin")), 200
    except ValueError as e:
        return jsonify(ok=False, error="validation", message=str(e)), 400
