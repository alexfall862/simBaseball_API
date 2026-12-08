# services/timestamp.py
"""
Timestamp service for managing global simulation state.

The timestamp is a single-row table (ID=1) that tracks the current state
of the simulation: what season/week we're in, which games have run, and
various phase flags.

This state is broadcast to all connected WebSocket clients whenever it changes.
"""

import logging
import time as _time
from typing import Dict, Any, Optional, List, Tuple
from datetime import datetime

from sqlalchemy import MetaData, Table, select, update
from db import get_engine

logger = logging.getLogger(__name__)

# Module-level cache for reflected table
_TIMESTAMP_TABLE = None
_TIMESTAMP_METADATA = None


def _get_timestamp_table():
    """
    Reflect and cache the timestamp_state table.
    """
    global _TIMESTAMP_TABLE, _TIMESTAMP_METADATA

    if _TIMESTAMP_TABLE is not None:
        return _TIMESTAMP_TABLE

    engine = get_engine()
    md = MetaData()

    _TIMESTAMP_TABLE = Table("timestamp_state", md, autoload_with=engine)
    _TIMESTAMP_METADATA = md

    return _TIMESTAMP_TABLE


def get_current_timestamp() -> Optional[Dict[str, Any]]:
    """
    Fetch the current timestamp state from the database.

    Returns:
        Dictionary with timestamp fields formatted for frontend consumption,
        or None if no timestamp exists.

    The returned dict uses PascalCase keys to match frontend expectations:
    {
        "ID": 1,
        "CreatedAt": "2025-01-15T10:30:00Z",
        "UpdatedAt": "2025-11-30T14:22:00Z",
        "Season": 2026,
        "SeasonID": 1,
        "Week": 15,
        "WeekID": 45,
        "GamesARan": true,
        ...
    }
    """
    engine = get_engine()
    ts_table = _get_timestamp_table()

    try:
        with engine.connect() as conn:
            row = conn.execute(
                select(ts_table).where(ts_table.c.id == 1)
            ).mappings().first()

            if not row:
                logger.warning("No timestamp row found (ID=1)")
                return None

            # Convert to frontend format (PascalCase)
            return _format_timestamp_for_frontend(dict(row))

    except Exception as e:
        logger.exception(f"Failed to fetch timestamp: {e}")
        return None


def _format_timestamp_for_frontend(row: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert database row (snake_case) to frontend format (PascalCase).
    """
    def format_datetime(dt) -> Optional[str]:
        if dt is None:
            return None
        if isinstance(dt, str):
            return dt
        if isinstance(dt, datetime):
            return dt.isoformat() + "Z"
        return str(dt)

    return {
        "ID": row.get("id", 1),
        "CreatedAt": format_datetime(row.get("created_at")),
        "UpdatedAt": format_datetime(row.get("updated_at")),
        "Season": row.get("season", 2026),
        "SeasonID": row.get("season_id", 1),
        "Week": row.get("week", 1),
        "WeekID": row.get("week_id"),
        "GamesARan": bool(row.get("games_a_ran", False)),
        "GamesBRan": bool(row.get("games_b_ran", False)),
        "GamesCRan": bool(row.get("games_c_ran", False)),
        "GamesDRan": bool(row.get("games_d_ran", False)),
        "IsOffSeason": bool(row.get("is_offseason", False)),
        "IsRecruitingLocked": bool(row.get("is_recruiting_locked", True)),
        "IsFreeAgencyLocked": bool(row.get("is_free_agency_locked", True)),
        "IsDraftTime": bool(row.get("is_draft_time", False)),
        "RunGames": bool(row.get("run_games", False)),
        "RunCron": bool(row.get("run_cron", False)),
        "RecruitingSynced": bool(row.get("recruiting_synced", True)),
        "GMActionsCompleted": bool(row.get("gm_actions_completed", True)),
        "FreeAgencyRound": row.get("free_agency_round", 0),
    }


# --- Phase derivation ---

# Fallback if no schedule exists yet
_DEFAULT_SEASON_WEEKS = 52

# TTL caches for rarely-changing lookups
_weeks_cache: Dict[int, tuple] = {}   # {season: (total, monotonic_ts)}
_WEEKS_TTL = 600  # 10 minutes

_ly_id_cache: Dict[int, tuple] = {}   # {season_year: (league_year_id, monotonic_ts)}
_LY_ID_TTL = 600  # 10 minutes


def _get_total_season_weeks(season: int) -> int:
    """
    Query the actual max scheduled week from gamelist for the given season.
    Falls back to _DEFAULT_SEASON_WEEKS if no games exist.
    """
    now = _time.monotonic()
    if season in _weeks_cache:
        val, ts = _weeks_cache[season]
        if (now - ts) < _WEEKS_TTL:
            return val

    try:
        engine = get_engine()
        with engine.connect() as conn:
            from sqlalchemy import text
            # gamelist.season is seasons.id, NOT the calendar year — resolve
            # through seasons.year (querying by the year silently matched
            # nothing and fell back to the default).
            row = conn.execute(
                text("SELECT MAX(g.season_week) FROM gamelist g "
                     "JOIN seasons s ON s.id = g.season WHERE s.year = :s"),
                {"s": season},
            ).first()
            if row and row[0]:
                result = int(row[0])
                _weeks_cache[season] = (result, now)
                return result
    except Exception:
        logger.debug("Could not query max season_week, using default")
    return _DEFAULT_SEASON_WEEKS


_postseason_cache: Dict[int, Tuple[Optional[bool], Optional[bool], float]] = {}
_POSTSEASON_TTL = 30.0


def _mlb_postseason_state(season: int) -> Tuple[Optional[bool], Optional[bool]]:
    """(bracket_exists, world_series_complete) for the MLB (level 9) postseason
    of the league year with this calendar year. Cached for 30s; (None, None) if
    the lookup fails."""
    now = _time.monotonic()
    if season in _postseason_cache:
        exists, done, at = _postseason_cache[season]
        if (now - at) < _POSTSEASON_TTL:
            return exists, done
    exists: Optional[bool] = None
    done: Optional[bool] = None
    try:
        engine = get_engine()
        with engine.connect() as conn:
            from sqlalchemy import text
            row = conn.execute(text("""
                SELECT COUNT(*) AS n,
                       SUM(CASE WHEN ps.round = 'WS' AND ps.status = 'complete'
                                     AND ps.winner_team_id IS NOT NULL THEN 1 ELSE 0 END) AS ws_done
                FROM playoff_series ps
                JOIN league_years ly ON ly.id = ps.league_year_id
                WHERE ly.league_year = :yr AND ps.league_level = 9
            """), {"yr": season}).first()
            exists = bool(row and int(row[0] or 0) > 0)
            done = bool(row and int(row[1] or 0) > 0)
            _postseason_cache[season] = (exists, done, now)
    except Exception:
        logger.debug("Could not query MLB postseason state", exc_info=True)
    return exists, done


def _mlb_bracket_exists(season: int) -> Optional[bool]:
    return _mlb_postseason_state(season)[0]


def _mlb_postseason_complete(season: int) -> bool:
    return bool(_mlb_postseason_state(season)[1])


def get_current_phase(ts: Dict[str, Any]) -> str:
    """
    Derive the current simulation phase from timestamp flags.

    Args:
        ts: PascalCase timestamp dict (from _format_timestamp_for_frontend or
            get_current_timestamp).

    Returns:
        One of: REGULAR_SEASON, OFFSEASON, FREE_AGENCY, DRAFT, RECRUITING
    """
    if not ts.get("IsOffSeason"):
        return "REGULAR_SEASON"

    # Offseason sub-phases (check most specific first)
    if not ts.get("IsFreeAgencyLocked"):
        return "FREE_AGENCY"
    if ts.get("IsDraftTime"):
        return "DRAFT"
    if not ts.get("IsRecruitingLocked"):
        return "RECRUITING"

    return "OFFSEASON"


def get_available_actions(ts: Dict[str, Any], phase: str) -> List[str]:
    """
    Return the list of actions available in the current phase.

    Args:
        ts: PascalCase timestamp dict.
        phase: The current phase string from get_current_phase().

    Returns:
        List of action name strings the frontend can offer.
    """
    actions: List[str] = []

    if phase == "REGULAR_SEASON":
        all_ran = (
            ts.get("GamesARan")
            and ts.get("GamesBRan")
            and ts.get("GamesCRan")
            and ts.get("GamesDRan")
        )
        any_ran = (
            ts.get("GamesARan")
            or ts.get("GamesBRan")
            or ts.get("GamesCRan")
            or ts.get("GamesDRan")
        )

        if not ts.get("RunGames"):
            actions.append("simulate_week")

        if all_ran:
            actions.append("advance_week")

        if any_ran:
            actions.append("reset_week")

        actions.append("set_week")

        # End Season is offered once the MLB postseason has crowned a champion
        # (the backend refuses it before that unless forced). The week-based
        # rule is kept only for a league year that has no MLB bracket at all.
        if _mlb_postseason_complete(ts.get("Season", 2026)):
            actions.append("end_season")
        else:
            total_weeks = _get_total_season_weeks(ts.get("Season", 2026))
            if (ts.get("Week", 0) >= total_weeks and all_ran
                    and _mlb_bracket_exists(ts.get("Season", 2026)) is False):
                actions.append("end_season")

    elif phase == "OFFSEASON":
        actions.append("start_free_agency")
        actions.append("start_draft")
        actions.append("start_recruiting")
        actions.append("start_new_season")
        actions.append("set_week")

    elif phase == "FREE_AGENCY":
        actions.append("advance_fa_round")
        actions.append("end_free_agency")

    elif phase == "DRAFT":
        actions.append("end_draft")

    elif phase == "RECRUITING":
        actions.append("end_recruiting")

    # Always available
    actions.append("set_phase")

    return actions


def get_enhanced_timestamp() -> Optional[Dict[str, Any]]:
    """
    Get timestamp with derived Phase and AvailableActions for the frontend.

    Returns:
        Enhanced timestamp dict with Phase, AvailableActions, TotalWeeks,
        LeagueYearID, or None if no timestamp exists.
    """
    ts = get_current_timestamp()
    if ts is None:
        return None

    phase = get_current_phase(ts)
    actions = get_available_actions(ts, phase)

    ts["Phase"] = phase
    ts["AvailableActions"] = actions
    ts["TotalWeeks"] = _get_total_season_weeks(ts.get("Season", 2026))

    # Resolve LeagueYearID from Season (year number) — cached
    season_yr = ts.get("Season", 2026)
    now = _time.monotonic()
    if season_yr in _ly_id_cache:
        cached_id, cached_ts = _ly_id_cache[season_yr]
        if (now - cached_ts) < _LY_ID_TTL:
            ts["LeagueYearID"] = cached_id
            return ts

    try:
        engine = get_engine()
        with engine.connect() as conn:
            from sqlalchemy import text
            row = conn.execute(
                text("SELECT id FROM league_years WHERE league_year = :yr"),
                {"yr": season_yr},
            ).first()
            ly_id = row[0] if row else None
            if ly_id is not None:
                _ly_id_cache[season_yr] = (ly_id, now)
            ts["LeagueYearID"] = ly_id
    except Exception:
        logger.exception("Could not resolve LeagueYearID for season %s", season_yr)
        ts["LeagueYearID"] = None

    return ts


# --- Week / phase management ---


def set_week(week: int, broadcast: bool = True) -> bool:
    """
    Jump to a specific week number (admin tool).
    Resets all game completion flags for the new week.

    Args:
        week: Target week number (1-based).
        broadcast: If True, broadcast updated state to WebSocket clients.

    Returns:
        True if update succeeded, False otherwise.
    """
    if week < 1:
        logger.error(f"set_week: invalid week {week}")
        return False

    return update_timestamp(
        {
            "week": week,
            "games_a_ran": False,
            "games_b_ran": False,
            "games_c_ran": False,
            "games_d_ran": False,
        },
        broadcast=broadcast,
    )


def set_phase_flags(
    is_offseason: bool = None,
    is_free_agency_locked: bool = None,
    is_draft_time: bool = None,
    is_recruiting_locked: bool = None,
    free_agency_round: int = None,
    broadcast: bool = True,
) -> bool:
    """
    Directly set phase-related flags (admin tool).

    Only provided (non-None) fields are updated.

    Args:
        is_offseason: Whether the sim is in offseason.
        is_free_agency_locked: Whether FA is locked.
        is_draft_time: Whether draft is active.
        is_recruiting_locked: Whether recruiting is locked.
        free_agency_round: Current FA round number.
        broadcast: If True, broadcast updated state.

    Returns:
        True if update succeeded, False otherwise.
    """
    updates: Dict[str, Any] = {}

    if is_offseason is not None:
        updates["is_offseason"] = is_offseason
    if is_free_agency_locked is not None:
        updates["is_free_agency_locked"] = is_free_agency_locked
    if is_draft_time is not None:
        updates["is_draft_time"] = is_draft_time
    if is_recruiting_locked is not None:
        updates["is_recruiting_locked"] = is_recruiting_locked
    if free_agency_round is not None:
        updates["free_agency_round"] = free_agency_round

    if not updates:
        logger.warning("set_phase_flags called with no updates")
        return False

    return update_timestamp(updates, broadcast=broadcast)


# --- Lifecycle transitions ---


def _ensure_league_years_column(conn, column: str, ddl: str) -> None:
    """Lazy, idempotent ALTER for a claim column on league_years (no migration
    runner in this project; mirrors migrations/add_league_years_season_ended_at.sql)."""
    from sqlalchemy import text as _t
    exists = conn.execute(_t(
        "SELECT COUNT(*) FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = 'league_years' "
        "AND column_name = :col"
    ), {"col": column}).scalar()
    if not exists:
        conn.execute(_t(f"ALTER TABLE league_years ADD COLUMN `{column}` {ddl}"))
        logger.info("league_years: added column %s", column)


# Weeks of injury recovery credited over the offseason (end_regular_season).
# The offseason never advances weeks, so without this a 20-week injury at
# season end would still be 20 weeks at next year's week 1.
OFFSEASON_INJURY_WEEKS = 20


def end_regular_season(league_year_id: int, force: bool = False) -> Dict[str, Any]:
    """
    Transition from regular season to the offseason of the NEXT league year.

    Steps:
      -1. Create the next league_years row + game_weeks if missing
      0. Resolve outstanding waivers
      1. Run end-of-season contract processing (service time, expirations, FA eligibility)
      2. Progress all players (age +1, ability changes)
      2b. Offseason injury tick (OFFSEASON_INJURY_WEEKS of recovery)
      3. Move the calendar to the new league year: season = Y+1, week 0,
         OFFSEASON flags, league_state on the new year. Free agency, the
         draft and recruiting then run under the season they are for.

    Guards: refuses unless the MLB World Series is complete (``force=True``
    overrides — e.g. a league year with no MLB bracket), and refuses a second
    call for the same league year (see the season_ended_at claim below).

    Args:
        league_year_id: The league year to process (must be the current one).
        force: Skip the postseason-complete check.

    Returns:
        Summary dict with results from each step.

    Raises:
        ValueError: If not currently in REGULAR_SEASON phase, if the postseason
        is unfinished (and not forced), or if the season was already ended.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase != "REGULAR_SEASON":
        raise ValueError(f"Cannot end regular season: currently in {phase}")

    engine = get_engine()
    summary: Dict[str, Any] = {"phase_transition": "REGULAR_SEASON -> OFFSEASON"}

    # Postseason guard — ending the season ages every player and expires
    # contracts while series may still be live. Checked BEFORE the claim so a
    # refusal doesn't consume the one-shot.
    _postseason_cache.clear()
    bracket_exists, ws_done = _mlb_postseason_state(int(ts.get("Season", 2026)))
    if not ws_done and not force:
        if bracket_exists:
            raise ValueError(
                "The MLB postseason is not finished (no completed World Series "
                "for this league year). Finish the playoffs, or pass force=true."
            )
        raise ValueError(
            "No MLB playoff bracket exists for this league year. Generate and "
            "play the postseason first, or pass force=true to end the season "
            "without one."
        )
    summary["postseason_complete"] = bool(ws_done)
    summary["forced"] = bool(force)

    # -1. The new league year starts the moment the season ends, so its
    #     league_years row (+ game_weeks) must exist. Create it here if the
    #     admin has not already; done BEFORE the claim so a failure (e.g.
    #     financial_config missing) does not consume the one-shot.
    old_season = int(ts.get("Season"))
    new_season = old_season + 1
    from sqlalchemy import text as _ly_text
    with engine.connect() as conn:
        next_row = conn.execute(
            _ly_text("SELECT id FROM league_years WHERE league_year = :yr"),
            {"yr": new_season},
        ).first()
    if next_row:
        next_league_year_id = int(next_row[0])
        summary["next_league_year"] = {"league_year_id": next_league_year_id,
                                       "created": False}
    else:
        from financials.books import initialize_next_league_year
        init_result = initialize_next_league_year(engine, old_season)
        next_league_year_id = int(init_result["league_year_id"])
        summary["next_league_year"] = {"league_year_id": next_league_year_id,
                                       "created": True, **init_result}
        logger.info(f"Created league year {new_season}: {init_result}")
    with engine.connect() as conn:
        gw1 = conn.execute(
            _ly_text("SELECT id FROM game_weeks WHERE league_year_id = :lyid AND week_index = 1"),
            {"lyid": next_league_year_id},
        ).first()
    if not gw1:
        raise ValueError(
            f"game_weeks has no week 1 for league year {new_season} "
            f"(id {next_league_year_id}); insert the weeks before ending the season."
        )
    new_week1_gw_id = int(gw1[0])

    # Idempotency claim: end-of-season is one-way (service time, contract
    # expiry, and ageing/progression are NOT reversible), so the league year
    # claims `league_years.season_ended_at` atomically. A second call — a
    # double click, a retry after a partial failure — is refused instead of
    # ageing every player again. Clear the column by hand to deliberately
    # re-run. The league_year_id must be the year the timestamp is on.
    from sqlalchemy import text as _claim_text
    with engine.begin() as conn:
        _ensure_league_years_column(conn, "season_ended_at", "DATETIME NULL DEFAULT NULL")
        cur = conn.execute(
            _claim_text("SELECT id FROM league_years WHERE league_year = :yr"),
            {"yr": ts.get("Season")},
        ).first()
        if cur and int(cur[0]) != int(league_year_id):
            raise ValueError(
                f"league_year_id {league_year_id} is not the current season "
                f"(timestamp is on {ts.get('Season')} = league_year_id {int(cur[0])})"
            )
        claimed = conn.execute(_claim_text(
            "UPDATE league_years SET season_ended_at = NOW() "
            "WHERE id = :lyid AND season_ended_at IS NULL"
        ), {"lyid": league_year_id}).rowcount
        if not claimed:
            ended_at = conn.execute(
                _claim_text("SELECT season_ended_at FROM league_years WHERE id = :lyid"),
                {"lyid": league_year_id},
            ).scalar()
            raise ValueError(
                f"Season for league_year_id {league_year_id} was already ended at "
                f"{ended_at}; refusing to run end-of-season processing twice"
            )
    summary["season_ended_claimed"] = True

    # 0. Resolve any outstanding waivers before contract processing
    try:
        from services.waivers import process_expired_waivers
        with engine.begin() as conn:
            # Force-resolve all active waivers regardless of expiry week
            from sqlalchemy import text as _text
            conn.execute(_text("""
                UPDATE waiver_claims
                SET expires_week = 0
                WHERE status = 'active' AND league_year_id = :lyid
            """), {"lyid": league_year_id})
            waiver_result = process_expired_waivers(conn, current_week=9999, league_year_id=league_year_id)
        summary["waivers_resolved"] = waiver_result
        logger.info(f"End-of-season waivers resolved: {waiver_result}")
    except Exception as e:
        logger.exception("end_regular_season: waiver resolution failed")
        summary["waivers_error"] = str(e)

    # 1. End-of-season contract processing
    try:
        from services.contract_ops import process_end_of_season
        with engine.begin() as conn:
            eos_result = process_end_of_season(
                conn, league_year_id, next_league_year_id=next_league_year_id,
            )
        summary["end_of_season"] = eos_result
        logger.info(f"End-of-season contracts processed: {eos_result}")
    except Exception as e:
        logger.exception("end_regular_season: contract processing failed")
        summary["end_of_season_error"] = str(e)

    # 2. Player progression, bracketed by true-value rating snapshots, then a
    #    displayovr refresh (the stored column is a cohort percentile and goes
    #    stale otherwise) and the realised-curve statistics for the admin
    #    diagnostics. Dice are seeded by this league year so the preseason
    #    training camp (services/training_camp.apply_camp) can replay them.
    try:
        from services.progression_snapshots import take_snapshot
        with engine.begin() as conn:
            summary["snapshot_pre"] = take_snapshot(conn, league_year_id, "pre_progression")
    except Exception as e:
        logger.exception("end_regular_season: pre-progression snapshot failed")
        summary["snapshot_pre_error"] = str(e)

    try:
        from player_engine.player_progression import progress_all_players
        with engine.begin() as conn:
            prog_result = progress_all_players(conn, league_year_id=league_year_id)
        summary["progression"] = prog_result
        logger.info(f"Player progression complete: {prog_result}")
    except Exception as e:
        logger.exception("end_regular_season: player progression failed")
        summary["progression_error"] = str(e)

    try:
        from services.ovr_core import recompute_stored_displayovr
        with engine.begin() as conn:
            summary["displayovr_refresh"] = recompute_stored_displayovr(conn)
    except Exception as e:
        logger.exception("end_regular_season: displayovr refresh failed")
        summary["displayovr_refresh_error"] = str(e)

    try:
        from services.progression_snapshots import take_snapshot, compute_curve_stats
        with engine.begin() as conn:
            summary["snapshot_post"] = take_snapshot(conn, league_year_id, "post_progression")
            summary["curve_stats"] = compute_curve_stats(conn, league_year_id)
    except Exception as e:
        logger.exception("end_regular_season: post-progression snapshot failed")
        summary["snapshot_post_error"] = str(e)

    # 2-fam. Positional familiarity decay for the season that just ended
    #        (positions idle two or more seasons lose points). One-shot per
    #        league year via familiarity_runs.
    try:
        from services.familiarity import apply_decay
        with engine.begin() as conn:
            summary["familiarity_decay"] = apply_decay(conn, league_year_id)
    except Exception as e:
        logger.exception("end_regular_season: familiarity decay failed")
        summary["familiarity_decay_error"] = str(e)

    # 2a. New amateur classes (after the age bump so freshmen enter at the
    #     configured age): refill the HS and INTAM pools to their targets.
    try:
        from services.graduation import generate_amateur_classes
        with engine.begin() as conn:
            summary["amateur_classes"] = generate_amateur_classes(
                conn, next_league_year_id, new_season)
    except Exception as e:
        logger.exception("end_regular_season: amateur class generation failed")
        summary["amateur_classes_error"] = str(e)

    # 2a'. Per-year rows the offseason subsystems expect (scouting budgets,
    #      IFA state + pools from this season's standings, recruiting state)
    #      and listed positions for the new year.
    try:
        from services.graduation import bootstrap_year_tables
        with engine.begin() as conn:
            summary["year_tables"] = bootstrap_year_tables(
                conn, next_league_year_id, league_year_id)
    except Exception as e:
        logger.exception("end_regular_season: year table bootstrap failed")
        summary["year_tables_error"] = str(e)
    try:
        from services.listed_position import refresh_all_teams
        with engine.begin() as conn:
            summary["listed_positions"] = refresh_all_teams(conn, next_league_year_id)
    except Exception as e:
        logger.warning("end_regular_season: listed position refresh failed: %s", e)

    # 2b. Offseason injury tick: credit OFFSEASON_INJURY_WEEKS of recovery to
    #     every active injury (heals those that reach 0, career malus applies
    #     as usual); longer injuries carry into next season with the
    #     remainder. Replaces the old archive-time "heal everyone" reset.
    try:
        healed = _tick_injuries(engine, None, weeks=OFFSEASON_INJURY_WEEKS)
        summary["offseason_injury_tick"] = {
            "weeks": OFFSEASON_INJURY_WEEKS, "players_healed": healed,
        }
        logger.info(f"Offseason injury tick ({OFFSEASON_INJURY_WEEKS} weeks): {healed} healed")
    except Exception as e:
        logger.exception("end_regular_season: offseason injury tick failed")
        summary["offseason_injury_tick_error"] = str(e)

    # 3. Move the calendar to the new league year's offseason (week 0).
    update_timestamp(
        {
            "season": new_season,
            "season_id": next_league_year_id,
            "week": 0,
            "is_offseason": True,
            "is_free_agency_locked": True,
            "is_draft_time": False,
            "is_recruiting_locked": True,
            "free_agency_round": 0,
            "run_games": False,
            "games_a_ran": False,
            "games_b_ran": False,
            "games_c_ran": False,
            "games_d_ran": False,
        },
        broadcast=True,
    )
    with engine.begin() as conn:
        conn.execute(
            _ly_text("UPDATE league_state SET current_league_year_id = :lyid, "
                     "current_game_week_id = :gwid WHERE id = 1"),
            {"lyid": next_league_year_id, "gwid": new_week1_gw_id},
        )
    try:
        from bootstrap import invalidate_season_context
        invalidate_season_context()
    except Exception:
        pass
    _ly_id_cache.clear()
    summary["timestamp_updated"] = True
    summary["new_season"] = new_season
    summary["new_league_year_id"] = next_league_year_id
    summary["phase_transition"] = (
        f"REGULAR_SEASON {old_season} -> OFFSEASON {new_season}"
    )

    logger.info(
        f"Regular season {old_season} ended (league_year_id {league_year_id}); "
        f"calendar moved to {new_season} offseason (league_year_id {next_league_year_id})"
    )
    return summary


def start_free_agency() -> bool:
    """
    Open the free agency window.

    Sets is_free_agency_locked=False and resets free_agency_round to 1.

    Returns:
        True if succeeded.

    Raises:
        ValueError: If not in OFFSEASON or FREE_AGENCY phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase not in ("OFFSEASON", "FREE_AGENCY"):
        raise ValueError(f"Cannot start free agency: currently in {phase}")

    engine = get_engine()
    with engine.begin() as conn:
        from sqlalchemy import text as _text

        # The offseason has no game weeks; FA rounds are the auction clock
        # (see advance_fa_round). Reset every active auction's phase start so
        # auctions carried over from the regular season (week 40, 52, ...)
        # are not stuck behind a week number that never comes.
        conn.execute(_text(
            "UPDATE fa_auction SET phase_started_week = 0 "
            "WHERE phase IN ('open', 'listening', 'finalize')"
        ))

    return update_timestamp(
        {"is_free_agency_locked": False, "free_agency_round": 1},
        broadcast=True,
    )


def advance_fa_round() -> Dict[str, Any]:
    """
    Advance to the next free agency round.

    Returns:
        Dict with old_round and new_round.

    Raises:
        ValueError: If not in FREE_AGENCY phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase != "FREE_AGENCY":
        raise ValueError(f"Cannot advance FA round: currently in {phase}")

    old_round = ts.get("FreeAgencyRound", 0)
    new_round = old_round + 1

    update_timestamp({"free_agency_round": new_round}, broadcast=False)

    # Offseason auction clock: there are no game weeks between end-season
    # and start-new-season, so each FA round moves every active auction one
    # phase (open -> listening -> finalize -> signed). In-season auctions
    # keep being driven by advance_week().
    auction_phases = None
    try:
        from services.fa_auction import advance_auction_phases
        from services.league_calendar import resolve_league_year_id
        engine = get_engine()
        with engine.begin() as conn:
            lyid = resolve_league_year_id(conn, int(ts.get("Season")))
            if lyid is not None:
                auction_phases = advance_auction_phases(conn, new_round, lyid)
    except Exception:
        logger.exception("FA round %d: auction phase advance failed", new_round)

    try:
        from services.websocket_manager import ws_manager
        ws_manager.broadcast_timestamp()
    except Exception:
        pass

    logger.info(
        f"Free agency advanced from round {old_round} to {new_round}; "
        f"auction phases: {auction_phases}"
    )
    return {
        "old_round": old_round,
        "new_round": new_round,
        "auction_phases": auction_phases,
    }


def end_free_agency() -> Dict[str, Any]:
    """
    Close the free agency window.

    Resolves every auction still active: auctions with offers are run to a
    winner; auctions that never drew an offer expire and the player gets a
    1-year fallback deal (see ``fa_auction.close_free_agency_auctions``).
    Then sets is_free_agency_locked=True.

    Returns:
        Summary dict of the auction resolution (truthy).

    Raises:
        ValueError: If not in FREE_AGENCY phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase != "FREE_AGENCY":
        raise ValueError(f"Cannot end free agency: currently in {phase}")

    summary: Dict[str, Any] = {}
    try:
        from services.fa_auction import close_free_agency_auctions
        engine = get_engine()
        league_year_id = _resolve_current_league_year_id(engine, ts)
        current_round = int(ts.get("FreeAgencyRound") or ts.get("free_agency_round") or 0)
        with engine.begin() as conn:
            summary = close_free_agency_auctions(
                conn, league_year_id, current_week=current_round)
    except Exception as e:
        logger.exception("end_free_agency: auction close failed")
        summary = {"error": str(e)}

    update_timestamp({"is_free_agency_locked": True}, broadcast=True)
    summary["closed"] = True
    return summary


def _resolve_current_league_year_id(engine, ts: Dict[str, Any]) -> int:
    """league_years.id for the season the calendar is on."""
    from sqlalchemy import text as _t
    with engine.connect() as conn:
        row = conn.execute(
            _t("SELECT id FROM league_years WHERE league_year = :yr"),
            {"yr": int(ts.get("Season"))},
        ).first()
    if not row:
        raise ValueError(f"No league_years row for season {ts.get('Season')}")
    return int(row[0])


def start_draft() -> bool:
    """
    Open the draft phase.

    Sets is_draft_time=True.

    Returns:
        True if succeeded.

    Raises:
        ValueError: If not in OFFSEASON phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase == "DRAFT":
        return True  # already open (draft admin start sets the flag too)
    if phase != "OFFSEASON":
        raise ValueError(f"Cannot start draft: currently in {phase}")

    return update_timestamp({"is_draft_time": True}, broadcast=True)


def end_draft() -> bool:
    """
    Close the draft phase.

    Sets is_draft_time=False.

    Returns:
        True if succeeded.

    Raises:
        ValueError: If not in DRAFT phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase == "OFFSEASON" and not ts.get("IsDraftTime"):
        return True  # already closed (draft admin complete clears the flag)
    if phase != "DRAFT":
        raise ValueError(f"Cannot end draft: currently in {phase}")

    return update_timestamp({"is_draft_time": False}, broadcast=True)


def start_recruiting() -> bool:
    """
    Open the recruiting window.

    Sets is_recruiting_locked=False and recruiting_synced=False.

    Returns:
        True if succeeded.

    Raises:
        ValueError: If not in OFFSEASON phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase != "OFFSEASON":
        raise ValueError(f"Cannot start recruiting: currently in {phase}")

    return update_timestamp(
        {"is_recruiting_locked": False, "recruiting_synced": False},
        broadcast=True,
    )


def end_recruiting() -> bool:
    """
    Close the recruiting window.

    Sets is_recruiting_locked=True and recruiting_synced=True.

    Returns:
        True if succeeded.

    Raises:
        ValueError: If not in RECRUITING phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase != "RECRUITING":
        raise ValueError(f"Cannot end recruiting: currently in {phase}")

    return update_timestamp(
        {"is_recruiting_locked": True, "recruiting_synced": True},
        broadcast=True,
    )


def start_new_season(league_year_id: int) -> Dict[str, Any]:
    """
    Transition from offseason to the regular season.

    End-season already moved the calendar to the new league year (week 0,
    offseason), so this step only:
      1. Runs the year-start financial books for it
      2. Sets week 1, regular season

    Args:
        league_year_id: The league year id of the season to start (the one
            the calendar is on; the previous behaviour of passing the NEXT
            year's id while the calendar was still on the old year is also
            accepted).

    Returns:
        Summary dict.

    Raises:
        ValueError: If not in OFFSEASON phase.
    """
    ts = get_current_timestamp()
    if ts is None:
        raise ValueError("No timestamp state found")

    phase = get_current_phase(ts)
    if phase != "OFFSEASON":
        raise ValueError(
            f"Cannot start new season: currently in {phase}. "
            "All offseason phases (FA, draft, recruiting) must be completed first."
        )

    engine = get_engine()
    old_season = int(ts.get("Season", 2026))
    summary: Dict[str, Any] = {"phase_transition": "OFFSEASON -> REGULAR_SEASON"}

    # 0. Preconditions — all checked BEFORE any write so a bad call leaves
    #    nothing half-done. `league_year_id` is the NEW year's league_years row,
    #    which POST /admin/initialize-next-league-year creates together with
    #    its game_weeks (1..weeks_in_season).
    from sqlalchemy import text as _text
    with engine.connect() as conn:
        ly_row = conn.execute(
            _text("SELECT id, league_year FROM league_years WHERE id = :lyid"),
            {"lyid": league_year_id},
        ).first()
        if not ly_row:
            raise ValueError(
                f"league_year_id {league_year_id} does not exist. Run "
                "POST /admin/initialize-next-league-year (creates the league_years "
                "row + game_weeks for the new year) before starting the season."
            )
        new_season = int(ly_row[1])
        if new_season < old_season:
            raise ValueError(
                f"league_year_id {league_year_id} is season {new_season}, which is "
                f"before the season the calendar is on ({old_season})."
            )
        if new_season > old_season + 1:
            raise ValueError(
                f"league_year_id {league_year_id} is season {new_season}; the calendar "
                f"is on {old_season}. Seasons cannot be skipped."
            )
        schedule_games = conn.execute(
            _text("SELECT COUNT(*) FROM gamelist g JOIN seasons s ON s.id = g.season "
                  "WHERE s.year = :yr"),
            {"yr": new_season},
        ).scalar() or 0
        if not schedule_games:
            raise ValueError(
                f"No schedule exists for {new_season} (gamelist is empty for that "
                f"season). Generate it in the Schedule Generator first."
            )
        gw_row_new = conn.execute(
            _text("SELECT id FROM game_weeks WHERE league_year_id = :lyid AND week_index = 1"),
            {"lyid": league_year_id},
        ).first()
        if not gw_row_new:
            raise ValueError(
                f"game_weeks has no week 1 for league_year_id {league_year_id}. Run "
                "POST /admin/initialize-next-league-year first."
            )
        new_week1_gw_id = int(gw_row_new[0])

    # 0b. Preseason training camp safety net. Camp (attribute focus and the
    #     position drills) is checklist step 14; if it was not run, run it
    #     now so a season never starts with the picks unresolved. apply_camp
    #     is one-shot, so this is a no-op when the step was already done.
    try:
        from services.training_camp import camp_run, apply_camp
        with engine.begin() as conn:
            if camp_run(conn, league_year_id):
                summary["training_camp"] = "already applied"
            else:
                camp_result = apply_camp(conn, league_year_id)
                summary["training_camp"] = {
                    "auto_applied": True,
                    "applied": camp_result.get("applied"),
                    "skipped": camp_result.get("skipped"),
                    "position_drills": camp_result.get("position_drills"),
                }
                logger.info(f"start_new_season: training camp auto-applied: {summary['training_camp']}")
    except Exception as e:
        logger.exception("start_new_season: training camp auto-apply failed")
        summary["training_camp_error"] = str(e)

    # 1. Year-start financial books for the NEW year (media payouts from the
    #    new year's media_total, signing bonuses for contracts signed this year).
    #    Previously this ran for the outgoing year, whose claim columns were
    #    already set, so the new year's books were silently skipped.
    try:
        from financials.books import run_year_start_books
        books_result = run_year_start_books(engine, new_season)
        summary["year_start_books"] = books_result
        logger.info(f"Year-start books for {new_season}: {books_result}")
    except Exception as e:
        logger.exception("start_new_season: year-start books failed")
        summary["year_start_books_error"] = str(e)

    # 2. Reset to regular season
    update_timestamp(
        {
            "season": new_season,
            "season_id": league_year_id,
            "week": 1,
            "is_offseason": False,
            "is_free_agency_locked": True,
            "is_draft_time": False,
            "is_recruiting_locked": True,
            "free_agency_round": 0,
            "run_games": False,
            "games_a_ran": False,
            "games_b_ran": False,
            "games_c_ran": False,
            "games_d_ran": False,
            "gm_actions_completed": False,
            "recruiting_synced": True,
        },
        broadcast=True,
    )
    # Sync league_state to new league year + week 1 (row verified above, so
    # this can no longer silently leave the frontend on the old year).
    with engine.begin() as conn:
        conn.execute(
            _text("UPDATE league_state SET current_league_year_id = :lyid, current_game_week_id = :gwid WHERE id = 1"),
            {"lyid": league_year_id, "gwid": new_week1_gw_id},
        )
        logger.info(f"Synced league_state to league_year_id={league_year_id}, week 1")
    summary["league_state_synced"] = True

    # Listed positions are keyed by league year; refresh them now so week-1
    # stats and rosters are not blank until the first advance_week.
    try:
        from services.listed_position import refresh_all_teams
        with engine.begin() as conn:
            refresh_all_teams(conn, league_year_id)
        summary["listed_positions_refreshed"] = True
    except Exception as e:
        logger.exception("start_new_season: listed position refresh failed")
        summary["listed_positions_error"] = str(e)

    summary["new_season"] = new_season
    summary["timestamp_updated"] = True

    logger.info(f"New season {new_season} started (league_year_id={league_year_id})")
    return summary


def update_timestamp(updates: Dict[str, Any], broadcast: bool = True) -> bool:
    """
    Update the timestamp state and optionally broadcast to WebSocket clients.

    Args:
        updates: Dictionary of fields to update (snake_case keys).
                 Valid fields: season, season_id, week, week_id,
                 games_a_ran, games_b_ran, games_c_ran, games_d_ran,
                 is_offseason, is_recruiting_locked, is_free_agency_locked,
                 is_draft_time, run_games, run_cron, recruiting_synced,
                 gm_actions_completed, free_agency_round
        broadcast: If True, broadcast updated state to all WebSocket clients

    Returns:
        True if update succeeded, False otherwise
    """
    if not updates:
        logger.warning("update_timestamp called with empty updates")
        return False

    engine = get_engine()
    ts_table = _get_timestamp_table()

    # Whitelist of allowed fields
    allowed_fields = {
        "season", "season_id", "week", "week_id",
        "games_a_ran", "games_b_ran", "games_c_ran", "games_d_ran",
        "is_offseason", "is_recruiting_locked", "is_free_agency_locked",
        "is_draft_time", "run_games", "run_cron", "recruiting_synced",
        "gm_actions_completed", "free_agency_round"
    }

    # Filter to only allowed fields
    filtered_updates = {k: v for k, v in updates.items() if k in allowed_fields}

    if not filtered_updates:
        logger.warning(f"No valid fields in updates: {updates.keys()}")
        return False

    try:
        with engine.connect() as conn:
            stmt = (
                update(ts_table)
                .where(ts_table.c.id == 1)
                .values(**filtered_updates)
            )
            result = conn.execute(stmt)
            conn.commit()

            if result.rowcount == 0:
                logger.error("Timestamp update affected 0 rows - does ID=1 exist?")
                return False

            logger.info(f"Timestamp updated: {filtered_updates}")

            # Invalidate bootstrap season context cache
            try:
                from bootstrap import invalidate_season_context
                invalidate_season_context()
            except Exception:
                pass

            # Broadcast to WebSocket clients
            if broadcast:
                from services.websocket_manager import ws_manager
                ws_manager.broadcast_timestamp()

            return True

    except Exception as e:
        logger.exception(f"Failed to update timestamp: {e}")
        return False


def set_subweek_completed(subweek: str, broadcast: bool = True) -> bool:
    """
    Mark a subweek as completed.

    Args:
        subweek: The subweek to mark complete ('a', 'b', 'c', or 'd')
        broadcast: If True, broadcast updated state to WebSocket clients

    Returns:
        True if update succeeded, False otherwise
    """
    subweek = subweek.lower()
    field_map = {
        "a": "games_a_ran",
        "b": "games_b_ran",
        "c": "games_c_ran",
        "d": "games_d_ran",
    }

    if subweek not in field_map:
        logger.error(f"Invalid subweek: {subweek}")
        return False

    return update_timestamp({field_map[subweek]: True}, broadcast=broadcast)


def set_run_games(running: bool, broadcast: bool = True) -> bool:
    """
    Set the RunGames flag (indicates simulation is actively running).

    Args:
        running: True if simulation is running, False when complete
        broadcast: If True, broadcast updated state to WebSocket clients

    Returns:
        True if update succeeded, False otherwise
    """
    return update_timestamp({"run_games": running}, broadcast=broadcast)


def _ensure_postseason_game_week(conn, league_year_id: int, week_index: int,
                                 weeks_in_season: int) -> Optional[int]:
    """Return the game_weeks id for (league_year, week). Regular-season rows
    must already exist (initialize-next-league-year creates them); postseason
    rows (week_index > weeks_in_season) are inserted on demand, labelled
    "Postseason Wk N". Returns None only for a missing regular-season row."""
    from sqlalchemy import text as _t
    row = conn.execute(
        _t("SELECT id FROM game_weeks WHERE league_year_id = :lyid AND week_index = :w"),
        {"lyid": league_year_id, "w": week_index},
    ).first()
    if row:
        return int(row[0])
    if week_index <= weeks_in_season:
        return None
    conn.execute(
        _t("INSERT IGNORE INTO game_weeks (league_year_id, week_index, label) "
           "VALUES (:lyid, :w, :label)"),
        {"lyid": league_year_id, "w": week_index,
         "label": f"Postseason Wk {week_index - weeks_in_season}"},
    )
    row = conn.execute(
        _t("SELECT id FROM game_weeks WHERE league_year_id = :lyid AND week_index = :w"),
        {"lyid": league_year_id, "w": week_index},
    ).first()
    if row:
        logger.info("game_weeks: created postseason row week %d for league_year_id %d",
                    week_index, league_year_id)
        return int(row[0])
    return None


def advance_week(broadcast: bool = True) -> bool:
    """
    Advance to the next week and reset all game completion flags.

    Args:
        broadcast: If True, broadcast updated state to WebSocket clients

    Returns:
        True if update succeeded, False otherwise
    """
    engine = get_engine()
    ts_table = _get_timestamp_table()

    try:
        with engine.connect() as conn:
            # Get current week and season (year number for financial books)
            row = conn.execute(
                select(ts_table.c.week, ts_table.c.season).where(ts_table.c.id == 1)
            ).first()

            if not row:
                logger.error("No timestamp row found")
                return False

            current_week = row[0]
            league_year = row[1]
            new_week = current_week + 1

            # Update week and reset game flags
            stmt = (
                update(ts_table)
                .where(ts_table.c.id == 1)
                .values(
                    week=new_week,
                    games_a_ran=False,
                    games_b_ran=False,
                    games_c_ran=False,
                    games_d_ran=False,
                )
            )
            conn.execute(stmt)

            # Sync league_state.current_game_week_id so bootstrap/frontend
            # reads the same week as the admin panel. game_weeks only has
            # rows for 1..weeks_in_season, so postseason weeks (53+) are
            # created here on demand — that gives the injury tick its claim
            # row and keeps the frontend's week pointer moving. Weekly books
            # are gated separately below (salary is pro-rated over
            # weeks_in_season, so postseason weeks must NOT pay salary).
            weeks_in_season = None
            try:
                from sqlalchemy import text as _text
                ly_row_sync = conn.execute(
                    _text("SELECT id, weeks_in_season FROM league_years WHERE league_year = :yr"),
                    {"yr": league_year},
                ).first()
                if ly_row_sync:
                    lyid_sync = int(ly_row_sync[0])
                    weeks_in_season = int(ly_row_sync[1] or _DEFAULT_SEASON_WEEKS)
                    # Completed week (for the tick claim) and the new week.
                    _ensure_postseason_game_week(conn, lyid_sync, current_week, weeks_in_season)
                    gw_id_new = _ensure_postseason_game_week(conn, lyid_sync, new_week, weeks_in_season)
                    if gw_id_new:
                        conn.execute(
                            _text("UPDATE league_state SET current_game_week_id = :gwid WHERE id = 1"),
                            {"gwid": gw_id_new},
                        )
            except Exception as e:
                logger.warning(f"Failed to sync league_state game week: {e}")

            conn.commit()

            logger.info(f"Advanced from week {current_week} to week {new_week}")

            # Invalidate bootstrap season context cache
            try:
                from bootstrap import invalidate_season_context
                invalidate_season_context()
            except Exception:
                pass

            # Decrement injury weeks and clean up healed players. Resolve the
            # completed week's game_weeks row so the tick is claimed atomically
            # and can't be double-applied by the all-levels runner (MLB-18/19/29).
            try:
                from sqlalchemy import text as _text2
                gw_id_for_tick = None
                ly_row_tick = conn.execute(
                    _text2("SELECT id FROM league_years WHERE league_year = :yr"),
                    {"yr": league_year},
                ).first()
                if ly_row_tick:
                    gw_row_tick = conn.execute(
                        _text2("SELECT id FROM game_weeks WHERE league_year_id = :lyid AND week_index = :w"),
                        {"lyid": int(ly_row_tick[0]), "w": current_week},
                    ).first()
                    if gw_row_tick:
                        gw_id_for_tick = int(gw_row_tick[0])
                healed = _tick_injuries(engine, gw_id_for_tick)
                if healed == -1:
                    logger.info(f"Injury tick for week {current_week}: already ticked, skipped")
                else:
                    logger.info(f"Injury tick for week {current_week}: {healed} players healed")
            except Exception as e:
                logger.exception(f"Injury tick failed for week {current_week}, continuing")

            # In-season practice for the completed week: one week of credit
            # on each player's practice attribute and practice position
            # (services/familiarity). Regular-season weeks only; claimed per
            # (league year, week) so it can't be double-applied.
            if weeks_in_season is not None and 1 <= current_week <= weeks_in_season:
                try:
                    from sqlalchemy import text as _text_fp
                    from services.familiarity import run_weekly_practice
                    with engine.begin() as fam_conn:
                        off = fam_conn.execute(_text_fp(
                            "SELECT is_offseason FROM timestamp_state WHERE id = 1")).scalar()
                        ly_fp = fam_conn.execute(_text_fp(
                            "SELECT id FROM league_years WHERE league_year = :yr"),
                            {"yr": league_year}).scalar()
                        if ly_fp and not off:
                            practice_result = run_weekly_practice(fam_conn, int(ly_fp), int(current_week))
                            logger.info(f"Weekly practice for week {current_week}: {practice_result}")
                except Exception:
                    logger.exception(f"Weekly practice failed for week {current_week}, continuing")

            # Run financial books for the completed week — regular season
            # only. Salary is pro-rated over weeks_in_season; postseason
            # weeks would pay an extra installment.
            if weeks_in_season is not None and current_week > weeks_in_season:
                logger.info(f"Week books skipped for postseason week {current_week}")
            else:
                try:
                    from financials.books import run_week_books
                    books_result = run_week_books(engine, league_year, current_week)
                    logger.info(f"Week books for week {current_week}: {books_result}")
                except Exception as e:
                    logger.exception(f"Week books failed for week {current_week}, continuing")

            # Process expired waivers (before FA auction so cleared players
            # who enter auction get their first phase tick this cycle)
            try:
                from sqlalchemy import text as _text
                ly_row_wv = conn.execute(
                    _text("SELECT id FROM league_years WHERE league_year = :yr"),
                    {"yr": league_year},
                ).first()
                if ly_row_wv:
                    from services.waivers import process_expired_waivers
                    waiver_result = process_expired_waivers(conn, new_week, int(ly_row_wv[0]))
                    conn.commit()
                    logger.info(f"Waiver processing for week {new_week}: {waiver_result}")
            except Exception as e:
                logger.exception(f"Waiver processing failed for week {new_week}, continuing")

            # Process FA auction phase transitions
            try:
                from sqlalchemy import text as _text
                ly_row_auc = conn.execute(
                    _text("SELECT id FROM league_years WHERE league_year = :yr"),
                    {"yr": league_year},
                ).first()
                if ly_row_auc:
                    from services.fa_auction import advance_auction_phases
                    auc_result = advance_auction_phases(conn, new_week, int(ly_row_auc[0]))
                    conn.commit()
                    logger.info(f"FA auction phases for week {new_week}: {auc_result}")
            except Exception as e:
                logger.exception(f"FA auction phase advance failed for week {new_week}, continuing")

            # Refresh listed positions for all teams
            try:
                from sqlalchemy import text as _text
                from services.listed_position import refresh_all_teams
                ly_row = conn.execute(
                    _text("SELECT id FROM league_years WHERE league_year = :yr"),
                    {"yr": league_year},
                ).first()
                if ly_row:
                    refresh_all_teams(conn, int(ly_row[0]))
                    conn.commit()
                    logger.info(f"Listed positions refreshed for week {new_week}")
            except Exception:
                logger.exception("Listed position refresh failed, continuing")

            # Who ran each organization this week (services/staff_history).
            try:
                from sqlalchemy import text as _text_sh
                from services.staff_history import record_current
                with engine.begin() as staff_conn:
                    ly_sh = staff_conn.execute(_text_sh(
                        "SELECT id FROM league_years WHERE league_year = :yr"),
                        {"yr": league_year}).scalar()
                    if ly_sh:
                        recorded = record_current(staff_conn, int(ly_sh), int(current_week))
                        logger.info(f"Staff history for week {current_week}: {recorded}")
            except Exception:
                logger.exception("Staff history recording failed, continuing")

            # Broadcast to WebSocket clients
            if broadcast:
                from services.websocket_manager import ws_manager
                ws_manager.broadcast_timestamp()

            return True

    except Exception as e:
        logger.exception(f"Failed to advance week: {e}")
        return False


def reset_week_games(broadcast: bool = True) -> bool:
    """
    Reset all game completion flags without advancing the week.

    Args:
        broadcast: If True, broadcast updated state to WebSocket clients

    Returns:
        True if update succeeded, False otherwise
    """
    return update_timestamp(
        {
            "games_a_ran": False,
            "games_b_ran": False,
            "games_c_ran": False,
            "games_d_ran": False,
        },
        broadcast=broadcast
    )


_CAREER_MALUS_FRACTION = 0.2


def _tick_injuries(engine, game_week_id: int | None = None, weeks: int = 1) -> int:
    """
    Decrement weeks_remaining on **all** active injury events by ``weeks``
    (1 per advanced week; OFFSEASON_INJURY_WEEKS at season end).

    When ``game_week_id`` is supplied the tick is claimed atomically against
    ``game_weeks.injuries_ticked_at`` so the same week can never be decremented
    twice if two flows process it (advance_week + the all-levels season runner).
    Returns -1 without decrementing if the week was already ticked (MLB-18/19/29).

    After decrementing, for each injured player we check whether ANY events
    still have weeks_remaining > 0.  If so, we update ``player_injury_state``
    to point at the longest-remaining event.  If none remain, the player is
    healed and the state row is deleted.

    For career-eligible injuries that just reached 0, a permanent
    ``career_injuries`` record is created with a fractional malus.

    Returns:
        Number of players fully healed this tick.
    """
    import json
    from sqlalchemy import text as sa_text

    with engine.begin() as conn:
        # 0) Idempotency guard: claim this game-week's injury tick. If another
        #    flow already ticked it, rowcount is 0 and we skip — preventing the
        #    double-decrement that healed injuries early (MLB-18/19/29).
        if game_week_id is not None:
            claimed = conn.execute(sa_text("""
                UPDATE game_weeks SET injuries_ticked_at = NOW()
                WHERE id = :gw AND injuries_ticked_at IS NULL
            """), {"gw": int(game_week_id)}).rowcount
            if not claimed:
                return -1

        # 1) Decrement weeks on ALL active injury events for injured players
        #    (not just the single current_event_id)
        conn.execute(sa_text("""
            UPDATE player_injury_events pie
            JOIN player_injury_state pis ON pis.player_id = pie.player_id
            SET pie.weeks_remaining = GREATEST(pie.weeks_remaining - :weeks, 0)
            WHERE pis.status = 'injured' AND pie.weeks_remaining > 0
        """), {"weeks": max(1, int(weeks))})

        # 1b) Create career injuries for career-eligible events that just
        #     hit weeks_remaining = 0 (they were decremented from 1 → 0
        #     in the UPDATE above).
        just_healed_rows = conn.execute(sa_text("""
            SELECT pie.id AS event_id,
                   pie.player_id,
                   pie.malus_json
            FROM player_injury_events pie
            JOIN injury_types it ON it.id = pie.injury_type_id
            WHERE pie.weeks_remaining = 0
              AND pie.weeks_assigned > 0
              AND it.career_eligible = 1
              AND NOT EXISTS (
                  SELECT 1 FROM career_injuries ci
                  WHERE ci.origin_event_id = pie.id
              )
        """)).mappings().all()

        for row in just_healed_rows:
            raw_malus = row["malus_json"]
            try:
                malus = raw_malus if isinstance(raw_malus, dict) else json.loads(raw_malus)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(malus, dict):
                continue

            # Compute permanent career malus as a fraction of the acute effect.
            # Acute multiplier 0.7 (30% reduction) → career = 1 - (0.3 * 0.2) = 0.94.
            # Exclude stamina_pct — stamina recovers fully.
            career_malus = {}
            for attr, factor in malus.items():
                if attr == "stamina_pct":
                    continue
                try:
                    f = float(factor)
                except (TypeError, ValueError):
                    continue
                if f >= 1.0:
                    continue  # no reduction to carry forward
                reduction = 1.0 - f
                career_factor = 1.0 - (reduction * _CAREER_MALUS_FRACTION)
                career_malus[attr] = round(career_factor, 4)

            if not career_malus:
                continue

            conn.execute(sa_text("""
                INSERT INTO career_injuries
                    (player_id, origin_event_id, career_malus_json, created_at)
                VALUES
                    (:player_id, :event_id, :career_malus_json, NOW())
            """), {
                "player_id": int(row["player_id"]),
                "event_id": int(row["event_id"]),
                "career_malus_json": json.dumps(career_malus),
            })

        # 2) For each injured player, find the event with the longest
        #    remaining weeks.  If it's > 0, update state to track that event.
        conn.execute(sa_text("""
            UPDATE player_injury_state pis
            JOIN (
                SELECT pie.player_id,
                       MAX(pie.id) AS best_event_id,
                       bw.max_weeks AS best_weeks
                FROM player_injury_events pie
                INNER JOIN (
                    SELECT player_id, MAX(weeks_remaining) AS max_weeks
                    FROM player_injury_events
                    WHERE weeks_remaining > 0
                    GROUP BY player_id
                ) bw ON bw.player_id = pie.player_id
                    AND pie.weeks_remaining = bw.max_weeks
                GROUP BY pie.player_id, bw.max_weeks
            ) best ON best.player_id = pis.player_id
            SET pis.current_event_id = best.best_event_id,
                pis.weeks_remaining  = best.best_weeks
            WHERE pis.status = 'injured'
        """))

        # 3) Delete state rows for players with NO remaining active events
        result = conn.execute(sa_text("""
            DELETE pis FROM player_injury_state pis
            LEFT JOIN player_injury_events pie
                ON pie.player_id = pis.player_id AND pie.weeks_remaining > 0
            WHERE pis.status = 'injured' AND pie.id IS NULL
        """))
        healed = result.rowcount

        # 4) Clean up any stale healthy rows (shouldn't exist, but belt-and-suspenders)
        conn.execute(sa_text("""
            DELETE FROM player_injury_state
            WHERE status = 'healthy'
        """))

    return healed
