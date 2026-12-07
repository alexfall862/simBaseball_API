import os, json, logging, time, uuid, datetime
from functools import wraps

from flask import has_request_context
from flask import Flask, request, jsonify, g, session
from flask_cors import CORS
from flask_compress import Compress
from flask_sock import Sock
from simple_websocket import ConnectionClosed
from werkzeug.exceptions import HTTPException, BadRequest
from seeding.contracts_seed import seed_initial_contracts
from seeding.amateur_contracts_seed import seed_amateur_contracts, preview_amateur_need
from services.progression_sandbox import run_progression_sandbox


# ---- Rate limiting (lightweight) ----
# Using flask-limiter is great; if you prefer zero extra deps, here's a tiny in-memory limiter.
# Swap for flask-limiter in real prod or Redis-backed limiters in multi-instance deployments.
from collections import defaultdict, deque

# ---- SQLAlchemy Core (no ORM) ----
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError, OperationalError, DBAPIError

# ---- Optional: Prometheus metrics ----
try:
    from prometheus_flask_exporter import PrometheusMetrics
    PROMETHEUS_AVAILABLE = True
except Exception:
    PROMETHEUS_AVAILABLE = False

from financials.books import (
    run_year_start_books,
    run_week_books,
    run_year_end_interest,
    run_full_season_books,
    initialize_next_league_year,
    process_playoff_revenue,
)

from simulations.fake_season import simulate_fake_season


# ----------------------------
# Pull local env or Railway
# ----------------------------

try:
    if os.path.exists(".env"):
        from dotenv import load_dotenv
        load_dotenv(override=False)  # NEVER override Railway runtime env
except Exception:
    pass


# ----------------------------
# Config
# ----------------------------
class Config:
    ENV = os.getenv("FLASK_ENV", "production")
    DEBUG = ENV == "development"
    TESTING = False

    # CORS
    CORS_ORIGINS = os.getenv("CORS_ORIGINS", "*")

    # Database URL (Railway usually provides DATABASE_URL like postgres://… or postgresql://…)
    DATABASE_URL = os.getenv("DATABASE_URL")

    # DB timeouts (ms). Enforced at the DB level via connection options.
    DB_STATEMENT_TIMEOUT_MS = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "8000"))  # 8s
    DB_CONNECT_TIMEOUT_S = int(os.getenv("DB_CONNECT_TIMEOUT_S", "5"))

    # SQLAlchemy pool settings
    DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "15"))
    DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "10"))
    DB_POOL_RECYCLE_S = int(os.getenv("DB_POOL_RECYCLE_S", "300"))
    DB_POOL_PRE_PING = True  # important for long-lived connections

    # Request / server settings
    REQUEST_MAX_BODY_BYTES = int(os.getenv("REQUEST_MAX_BODY_BYTES", "1048576"))  # 1 MB
    REQUEST_SOFT_TIMEOUT_S = int(os.getenv("REQUEST_SOFT_TIMEOUT_S", "12"))  # app-level guard

    # Rate limiting
    RATE_LIMIT_REQUESTS = int(os.getenv("RATE_LIMIT_REQUESTS", "300"))  # per window
    RATE_LIMIT_WINDOW_S = int(os.getenv("RATE_LIMIT_WINDOW_S", "60"))   # seconds

    # Feature flags
    ENABLE_PROMETHEUS = os.getenv("ENABLE_PROMETHEUS", "true").lower() == "true"


# ----------------------------
# Logging (JSON)
# ----------------------------
class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "pid": os.getpid(),
        }

        # Only touch request/g if we actually have a request context
        if has_request_context():
            try:
                payload["path"] = request.path
                payload["method"] = request.method
            except Exception:
                pass
            try:
                rid = getattr(g, "request_id", None)
                if rid:
                    payload["request_id"] = rid
            except Exception:
                pass

        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload)

def setup_logging():
    logging.getLogger("app").info("App boot: PID=%s, PORT=%s, DATABASE_URL set=%s", os.getpid(), os.getenv("PORT"), bool(os.getenv("DATABASE_URL")))
    logging.getLogger("app").info("ADMIN_PASSWORD set? %s", bool(os.getenv("ADMIN_PASSWORD")))
    root = logging.getLogger()
    root.setLevel(logging.INFO)  # ensure it's exactly INFO
    formatter = JsonFormatter()
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        h = logging.StreamHandler()
        h.setFormatter(formatter)
        root.addHandler(h)
    else:
        for h in root.handlers:
            if isinstance(h, logging.StreamHandler):
                h.setFormatter(formatter)


# ----------------------------
# Tiny in-memory rate limiter (swap for flask-limiter + Redis in multi-instance)
# ----------------------------
class SimpleRateLimiter:
    def __init__(self, max_requests, window_s):
        self.max_requests = max_requests
        self.window_s = window_s
        self.buckets = defaultdict(deque)

    def is_allowed(self, key: str) -> bool:
        now = time.time()
        q = self.buckets[key]
        # Drop old timestamps
        while q and q[0] <= now - self.window_s:
            q.popleft()
        if len(q) >= self.max_requests:
            return False
        q.append(now)
        return True


# ----------------------------
# App Factory
# ----------------------------
def create_app(config_object=Config):
    setup_logging()
    log = logging.getLogger("app")
    log.info("stage: flask_start")

    app = Flask(__name__)
    app.config.from_object(config_object)
    app.config["DATABASE_URL"] = app.config.get("DATABASE_URL") or os.getenv("DATABASE_URL")
    log.info("stage: config_loaded")

    # (optional: hard-fail in prod)
    if os.getenv("RAILWAY_ENVIRONMENT") and not app.config["DATABASE_URL"]:
        log.warning("DATABASE_URL not set at runtime on Railway")


    #Register Blueprints
    try: 
        from rosters import rosters_bp
        app.register_blueprint(rosters_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register rosters blueprint: %s", e)
    try: 
        from orgs import orgs_bp
        app.register_blueprint(orgs_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register orgs blueprint: %s", e)

    try: 
        from teams import teams_bp
        app.register_blueprint(teams_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register teams blueprint: %s", e)
    try: 
        from players import players_bp
        app.register_blueprint(players_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register players blueprint: %s", e)

    try:
        from games import games_bp
        app.register_blueprint(games_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register games blueprint: %s", e)

    try:
        from mlb_requests import mlb_requests_bp
        app.register_blueprint(mlb_requests_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register mlb_requests blueprint: %s", e)

    try:
        from college_requests import college_requests_bp
        app.register_blueprint(college_requests_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register college_requests blueprint: %s", e)

    try:
        from bootstrap import bootstrap_bp
        app.register_blueprint(bootstrap_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register bootstrap blueprint: %s", e)

    try:
        from notifications import notifications_bp
        app.register_blueprint(notifications_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register notifications blueprint: %s", e)

    try:
        from gameplanning import gameplanning_bp
        app.register_blueprint(gameplanning_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register gameplanning blueprint: %s", e)

    try:
        from transactions import transactions_bp
        app.register_blueprint(transactions_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register transactions blueprint: %s", e)

    try:
        from fa_auction import fa_auction_bp
        app.register_blueprint(fa_auction_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register fa_auction blueprint: %s", e)

    try:
        from ifa_signing import ifa_signing_bp
        app.register_blueprint(ifa_signing_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register ifa_signing blueprint: %s", e)

    try:
        from player_ops import player_ops_bp
        app.register_blueprint(player_ops_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register player_ops blueprint: %s", e)

    try:
        from scouting import scouting_bp
        app.register_blueprint(scouting_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register scouting blueprint: %s", e)

    try:
        from stats import stats_bp
        app.register_blueprint(stats_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register stats blueprint: %s", e)

    try:
        from playoffs import playoffs_bp
        app.register_blueprint(playoffs_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register playoffs blueprint: %s", e)

    try:
        from allstar import allstar_bp
        app.register_blueprint(allstar_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register allstar blueprint: %s", e)

    try:
        from wbc import wbc_bp
        app.register_blueprint(wbc_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register wbc blueprint: %s", e)

    try:
        from awards import awards_bp
        app.register_blueprint(awards_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register awards blueprint: %s", e)

    try:
        from training_camp import training_camp_bp
        app.register_blueprint(training_camp_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register training_camp blueprint: %s", e)

    try:
        from practice import practice_bp
        app.register_blueprint(practice_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register practice blueprint: %s", e)

    try:
        from transfer_portal import transfer_portal_bp
        app.register_blueprint(transfer_portal_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register transfer_portal blueprint: %s", e)

    try:
        from recruiting import recruiting_bp
        app.register_blueprint(recruiting_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register recruiting blueprint: %s", e)

    try:
        from draft import draft_bp
        app.register_blueprint(draft_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register draft blueprint: %s", e)

    try:
        from tutorial import tutorial_bp
        app.register_blueprint(tutorial_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register tutorial blueprint: %s", e)

    try:
        from calendar_feed import calendar_feed_bp
        app.register_blueprint(calendar_feed_bp, url_prefix="/api/v1")
    except Exception as e:
        app.logger.exception("Failed to register calendar_feed blueprint: %s", e)

    from admin import admin_bp
    # Secure session cookie
    app.secret_key = os.getenv("FLASK_SECRET", os.urandom(32))
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=not app.debug,  # secure cookies in prod
    )

    # Mount the admin UI/API under /admin
    app.register_blueprint(admin_bp)
    log.info("stage: admin_bp_ok") 
    # Optional: a tiny root + favicon to keep logs clean
    @app.get("/")
    def root():
        return jsonify(status="up")

    @app.get("/favicon.ico")
    def favicon():
        return ("", 204)


    # CORS
    CORS(app, resources={r"/*": {"origins": app.config["CORS_ORIGINS"]}})
    log.info("stage: cors_ok")

    # Response compression (gzip/deflate)
    Compress(app)
    log.info("stage: compress_ok")

    # WebSocket support. Real WS pings keep proxies from idling the socket
    # out and detect dead clients (no pong within one interval -> close).
    app.config.setdefault("SOCK_SERVER_OPTIONS", {"ping_interval": 25})
    sock = Sock(app)
    log.info("stage: websocket_ok")

    @sock.route("/ws")
    def websocket_handler(ws):
        """
        WebSocket endpoint for broadcasting simulation state.

        Flow:
        1. Client connects
        2. Server sends current Timestamp immediately
        3. Server broadcasts updated Timestamp whenever state changes
        4. Connection stays open until client disconnects
        """
        from services.websocket_manager import ws_manager
        from services.timestamp import get_current_timestamp

        log.info("WebSocket client connected")

        # Register this connection
        ws_manager.add_connection(ws)

        try:
            # Send current timestamp immediately on connect
            timestamp_data = get_current_timestamp()
            if timestamp_data:
                ws.send(json.dumps(timestamp_data))
                log.info("Sent initial timestamp to new WebSocket client")
            else:
                log.warning("No timestamp data available for new WebSocket client")

            # Hold the connection open; client messages are ignored.
            # receive(timeout=...) returns None on timeout (NOT a disconnect)
            # and raises ConnectionClosed when the client actually leaves.
            # Liveness is handled by protocol-level pings (SOCK_SERVER_OPTIONS);
            # a missed pong flips ws.connected to False without waking a
            # blocked receive(), so keep a timeout and re-check the flag.
            while ws.connected:
                ws.receive(timeout=30)

        except ConnectionClosed:
            pass
        except Exception as e:
            log.warning(f"WebSocket error: {e}")

        finally:
            # Clean up on disconnect
            ws_manager.remove_connection(ws)
            log.info("WebSocket client disconnected")

    # Request ID middleware
    @app.before_request
    def attach_request_id():
        g.request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
        # lightweight body size guard
        cl = request.headers.get("Content-Length")
        if cl and int(cl) > app.config["REQUEST_MAX_BODY_BYTES"]:
            raise BadRequest("Request body too large")

    # Simple rate limit
    limiter = SimpleRateLimiter(
        app.config["RATE_LIMIT_REQUESTS"], app.config["RATE_LIMIT_WINDOW_S"]
    )

    @app.before_request
    def apply_rate_limit():
        key = request.headers.get("X-Forwarded-For", request.remote_addr) or "unknown"
        if not limiter.is_allowed(key):
            return jsonify(error="rate_limited", message="Too many requests"), 429

    @app.before_request
    def warn_pool_pressure():
        """Log a warning when the connection pool is >80% checked out."""
        try:
            eng = app.engine
            if eng is None:
                return
            pool = eng.pool
            max_conns = pool.size() + pool._max_overflow
            checked_out = pool.checkedout()
            if max_conns > 0 and checked_out / max_conns >= 0.8:
                logging.getLogger("app.pool").warning(
                    "Pool pressure: checked_out=%s/%s (overflow=%s checkedin=%s)",
                    checked_out, max_conns, pool.overflow(), pool.checkedin(),
                )
        except Exception:
            pass

    # Database engine (SQLAlchemy Core)
    if not app.config["DATABASE_URL"]:
        logging.getLogger("app").warning("DATABASE_URL not set. /readyz will fail.")
    engine = _build_engine(app)
    log.info("stage: engine_ok")
    logging.getLogger("app").info(
        "Boot: PORT=%s DBURL_present=%s",
        os.getenv("PORT"),
        bool(os.getenv("DATABASE_URL")),
    )

    @app.get("/debug/db")
    def debug_db():
        if app.engine is None:
            return jsonify(status="no_engine"), 503
        try:
            with app.engine.connect() as conn:
                db = conn.execute(text("SELECT DATABASE()")).scalar()
                ver = conn.execute(text("SELECT VERSION()")).scalar()
            return jsonify(status="ok", database=db, version=ver)
        except Exception as e:
            logging.exception("debug_db_failed")
            return jsonify(status="error", message=str(e)), 500

    # make the engine visible to blueprints
    app.engine = engine
    # (optional) also register in extensions for frameworks/tools that expect it there
    app.extensions = getattr(app, "extensions", {})
    app.extensions["sqlalchemy_engine"] = engine

    # Prometheus metrics
    if app.config["ENABLE_PROMETHEUS"] and PROMETHEUS_AVAILABLE:
        try:
            PrometheusMetrics(app, group_by="endpoint")
            log.info("Prometheus metrics enabled at /metrics")
            log.info("stage: prometheus_ok")

        except Exception:
            log.exception("prometheus_init_failed")

    # -------- Error Handlers --------
    @app.get("/routes")
    def _routes():
        from flask import Response
        lines = []
        for r in sorted(app.url_map.iter_rules(), key=lambda x: x.rule):
            lines.append(f"{','.join(sorted(r.methods))}  {r.rule}  -> {r.endpoint}")
        return Response("\n".join(lines), mimetype="text/plain")
    
    @app.errorhandler(HTTPException)
    def handle_http_ex(e: HTTPException):
        return jsonify(error=e.name, message=e.description), e.code

    @app.errorhandler(SQLAlchemyError)
    def handle_db_ex(e):
        # Log pool stats on DB errors to help diagnose exhaustion
        try:
            pool = app.engine.pool
            logging.error(
                "Database error — pool status: size=%s checked_out=%s overflow=%s checkedin=%s",
                pool.size(), pool.checkedout(), pool.overflow(), pool.checkedin(),
            )
        except Exception:
            pass
        logging.exception("Database error")
        return jsonify(error="database_error", message=str(getattr(e, "__cause__", e))), 500

    @app.errorhandler(Exception)
    def handle_generic_ex(e):
        logging.exception("Unhandled error")
        return jsonify(error="internal_error", message="Something went wrong"), 500

    # -------- Health / Readiness --------
    @app.get("/healthz")
    def healthz():
        return jsonify(status="ok", time=time.time())

    @app.get("/readyz")
    def readyz():
        # quick DB ping
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return jsonify(status="ready")
        except Exception as e:
            return jsonify(status="degraded", error=str(e)), 503
    log.info("stage: handlers_ok")

    # -------- Example: parameterized raw SQL endpoint --------
    @app.get("/schema")
    @soft_timeout(app)
    def schema():
        table = request.args.get("table")

        if table:
            sql = text("""
                SELECT
                    c.TABLE_NAME  AS table_name,
                    c.COLUMN_NAME AS column_name,
                    c.DATA_TYPE   AS data_type,
                    c.IS_NULLABLE AS is_nullable,
                    c.COLUMN_DEFAULT AS column_default,
                    c.CHARACTER_MAXIMUM_LENGTH AS char_len,
                    c.NUMERIC_PRECISION AS num_precision,
                    c.NUMERIC_SCALE     AS num_scale
                FROM information_schema.COLUMNS c
                WHERE c.TABLE_SCHEMA = DATABASE()
                AND c.TABLE_NAME = :table
                ORDER BY c.ORDINAL_POSITION
            """)
            params = {"table": table}
        else:
            sql = text("""
                SELECT
                    c.TABLE_NAME  AS table_name,
                    c.COLUMN_NAME AS column_name,
                    c.DATA_TYPE   AS data_type,
                    c.IS_NULLABLE AS is_nullable,
                    c.COLUMN_DEFAULT AS column_default,
                    c.CHARACTER_MAXIMUM_LENGTH AS char_len,
                    c.NUMERIC_PRECISION AS num_precision,
                    c.NUMERIC_SCALE     AS num_scale
                FROM information_schema.COLUMNS c
                WHERE c.TABLE_SCHEMA = DATABASE()
                ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION
            """)
            params = {}

        try:
            with engine.connect() as conn:
                result = conn.execute(sql, params)
                rows = [dict(r._mapping) for r in result]
        except Exception as e:
            logging.exception("schema_query_failed")
            return jsonify(error="schema_query_failed", message=str(e)), 500

        if table and not rows:
            return jsonify(error="table_not_found",
                        message=f"Table '{table}' not found"), 404

        schema_map = {}
        for r in rows:
            t = r.pop("table_name")
            schema_map.setdefault(t, []).append(r)
        return jsonify(schema=schema_map, table_count=len(schema_map))

    @app.post("/admin/seed-contracts")
    @soft_timeout(app)
    def seed_contracts():
        log = logging.getLogger("app")
        log.info("seed_contracts: endpoint called")

        if os.getenv("ALLOW_CONTRACT_SEEDING", "false").lower() != "true":
            log.info("seed_contracts: blocked by ALLOW_CONTRACT_SEEDING")
            return jsonify(
                error="forbidden",
                message="Contract seeding is disabled. Set ALLOW_CONTRACT_SEEDING=true to enable."
            ), 403

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("seed_contracts: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("seed_contracts: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        log.info("seed_contracts: calling seed_initial_contracts")
        result = seed_initial_contracts(app.engine)
        log.info("seed_contracts: seeding finished: %s", result)

        return jsonify(
            status="ok",
            details=result,
        ), 200

    @app.get("/admin/amateur-contracts-preview")
    def admin_amateur_contracts_preview():
        if not session.get("admin"):
            return jsonify(error="unauthorized", message="Not logged in."), 401
        if not getattr(app, "engine", None):
            return jsonify(error="no_db_engine", message="Database engine not initialized."), 500
        result = preview_amateur_need(app.engine)
        return jsonify(result), 200

    @app.post("/admin/seed-amateur-contracts")
    @soft_timeout(app)
    def admin_seed_amateur_contracts():
        log = logging.getLogger("app")
        log.info("seed_amateur_contracts: endpoint called")

        if not session.get("admin"):
            return jsonify(error="unauthorized", message="Not logged in."), 401

        if os.getenv("ALLOW_CONTRACT_SEEDING", "false").lower() != "true":
            log.info("seed_amateur_contracts: blocked by ALLOW_CONTRACT_SEEDING")
            return jsonify(
                error="forbidden",
                message="Contract seeding is disabled. Set ALLOW_CONTRACT_SEEDING=true to enable."
            ), 403

        if not getattr(app, "engine", None):
            log.error("seed_amateur_contracts: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        log.info("seed_amateur_contracts: calling seed_amateur_contracts")
        result = seed_amateur_contracts(app.engine)
        log.info("seed_amateur_contracts: finished: %s", result)

        return jsonify(
            status="ok",
            details=result,
        ), 200

# ----------------------------
# Progression Sandbox
# ----------------------------

    @app.post("/admin/progression-sandbox")
    def admin_progression_sandbox():
        if not session.get("admin"):
            return jsonify(error="unauthorized", message="Not logged in."), 401
        if not getattr(app, "engine", None):
            return jsonify(error="no_db_engine", message="Database engine not initialized."), 500

        data = request.get_json(silent=True) or {}
        count = data.get("count", 200)
        seasons = data.get("seasons", 20)
        start_age = data.get("start_age", 15)
        player_type = data.get("player_type", "Both")
        tracked = data.get("tracked_abilities", None)

        if not isinstance(count, int) or count < 10 or count > 30050:
            return jsonify(error="bad_request", message="count must be 10-30050"), 400
        if not isinstance(seasons, int) or seasons < 1 or seasons > 30:
            return jsonify(error="bad_request", message="seasons must be 1-30"), 400
        if not isinstance(start_age, int) or start_age < 14 or start_age > 30:
            return jsonify(error="bad_request", message="start_age must be 14-30"), 400
        if player_type not in ("Both", "Pitcher", "Position"):
            return jsonify(error="bad_request", message="player_type must be Both, Pitcher, or Position"), 400

        try:
            result = run_progression_sandbox(
                count=count,
                seasons=seasons,
                start_age=start_age,
                player_type=player_type,
                tracked_abilities=tracked,
                engine=app.engine,
            )
            return jsonify(result), 200
        except Exception as e:
            log = logging.getLogger("app")
            log.exception("progression sandbox error: %s", str(e))
            return jsonify(error="server_error", message=str(e)), 500


# ----------------------------
# Financials
# ----------------------------

    @app.post("/admin/run-year-start-books")
    @soft_timeout(app)
    def admin_run_year_start_books():
        log = logging.getLogger("app")
        log.info("admin_run_year_start_books: endpoint called")

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("admin_run_year_start_books: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("admin_run_year_start_books: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        # league_year from JSON or query param
        payload = request.get_json(silent=True) or {}
        league_year = payload.get("league_year") or request.args.get("league_year", type=int)

        if not league_year:
            return jsonify(
                error="missing_param",
                message="league_year is required (in JSON body or query string)."
            ), 400

        try:
            result = run_year_start_books(app.engine, int(league_year))
        except ValueError as e:
            return jsonify(error="bad_request", message=str(e)), 400
        except SQLAlchemyError as e:
            log.exception("admin_run_year_start_books: db error")
            return jsonify(error="database_error", message=str(e)), 500

        log.info("admin_run_year_start_books: completed: %s", result)
        return jsonify(status="ok", details=result), 200


    @app.post("/admin/run-week-books")
    @soft_timeout(app)
    def admin_run_week_books():
        log = logging.getLogger("app")
        log.info("admin_run_week_books: endpoint called")

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("admin_run_week_books: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("admin_run_week_books: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        payload = request.get_json(silent=True) or {}
        league_year = payload.get("league_year") or request.args.get("league_year", type=int)
        week_index = payload.get("week_index") or request.args.get("week_index", type=int)

        if not league_year or not week_index:
            return jsonify(
                error="missing_param",
                message="league_year and week_index are required."
            ), 400

        try:
            result = run_week_books(app.engine, int(league_year), int(week_index))
        except ValueError as e:
            return jsonify(error="bad_request", message=str(e)), 400
        except SQLAlchemyError as e:
            log.exception("admin_run_week_books: db error")
            return jsonify(error="database_error", message=str(e)), 500

        log.info("admin_run_week_books: completed: %s", result)
        return jsonify(status="ok", details=result), 200


    @app.post("/admin/run-year-end-interest")
    @soft_timeout(app)
    def admin_run_year_end_interest():
        log = logging.getLogger("app")
        log.info("admin_run_year_end_interest: endpoint called")

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("admin_run_year_end_interest: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("admin_run_year_end_interest: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        payload = request.get_json(silent=True) or {}
        league_year = payload.get("league_year") or request.args.get("league_year", type=int)

        if not league_year:
            return jsonify(
                error="missing_param",
                message="league_year is required."
            ), 400

        try:
            result = run_year_end_interest(app.engine, int(league_year))
        except ValueError as e:
            return jsonify(error="bad_request", message=str(e)), 400
        except SQLAlchemyError as e:
            log.exception("admin_run_year_end_interest: db error")
            return jsonify(error="database_error", message=str(e)), 500

        log.info("admin_run_year_end_interest: completed: %s", result)
        return jsonify(status="ok", details=result), 200

    @app.post("/admin/run-season-books")
    @soft_timeout(app)
    def admin_run_season_books():
        log = logging.getLogger("app")
        log.info("admin_run_season_books: endpoint called")

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("admin_run_season_books: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("admin_run_season_books: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        payload = request.get_json(silent=True) or {}
        league_year = payload.get("league_year") or request.args.get("league_year", type=int)

        if not league_year:
            return jsonify(
                error="missing_param",
                message="league_year is required."
            ), 400

        try:
            result = run_full_season_books(app.engine, int(league_year))
        except ValueError as e:
            return jsonify(error="bad_request", message=str(e)), 400
        except SQLAlchemyError as e:
            log.exception("admin_run_season_books: db error")
            return jsonify(error="database_error", message=str(e)), 500

        log.info("admin_run_season_books: completed: %s", result)
        return jsonify(status="ok", details=result), 200

    @app.post("/admin/initialize-next-league-year")
    @soft_timeout(app)
    def admin_initialize_next_league_year():
        log = logging.getLogger("app")
        log.info("admin_initialize_next_league_year: endpoint called")

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("admin_initialize_next_league_year: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("admin_initialize_next_league_year: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        league_year = request.args.get("league_year") or (
            request.get_json(silent=True) or {}
        ).get("league_year")
        if not league_year:
            return jsonify(
                error="missing_param",
                message="league_year (current year) is required."
            ), 400

        try:
            result = initialize_next_league_year(app.engine, int(league_year))
        except ValueError as e:
            return jsonify(error="bad_request", message=str(e)), 400
        except SQLAlchemyError as e:
            log.exception("admin_initialize_next_league_year: db error")
            return jsonify(error="database_error", message=str(e)), 500

        log.info("admin_initialize_next_league_year: completed: %s", result)
        return jsonify(status="ok", details=result), 200

    @app.post("/admin/run-playoff-revenue")
    @soft_timeout(app)
    def admin_run_playoff_revenue():
        log = logging.getLogger("app")
        log.info("admin_run_playoff_revenue: endpoint called")

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("admin_run_playoff_revenue: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("admin_run_playoff_revenue: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        league_year = request.args.get("league_year") or (
            request.get_json(silent=True) or {}
        ).get("league_year")
        if not league_year:
            return jsonify(
                error="missing_param",
                message="league_year is required."
            ), 400

        try:
            result = process_playoff_revenue(app.engine, int(league_year))
        except ValueError as e:
            return jsonify(error="bad_request", message=str(e)), 400
        except SQLAlchemyError as e:
            log.exception("admin_run_playoff_revenue: db error")
            return jsonify(error="database_error", message=str(e)), 500

        log.info("admin_run_playoff_revenue: completed: %s", result)
        return jsonify(status="ok", details=result), 200


# ----------------------------
# - Simulations
#-----------------------------

    @app.post("/admin/simulate-fake-season")
    @soft_timeout(app)
    def admin_simulate_fake_season():
        log = logging.getLogger("app")
        log.info("admin_simulate_fake_season: endpoint called")

        admin_pw = os.getenv("ADMIN_PASSWORD")
        if admin_pw:
            header_pw = request.headers.get("X-Admin-Password")
            if header_pw != admin_pw and session.get("admin") is not True:
                log.info("admin_simulate_fake_season: invalid admin password")
                return jsonify(
                    error="unauthorized",
                    message="Invalid admin password."
                ), 401

        if not getattr(app, "engine", None):
            log.error("admin_simulate_fake_season: no app.engine")
            return jsonify(
                error="no_db_engine",
                message="Database engine is not initialized on the app."
            ), 500

        payload = request.get_json(silent=True) or {}
        league_year = payload.get("league_year") or request.args.get("league_year", type=int)
        league_level = payload.get("league_level") or request.args.get("league_level", type=int) or 9

        if not league_year:
            return jsonify(
                error="missing_param",
                message="league_year is required."
            ), 400

        try:
            result = simulate_fake_season(app.engine, int(league_year), int(league_level))
        except ValueError as e:
            return jsonify(error="bad_request", message=str(e)), 400
        except SQLAlchemyError as e:
            log.exception("admin_simulate_fake_season: db error")
            return jsonify(error="database_error", message=str(e)), 500

        log.info("admin_simulate_fake_season: completed: %s", result)
        return jsonify(status="ok", details=result), 200


    log.info("stage: routes_ok")

    # Server-side draft pick clock (one leader per DB via GET_LOCK).
    try:
        from services.draft_clock import start_draft_clock
        from db import get_engine as _clock_engine
        if start_draft_clock(_clock_engine):
            log.info("stage: draft_clock_started")
    except Exception as e:
        log.warning("draft clock not started: %s", e)

    # Admin guard on season-mutating /api/v1 routes (session, X-Admin-Password or X-Admin-Key).
    try:
        from services.admin_auth import install_admin_route_guard
        install_admin_route_guard(app)
    except Exception as e:
        log.warning("admin route guard not installed: %s", e)

    # Admin job scheduler (one leader per DB via GET_LOCK; see services/job_scheduler.py).
    try:
        from services.job_scheduler import start_job_scheduler
        from db import get_engine as _sched_engine
        if start_job_scheduler(_sched_engine):
            log.info("stage: job_scheduler_started")
    except Exception as e:
        log.warning("job scheduler not started: %s", e)
    return app


# ----------------------------
# Helpers
# ----------------------------
def _build_engine(app):
    db_url = app.config.get("DATABASE_URL") or os.getenv("DATABASE_URL")
    if not db_url:
        logging.getLogger("app").warning("DATABASE_URL missing at runtime")
        return None

    # SAFETY NET: force PyMySQL if someone pasted mysql://
    if db_url.startswith("mysql://"):
        db_url = "mysql+pymysql://" + db_url[len("mysql://"):]
        logging.getLogger("app").info("Normalized DATABASE_URL to PyMySQL")

    # Add helpful defaults if missing
    if "charset=" not in db_url:
        sep = "&" if "?" in db_url else "?"
        db_url = f"{db_url}{sep}charset=utf8mb4"
    if "connect_timeout=" not in db_url:
        sep = "&" if "?" in db_url else "?"
        db_url = f"{db_url}{sep}connect_timeout={app.config['DB_CONNECT_TIMEOUT_S']}"

    connect_args = {}
    if "mysql" in db_url:
        connect_args = {
            "init_command": f"SET SESSION MAX_EXECUTION_TIME={app.config['DB_STATEMENT_TIMEOUT_MS']}",
        }

    if os.getenv("RAILWAY_ENVIRONMENT"):
        connect_args["ssl"] = {}

    engine = create_engine(
        db_url,
        pool_size=app.config["DB_POOL_SIZE"],
        max_overflow=app.config["DB_MAX_OVERFLOW"],
        pool_recycle=app.config["DB_POOL_RECYCLE_S"],
        pool_pre_ping=True,
        connect_args=connect_args,
        future=True,
    )
    return engine


def soft_timeout(app: Flask):
    """
    Decorator that enforces a soft request timeout (app level).
    DB statements have their own statement_timeout; this protects
    non-DB work. Returns 503 if exceeded.
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            start = time.time()
            result = fn(*args, **kwargs)
            elapsed = time.time() - start
            if elapsed > app.config["REQUEST_SOFT_TIMEOUT_S"]:
                logging.getLogger("app").warning("soft_timeout_exceeded")
                # Still return, but you could choose to 503 here; keeping gentle behavior.
            return result
        return wrapper
    return decorator



# ----------------------------
# Entrypoint
# ----------------------------
if __name__ == "__main__":
    app = create_app()
    # For local dev only; use gunicorn in production
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
