# services/league_events.py
"""
League event calendar: what happens when, in real (wall-clock) time.

One source for the public schedule page, the .ics feed, the admin calendar,
and any service that wants "when is the next X" (the next FA round, the
next recruiting week, the next game day).

Inputs
  * scheduled_jobs (services/job_scheduler.py). Every schedulable action is a
    job type (services/jobs). A job definition is one of
        cron / interval / once  - the scheduler fires it automatically
        planned                 - a target date the admin announces and then
                                  runs by hand (or that only marks a date,
                                  job type ``milestone``)
        manual                  - no date; never on the calendar
    plus calendar columns: calendar_public (NULL = category default),
    calendar_title (may use {week} {subweek} {round} {year} placeholders),
    calendar_category, calendar_note.
  * The league's current state (timestamp_state, gamelist, recruiting /
    IFA / draft state), so fires can be labeled: the 3rd fire of the daily
    sim job is "Week 14 games, subweek c"; the next FA advance is "round 4".
  * job_runs, for what already happened.

Projection
  Every future fire of every enabled job inside the window is put on one
  time line and replayed in order against a copy of the league state. Each
  job type has a stepper that (a) says what the fire would do, given the
  projected state, and (b) moves the state on (week, subweek, FA round,
  phase). So a planned "start free agency" on Dec 10 followed by a daily
  "advance FA round" projects rounds 1..N from Dec 10 on, and a sim job's
  fires stop producing game days once the projected schedule runs out.
  A fire whose phase guard would not pass in the projected state is
  dropped (it would be skipped by the scheduler too).

Event shape (JSON-ready):
  {id, title, category, start (ISO UTC), end, status, tentative, public,
   job_id, job_type, detail{...}, note}
  status:  done | running | scheduled | planned | delayed
    scheduled - the scheduler fires it at this time
    planned   - an announced date; the admin runs it by hand
    delayed   - a planned date that has passed without a run
  tentative: the label depends on assumptions (postseason length,
    schedule not generated yet), not the time.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import threading
import time as _time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Categories
# ---------------------------------------------------------------------------
CATEGORIES: Dict[str, Dict[str, Any]] = {
    "games":          {"label": "Games",                 "public": True,  "minutes": 60},
    "postseason":     {"label": "Postseason",            "public": True,  "minutes": 60},
    "special_events": {"label": "All-Star & WBC",        "public": True,  "minutes": 60},
    "season":         {"label": "Season milestones",     "public": True,  "minutes": 30},
    "free_agency":    {"label": "Free agency",           "public": True,  "minutes": 30},
    "draft":          {"label": "Draft",                 "public": True,  "minutes": 60},
    "recruiting":     {"label": "Recruiting",            "public": True,  "minutes": 30},
    "ifa":            {"label": "International signing", "public": True,  "minutes": 30},
    "finance":        {"label": "Finance",               "public": False, "minutes": 15},
    "admin":          {"label": "League admin",          "public": False, "minutes": 15},
}

# Default category per job type (a job row's calendar_category overrides).
JOB_CATEGORY: Dict[str, str] = {
    "sim_next_subweek": "games",
    "sim_subweek": "games",
    "run_week": "games",
    "advance_week": "admin",
    "playoffs_process_and_advance": "postseason",
    "playoffs_generate": "postseason",
    "playoffs_advance": "postseason",
    "conf_tournaments_generate": "postseason",
    "conf_tournaments_advance": "postseason",
    "allstar_simulate": "special_events",
    "wbc_step": "special_events",
    "fa_advance_round": "free_agency",
    "fa_end": "free_agency",
    "fa_advance_phases": "free_agency",
    "recruiting_advance_week": "recruiting",
    "recruiting_rankings_regenerate": "recruiting",
    "transfer_portal_advance_week": "recruiting",
    "ifa_advance_week": "ifa",
    "draft_auto_pick_expired": "admin",
    "draft_start": "draft",
    "draft_start_day": "draft",
    "draft_post_discord": "admin",
    "draft_advance_signing": "draft",
    "draft_run_auto_rounds": "draft",
    "draft_complete": "draft",
    "books_run_week": "finance",
    "books_playoff_revenue": "finance",
    "books_year_end_interest": "finance",
    "books_year_start": "finance",
    "init_next_league_year": "admin",
    "end_season": "season",
    "archive_season": "admin",
    "schedule_generate": "admin",
    "start_new_season": "season",
    "training_camp_apply": "season",
    "phase_action": "season",
    "offseason_checklist_step": "admin",
    "trade_queue_digest": "admin",
    "milestone": "season",
}

PHASE_ACTION_EFFECT = {
    # action: (category, title, phase after)
    "start_free_agency": ("free_agency", "Free agency opens", "FREE_AGENCY"),
    "end_free_agency": ("free_agency", "Free agency closes", "OFFSEASON"),
    "start_draft": ("draft", "Draft opens", "DRAFT"),
    "end_draft": ("draft", "Draft closes", "OFFSEASON"),
    "start_recruiting": ("recruiting", "Recruiting opens", "RECRUITING"),
    "end_recruiting": ("recruiting", "Recruiting closes", "OFFSEASON"),
}

SUBWEEKS = ("a", "b", "c", "d")
POSTSEASON_WEEKS_GUESS = 8
MAX_FIRES_PER_JOB = 600
MAX_WINDOW_DAYS = 400


def job_category(job: Dict[str, Any]) -> str:
    c = job.get("calendar_category")
    if c in CATEGORIES:
        return c
    if job.get("job_type") == "milestone":
        c = (job.get("params") or {}).get("category")
        if c in CATEGORIES:
            return c
    if job.get("job_type") == "phase_action":
        eff = PHASE_ACTION_EFFECT.get((job.get("params") or {}).get("action"))
        if eff:
            return eff[0]
    return JOB_CATEGORY.get(job.get("job_type"), "admin")


def job_is_public(job: Dict[str, Any]) -> bool:
    v = job.get("calendar_public")
    if v is not None:
        return bool(v)
    return bool(CATEGORIES[job_category(job)]["public"])


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def parse_dt(v) -> Optional[datetime]:
    """ISO string / datetime -> naive UTC."""
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        dt = v
    else:
        s = str(v).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(microsecond=0)


def job_fires(job: Dict[str, Any], start: datetime, end: datetime, now: datetime,
              limit: int = MAX_FIRES_PER_JOB) -> List[Tuple[datetime, str]]:
    """
    Future fire times of one job definition in (now, end], as (t, status).
    Planned dates that have passed without a run come back at ``now`` with
    status 'delayed' so they still drive the projection.
    """
    kind = job.get("schedule_kind")
    if not job.get("enabled"):
        return []
    out: List[Tuple[datetime, str]] = []
    lo = max(start, now)
    if kind == "planned":
        at = parse_dt(job.get("run_at"))
        if at is None:
            return []
        if at <= now:
            last = parse_dt(job.get("last_run_at"))
            if last is not None and last >= at - timedelta(hours=12) and job.get("last_status") == "succeeded":
                return []  # it ran; job_runs shows it as done
            return [(now, "delayed")] if end >= now else []
        return [(at, "planned")] if at <= end else []
    if kind == "once":
        at = parse_dt(job.get("next_run_at"))
        return [(at, "scheduled")] if at and lo <= at <= end else []
    if kind == "interval":
        step = int(job.get("interval_s") or 0)
        t = parse_dt(job.get("next_run_at"))
        if step <= 0 or t is None:
            return []
        if t < lo:
            t = t + timedelta(seconds=step * ((lo - t).total_seconds() // step + 1))
        while t <= end and len(out) < limit:
            out.append((t, "scheduled"))
            t = t + timedelta(seconds=step)
        return out
    if kind == "cron" and job.get("cron_expr"):
        from services.job_scheduler import cron_fire_times, DEFAULT_TZ
        tz = job.get("timezone") or DEFAULT_TZ
        cur = lo - timedelta(seconds=1)
        while len(out) < limit:
            batch = cron_fire_times(job["cron_expr"], tz, 50, after_utc=cur)
            for t in batch:
                if t > end or len(out) >= limit:
                    return out
                out.append((t, "scheduled"))
            cur = batch[-1]
        return out
    return []


# ---------------------------------------------------------------------------
# Projected state
# ---------------------------------------------------------------------------
def new_state(**kw) -> Dict[str, Any]:
    """
    The projection state. Keys:
      phase, league_year, week, subweeks_done (list), weeks_in_season,
      games {(week, subweek): {game_type: n}} for the year being played,
      next_games (same, for league_year+1 if its schedule exists),
      last_game_week, fa_round, recruiting {week, total}, ifa {week, total},
      draft {phase, round, total_rounds}, postseason_weeks_guess
    """
    st = {
        "phase": "OFFSEASON", "league_year": None, "week": 0, "subweeks_done": [],
        "weeks_in_season": 52, "games": {}, "next_games": {}, "fa_round": 0,
        "recruiting": None, "ifa": None, "draft": None,
        "postseason_weeks_guess": POSTSEASON_WEEKS_GUESS, "season_over": False,
    }
    st.update(kw)
    st["last_game_week"] = max((w for (w, _sw) in st["games"]), default=0)
    return st


def _week_kind(st: Dict[str, Any], week: int) -> str:
    return "postseason" if week > int(st["weeks_in_season"]) else "regular"


def _sim_one(st: Dict[str, Any], week: int, subweek: str, *, advance: bool) -> List[Dict[str, Any]]:
    """Project one subweek being simmed; returns event parts."""
    events: List[Dict[str, Any]] = []
    games = st["games"].get((week, subweek)) or {}
    wis = int(st["weeks_in_season"])
    guess_end = wis + int(st["postseason_weeks_guess"])
    known = bool(games)
    if not known and week > max(st["last_game_week"], wis) and week > guess_end:
        st["season_over"] = True
        return events
    detail = {"year": st["league_year"], "week": week, "subweek": subweek,
              "games": sum(games.values()) if games else None,
              "game_types": sorted(games) if games else []}
    post = _week_kind(st, week) == "postseason" or "playoff" in games
    if games or not post:
        if games or week <= wis:
            title = f"Week {week} games" + (f" (subweek {subweek})" if subweek else "")
            if post:
                title = f"Postseason week {week - wis} games" + (f" (subweek {subweek})" if subweek else "")
            events.append({"category": "postseason" if post else "games", "title": title,
                           "detail": detail, "tentative": not known})
    else:
        events.append({"category": "postseason", "title": f"Postseason games, if scheduled (week {week})",
                       "detail": detail, "tentative": True})
    if week == 1 and subweek == "a":
        events.append({"category": "season", "title": f"Opening day {st['league_year'] or ''}".strip(),
                       "detail": detail, "tentative": not known})
    if week == wis and subweek == "d":
        events.append({"category": "season", "title": "Regular season ends", "detail": detail, "tentative": not known})
    if week == wis + 1 and subweek == "a":
        events.append({"category": "postseason", "title": "Postseason begins", "detail": detail, "tentative": not known})
    done = set(st["subweeks_done"])
    done.add(subweek)
    st["subweeks_done"] = sorted(done)
    if advance and done >= set(SUBWEEKS):
        st["week"] = week + 1
        st["subweeks_done"] = []
    return events


def _next_subweek(st: Dict[str, Any]) -> Optional[str]:
    for s in SUBWEEKS:
        if s not in st["subweeks_done"]:
            return s
    return None


# Steppers: fn(state, job, params) -> list of event parts; they mutate state.
Stepper = Callable[[Dict[str, Any], Dict[str, Any], Dict[str, Any]], List[Dict[str, Any]]]
STEPPERS: Dict[str, Stepper] = {}


def stepper(*names: str):
    def deco(fn):
        for n in names:
            STEPPERS[n] = fn
        return fn
    return deco


@stepper("sim_next_subweek")
def _st_sim_next_subweek(st, job, p):
    if st["season_over"]:
        return []
    sw = _next_subweek(st)
    if sw is None:  # week complete but not advanced (auto_advance off)
        return []
    week = int(st["week"] or 1)
    return _sim_one(st, week, sw, advance=p.get("auto_advance", True) is not False)


@stepper("sim_subweek")
def _st_sim_subweek(st, job, p):
    try:
        week, sw = int(p.get("week")), str(p.get("subweek") or "").lower()
    except (TypeError, ValueError):
        return []
    if sw not in SUBWEEKS:
        return []
    return _sim_one(st, week, sw, advance=False)


@stepper("run_week")
def _st_run_week(st, job, p):
    if st["season_over"]:
        return []
    week = int(st["week"] or 1)
    parts: List[Dict[str, Any]] = []
    for sw in SUBWEEKS:
        if sw not in st["subweeks_done"]:
            parts.extend(e for e in _sim_one(st, week, sw, advance=False)
                         if not e["title"].startswith(("Week", "Postseason week", "Postseason games")))
            if st["season_over"]:
                return parts
    st["week"], st["subweeks_done"] = week + 1, []
    games = sum(sum(v.values()) for (w, _s), v in st["games"].items() if w == week)
    post = _week_kind(st, week) == "postseason"
    wis = int(st["weeks_in_season"])
    title = f"Postseason week {week - wis} games" if post else f"Week {week} games"
    head = {"category": "postseason" if post else "games", "title": title,
            "detail": {"year": st["league_year"], "week": week, "games": games or None},
            "tentative": not games}
    return [head] + parts


@stepper("advance_week")
def _st_advance_week(st, job, p):
    st["week"] = int(st["week"] or 0) + 1
    st["subweeks_done"] = []
    return [{"title": f"Advance to week {st['week']}", "detail": {"week": st["week"]}}]


@stepper("fa_advance_round")
def _st_fa_round(st, job, p):
    st["fa_round"] = int(st["fa_round"] or 0) + 1
    return [{"title": f"Free agency round {st['fa_round']} processes", "detail": {"round": st["fa_round"]}}]


@stepper("fa_end")
def _st_fa_end(st, job, p):
    st["phase"] = "OFFSEASON"
    return [{"title": "Free agency closes", "detail": {"round": st["fa_round"]}}]


@stepper("recruiting_advance_week")
def _st_recruiting(st, job, p):
    rec = st.get("recruiting") or {"week": 0, "total": None}
    times = max(1, int(p.get("times") or 1))
    total = rec.get("total")
    if total and rec["week"] >= total:
        return []
    rec["week"] = rec["week"] + times if not total else min(total, rec["week"] + times)
    st["recruiting"] = rec
    tail = f" of {total}" if total else ""
    last = bool(total and rec["week"] >= total)
    return [{"title": f"Recruiting week {rec['week']}{tail} processes" + (" (final week)" if last else ""),
             "detail": {"week": rec["week"], "total": total}}]


@stepper("transfer_portal_advance_week")
def _st_transfer_portal(st, job, p):
    portal = st.get("transfer_portal")
    if not portal or portal.get("status") == "complete":
        return []
    total = int(portal.get("total") or 5)
    times = max(1, int(p.get("times") or 1))
    week = int(portal.get("week") or 0)
    if portal.get("status") == "pending":
        portal.update(status="active", week=1)
        return [{"title": "Transfer portal opens", "detail": {"week": 1, "total": total}}]
    # Processing week N moves the window to N + 1; the last one closes it.
    done = min(total, week + times - 1)
    portal["week"] = done + 1
    last = done >= total
    if last:
        portal["status"] = "complete"
    return [{"title": f"Transfer portal week {done} of {total} processes" + (" (final week)" if last else ""),
             "detail": {"week": done, "total": total}}]


@stepper("ifa_advance_week")
def _st_ifa(st, job, p):
    ifa = st.get("ifa")
    if not ifa or ifa.get("status") in ("complete", "completed", "closed"):
        return []
    total = ifa.get("total")
    if total and ifa["week"] >= total:
        return []
    ifa["week"] = ifa["week"] + 1
    tail = f" of {total}" if total else ""
    return [{"title": f"International signing week {ifa['week']}{tail}", "detail": {"week": ifa["week"], "total": total}}]


@stepper("phase_action")
def _st_phase_action(st, job, p):
    action = p.get("action")
    eff = PHASE_ACTION_EFFECT.get(action)
    if not eff:
        return []
    st["phase"] = eff[2]
    if action == "start_free_agency":
        st["fa_round"] = 1  # timestamp.start_free_agency opens at round 1
    if action == "start_recruiting":
        rec = st.get("recruiting") or {}
        st["recruiting"] = {"week": 0, "total": rec.get("total")}
    return [{"category": eff[0], "title": eff[1], "detail": {"action": action}}]


@stepper("end_season")
def _st_end_season(st, job, p):
    year = st["league_year"]
    st.update({
        "phase": "OFFSEASON", "week": 0, "subweeks_done": [], "season_over": False,
        "league_year": (year + 1) if year else None,
        "games": st.get("next_games") or {}, "next_games": {},
    })
    st["last_game_week"] = max((w for (w, _s) in st["games"]), default=0)
    return [{"title": f"Season {year} ends: contracts, aging and progression" if year else "Season ends",
             "detail": {"year": year}}]


@stepper("start_new_season")
def _st_start_new_season(st, job, p):
    st.update({"phase": "REGULAR_SEASON", "week": 1, "subweeks_done": [], "season_over": False})
    return [{"title": f"Season {st['league_year'] or ''} begins".replace("  ", " "), "detail": {"year": st["league_year"]}}]


@stepper("training_camp_apply")
def _st_camp(st, job, p):
    return [{"title": "Spring Training results", "detail": {}}]


@stepper("milestone")
def _st_milestone(st, job, p):
    return [{"title": str(p.get("title") or job.get("name") or "Milestone"), "detail": {}}]


LEVEL_LABELS = {9: "MLB", 8: "Triple-A", 7: "Double-A", 6: "High-A", 5: "Single-A", 3: "College"}


@stepper("draft_start")
def _st_draft_start(st, job, p):
    st["phase"] = "DRAFT"
    d = st.get("draft") or {}
    rounds = d.get("total_rounds")
    return [{"title": "Draft begins", "detail": {"rounds": rounds}}]


@stepper("draft_start_day")
def _st_draft_start_day(st, job, p):
    return [{"title": "Draft: the next draft day begins", "detail": {}}]


@stepper("draft_run_auto_rounds")
def _st_draft_auto(st, job, p):
    return [{"title": "Draft: auto rounds are picked", "detail": {}}]


@stepper("draft_advance_signing")
def _st_draft_signing(st, job, p):
    return [{"title": "Draft picks close; signing period opens", "detail": {}}]


@stepper("draft_complete")
def _st_draft_complete(st, job, p):
    return [{"title": "Draft signing period ends", "detail": {}}]


@stepper("playoffs_generate")
def _st_playoffs_generate(st, job, p):
    lvl = int(p.get("league_level") or 9)
    name = "College tournament field" if lvl == 3 else f"{LEVEL_LABELS.get(lvl, f'Level {lvl}')} playoff bracket"
    return [{"title": f"{name} announced", "detail": {"level": lvl}}]


@stepper("conf_tournaments_generate")
def _st_conf_generate(st, job, p):
    return [{"title": "Conference tournaments set", "detail": {"level": 3}}]


@stepper("playoffs_advance", "playoffs_process_and_advance", "conf_tournaments_advance")
def _st_playoffs_advance(st, job, p):
    lvl = int(p.get("league_level") or (3 if job["job_type"] == "conf_tournaments_advance" else 9))
    return [{"title": f"{LEVEL_LABELS.get(lvl, f'Level {lvl}')} postseason: next round set if ready",
             "detail": {"level": lvl}, "tentative": True}]


@stepper("allstar_simulate")
def _st_allstar(st, job, p):
    return [{"title": "All-Star Game", "detail": {"event_id": p.get("event_id")}}]


WBC_STEP_TITLES = {
    "generate_rosters": "World Baseball Classic rosters announced",
    "generate_pool_games": "World Baseball Classic pool play scheduled",
    "process_pool_results": "World Baseball Classic pool standings final",
    "generate_knockout": "World Baseball Classic knockout bracket set",
    "advance_knockout": "World Baseball Classic: next knockout round",
}


@stepper("wbc_step")
def _st_wbc(st, job, p):
    return [{"title": WBC_STEP_TITLES.get(p.get("step"), "World Baseball Classic"),
             "detail": {"event_id": p.get("event_id"), "step": p.get("step")}}]


@stepper("recruiting_rankings_regenerate")
def _st_rec_rankings(st, job, p):
    return [{"title": "Recruiting star rankings released", "detail": {}}]


def _st_generic(st, job, p):
    from services.jobs import get_job
    try:
        title = get_job(job["job_type"]).title
    except KeyError:
        title = job.get("job_type") or "Job"
    return [{"title": job.get("name") or title, "detail": {}}]


# Phases each job type needs (mirrors the @job phases; a job's guards override).
def _required_phases(job: Dict[str, Any]) -> Optional[List[str]]:
    g = job.get("guards") or {}
    if g.get("require_phase") is not None:
        return list(g["require_phase"]) or None
    try:
        from services.jobs import get_job
        return get_job(job["job_type"]).phases
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Projection
# ---------------------------------------------------------------------------
class _Fmt(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def _event_id(job_id, t: datetime, n: int) -> str:
    return f"j{job_id or 0}-{int(t.replace(tzinfo=timezone.utc).timestamp())}-{n}"


def project(state: Dict[str, Any], timeline: Iterable[Tuple[datetime, str, Dict[str, Any]]],
            *, include_skipped: bool = False) -> List[Dict[str, Any]]:
    """
    Replay future fires against a copy of the state.

    timeline: (time, status, job) sorted or not; jobs are scheduled_jobs dicts
      (job_type, params, guards, calendar_* ...).
    """
    st = copy.deepcopy(state)
    out: List[Dict[str, Any]] = []
    order = sorted(timeline, key=lambda x: (x[0], int(x[2].get("id") or 0)))
    for t, status, job in order:
        phases = _required_phases(job)
        if phases and st["phase"] not in phases:
            if include_skipped:
                out.append(_mk(job, t, status, {"title": f"{job.get('name') or job['job_type']}: skipped",
                                                "detail": {"reason": f"projected phase {st['phase']}"}}, 0,
                               skipped=True))
            continue
        fn = STEPPERS.get(job["job_type"], _st_generic)
        params = dict(job.get("params") or {})
        try:
            parts = fn(st, job, params)
        except Exception as e:  # noqa: BLE001
            log.warning("league_events: stepper %s failed: %s", job.get("job_type"), e)
            parts = _st_generic(st, job, params)
        for n, part in enumerate(parts):
            out.append(_mk(job, t, status, part, n))
    return out


def _mk(job, t, status, part, n, skipped=False) -> Dict[str, Any]:
    cat = part.get("category") or job_category(job)
    detail = {k: v for k, v in (part.get("detail") or {}).items() if v is not None}
    title = part["title"]
    if job.get("calendar_title") and n == 0:
        title = str(job["calendar_title"]).format_map(_Fmt({**detail, "title": title}))
    public = job_is_public(job)
    if n > 0 and part.get("category") and job.get("calendar_public") is None:
        public = bool(CATEGORIES.get(cat, {}).get("public"))
    minutes = int(CATEGORIES.get(cat, {}).get("minutes", 30))
    return {
        "id": _event_id(job.get("id"), t, n),
        "title": title,
        "category": cat,
        "start": iso(t),
        "end": iso(t + timedelta(minutes=minutes)),
        "status": "skipped" if skipped else status,
        "tentative": bool(part.get("tentative")),
        "public": public,
        "job_id": job.get("id"),
        "job_type": job.get("job_type"),
        "detail": detail,
        "note": job.get("calendar_note") or None,
    }


def past_events(runs: Iterable[Dict[str, Any]], jobs_by_id: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Finished / running job_runs of calendar jobs -> 'done' / 'running' events."""
    out = []
    for r in runs:
        job = jobs_by_id.get(r.get("job_id"))
        if not job:
            continue
        t = parse_dt(r.get("finished_at") or r.get("started_at") or r.get("queued_at"))
        if t is None:
            continue
        s = r.get("summary") or {}
        detail = {k: s[k] for k in ("week", "subweek", "round", "league_year", "current_week") if s.get(k) is not None}
        title = _past_title(job, s)
        ev = _mk(job, t, "done" if r.get("status") == "succeeded" else "running",
                 {"title": title, "detail": detail}, 0)
        ev["id"] = f"r{r['id']}"
        out.append(ev)
    return out


def _past_title(job, s) -> str:
    jt = job.get("job_type")
    w, sw = s.get("week") or s.get("from_week"), s.get("subweek")
    if jt in ("sim_next_subweek", "sim_subweek") and w:
        return f"Week {w} games" + (f" (subweek {sw})" if sw else "")
    if jt == "run_week" and w:
        return f"Week {w} games"
    if jt == "fa_advance_round" and s.get("round"):
        return f"Free agency round {s['round']} processed"
    if jt == "phase_action":
        eff = PHASE_ACTION_EFFECT.get((job.get("params") or {}).get("action"))
        if eff:
            return eff[1]
    if jt == "milestone":
        return str((job.get("params") or {}).get("title") or job.get("name"))
    return job.get("name") or jt


# ---------------------------------------------------------------------------
# DB loading
# ---------------------------------------------------------------------------
def _games_summary(conn, league_year: Optional[int]) -> Dict[Tuple[int, str], Dict[str, int]]:
    from sqlalchemy import text
    if not league_year:
        return {}
    rows = conn.execute(text("""
        SELECT g.season_week AS w, LOWER(g.season_subweek) AS sw, COALESCE(g.game_type, 'regular') AS gt,
               COUNT(*) AS n
        FROM gamelist g JOIN seasons s ON s.id = g.season
        WHERE s.year = :y AND COALESCE(g.game_type, 'regular') NOT IN ('wbc', 'allstar')
        GROUP BY g.season_week, g.season_subweek, g.game_type
    """), {"y": int(league_year)}).mappings().all()
    out: Dict[Tuple[int, str], Dict[str, int]] = {}
    for r in rows:
        if r["w"] is None:
            continue
        key = (int(r["w"]), (r["sw"] or "a"))
        out.setdefault(key, {})
        out[key][r["gt"]] = out[key].get(r["gt"], 0) + int(r["n"])
    return out


def load_state(conn) -> Dict[str, Any]:
    from sqlalchemy import text
    from services.timestamp import get_current_phase
    ts_row = conn.execute(text("SELECT * FROM timestamp_state WHERE id = 1")).mappings().first() or {}
    from services.timestamp import _format_timestamp_for_frontend
    ts = _format_timestamp_for_frontend(dict(ts_row)) if ts_row else {}
    year = ts.get("Season")
    lyid = conn.execute(text("SELECT current_league_year_id FROM league_state LIMIT 1")).scalar()
    ly = None
    if lyid:
        ly = conn.execute(text("SELECT id, league_year, weeks_in_season FROM league_years WHERE id = :i"),
                          {"i": lyid}).mappings().first()
    if ly and not year:
        year = int(ly["league_year"])
    done = [s for s, k in zip(SUBWEEKS, ("GamesARan", "GamesBRan", "GamesCRan", "GamesDRan")) if ts.get(k)]
    st = new_state(
        phase=get_current_phase(ts) if ts else "OFFSEASON",
        league_year=int(year) if year else None,
        week=int(ts.get("Week") or 0),
        subweeks_done=done,
        weeks_in_season=int((ly or {}).get("weeks_in_season") or 52),
        games=_games_summary(conn, year),
        next_games=_games_summary(conn, int(year) + 1 if year else None),
        fa_round=int(ts.get("FreeAgencyRound") or 0),
    )
    if lyid:
        rec = conn.execute(text("SELECT current_week, status FROM recruiting_state WHERE league_year_id = :i"),
                           {"i": lyid}).mappings().first()
        st["recruiting"] = {"week": int(rec["current_week"] or 0) if rec else 0,
                            "total": _recruiting_weeks(conn)}
        ifa = conn.execute(text("SELECT current_week, total_weeks, status FROM ifa_state WHERE league_year_id = :i"),
                           {"i": lyid}).mappings().first()
        if ifa:
            st["ifa"] = {"week": int(ifa["current_week"] or 0), "total": ifa["total_weeks"], "status": ifa["status"]}
        drf = conn.execute(text("SELECT phase, current_round, total_rounds FROM draft_state WHERE league_year_id = :i"),
                           {"i": lyid}).mappings().first()
        if drf:
            st["draft"] = dict(drf)
        try:
            from services import transfer_portal as _portal
            if _portal.is_enabled(conn):
                ps = _portal.get_state(conn, lyid)
                st["transfer_portal"] = {"week": ps["current_week"], "total": ps["total_weeks"],
                                         "status": ps["status"]}
        except Exception:  # noqa: BLE001
            pass
    return st


def _recruiting_weeks(conn) -> int:
    try:
        from services.recruiting import get_recruiting_config
        return int((get_recruiting_config(conn) or {}).get("recruiting_weeks") or 20)
    except Exception:  # noqa: BLE001
        return 20


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
_cache: Dict[Tuple, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()
CACHE_TTL_S = 60


def invalidate(broadcast: bool = True) -> None:
    """Drop cached calendars (job edits, runs, phase changes) and tell clients."""
    with _cache_lock:
        _cache.clear()
    if broadcast:
        try:
            from services.websocket_manager import ws_manager
            ws_manager.broadcast({"type": "calendar_updated", "at": iso(_utcnow())})
        except Exception:  # noqa: BLE001
            pass


def get_calendar(engine, *, start: Optional[datetime] = None, end: Optional[datetime] = None,
                 public_only: bool = True, categories: Optional[Iterable[str]] = None,
                 include_past: bool = True, include_skipped: bool = False,
                 use_cache: bool = True) -> Dict[str, Any]:
    """
    Events between start and end (naive UTC; default 7 days back to 60 ahead).
    public_only drops events whose job is not on the public calendar.
    """
    now = _utcnow()
    start = start or (now - timedelta(days=7))
    end = end or (now + timedelta(days=60))
    if end <= start:
        raise ValueError("end must be after start")
    if (end - start).days > MAX_WINDOW_DAYS:
        raise ValueError(f"window is limited to {MAX_WINDOW_DAYS} days")
    cats = tuple(sorted(set(categories))) if categories else None
    if cats:
        bad = [c for c in cats if c not in CATEGORIES]
        if bad:
            raise ValueError(f"unknown categories: {', '.join(bad)}")
    key = (start.replace(second=0), end.replace(second=0), public_only, cats, include_past, include_skipped)
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and hit[0] > _time.monotonic():
            return hit[1]

    from services.job_scheduler import ensure_schema, list_job_defs, list_runs, DEFAULT_TZ
    ensure_schema(engine)
    jobs = list_job_defs(engine)
    with engine.connect() as conn:
        state = load_state(conn)

    timeline = []
    for j in jobs:
        for t, status in job_fires(j, start, end, now):
            timeline.append((t, status, j))
    events = project(state, timeline, include_skipped=include_skipped)

    if include_past and start < now:
        jobs_by_id = {j["id"]: j for j in jobs}
        runs = [r for r in list_runs(engine, limit=500) if r.get("job_id") in jobs_by_id
                and r.get("status") in ("succeeded", "running")]
        events.extend(e for e in past_events(runs, jobs_by_id) if start <= parse_dt(e["start"]) <= end)

    if public_only:
        events = [e for e in events if e["public"]]
    if cats:
        events = [e for e in events if e["category"] in cats]
    events.sort(key=lambda e: (e["start"], e["id"]))

    payload = {
        "generated_at": iso(now),
        "window": {"start": iso(start), "end": iso(end)},
        "league_timezone": DEFAULT_TZ,
        "now": {"phase": state["phase"], "league_year": state["league_year"], "week": state["week"],
                "subweeks_done": state["subweeks_done"]},
        "categories": {k: {"label": v["label"], "public": v["public"]} for k, v in CATEGORIES.items()
                       if not public_only or v["public"] or any(e["category"] == k for e in events)},
        "events": events,
    }
    if use_cache:
        with _cache_lock:
            _cache[key] = (_time.monotonic() + CACHE_TTL_S, payload)
    return payload


def next_events(engine, *, public_only: bool = True, horizon_days: int = 60) -> Dict[str, Optional[Dict[str, Any]]]:
    """The next upcoming event per category (for 'next FA round in 3h' widgets and services)."""
    now = _utcnow()
    cal = get_calendar(engine, start=now, end=now + timedelta(days=horizon_days),
                       public_only=public_only, include_past=False)
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    for e in cal["events"]:
        if e["status"] in ("scheduled", "planned", "delayed") and e["category"] not in out:
            out[e["category"]] = e
    return out


def next_event(engine, category: Optional[str] = None, job_type: Optional[str] = None,
               public_only: bool = False, horizon_days: int = 60) -> Optional[Dict[str, Any]]:
    """The next event in a category or of a job type, or None. For services."""
    now = _utcnow()
    cal = get_calendar(engine, start=now, end=now + timedelta(days=horizon_days),
                       public_only=public_only, include_past=False)
    for e in cal["events"]:
        if category and e["category"] != category:
            continue
        if job_type and e["job_type"] != job_type:
            continue
        if e["status"] in ("scheduled", "planned", "delayed"):
            return e
    return None


# ---------------------------------------------------------------------------
# iCalendar (RFC 5545)
# ---------------------------------------------------------------------------
def _ics_escape(s: str) -> str:
    return (str(s).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _ics_fold(line: str) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > (75 if not parts else 74):
            parts.append(cur.decode("utf-8"))
            cur = b""
        cur += b
    parts.append(cur.decode("utf-8"))
    return "\r\n ".join(parts)


def _ics_dt(s: str) -> str:
    return parse_dt(s).strftime("%Y%m%dT%H%M%SZ")


def to_ics(cal: Dict[str, Any], *, name: str = "League calendar", domain: str = "simbaseball") -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:-//{domain}//league calendar//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", f"X-WR-CALNAME:{_ics_escape(name)}",
             "X-PUBLISHED-TTL:PT1H", "REFRESH-INTERVAL;VALUE=DURATION:PT1H"]
    stamp = _ics_dt(cal["generated_at"])
    for e in cal["events"]:
        desc = []
        if e.get("note"):
            desc.append(e["note"])
        label = CATEGORIES.get(e["category"], {}).get("label", e["category"])
        desc.append(f"{label}. Status: {e['status']}" + (" (projected)" if e.get("tentative") else ""))
        uid_src = f"{e['job_id']}|{e['start']}|{e['title']}" if not str(e["id"]).startswith("r") else e["id"]
        uid = hashlib.sha1(uid_src.encode("utf-8")).hexdigest()[:20]
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}@{domain}",
            f"DTSTAMP:{stamp}",
            f"DTSTART:{_ics_dt(e['start'])}",
            f"DTEND:{_ics_dt(e['end'])}",
            f"SUMMARY:{_ics_escape(e['title'])}",
            f"DESCRIPTION:{_ics_escape(' '.join(desc))}",
            f"CATEGORIES:{_ics_escape(label)}",
            "STATUS:" + ("TENTATIVE" if e.get("tentative") or e["status"] in ("planned", "delayed") else "CONFIRMED"),
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold(l) for l in lines) + "\r\n"
