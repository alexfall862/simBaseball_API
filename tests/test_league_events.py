"""
Unit tests for the league event calendar projection (services/league_events.py).
Pure functions: hand-built state and fire timelines, no database, no croniter.

Run:  python -m pytest tests/test_league_events.py
"""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.league_events import (  # noqa: E402
    job_category,
    job_fires,
    job_is_public,
    new_state,
    past_events,
    project,
    to_ics,
)

T0 = datetime(2027, 1, 4, 11, 0, 0)  # naive UTC
DAY = timedelta(days=1)


def job(jid, job_type, **kw):
    d = {"id": jid, "name": kw.pop("name", job_type), "job_type": job_type, "params": kw.pop("params", {}),
         "guards": kw.pop("guards", {}), "enabled": True, "schedule_kind": "cron"}
    d.update(kw)
    return d


def season_games(weeks, wis=52):
    return {(w, sw): {"regular" if w <= wis else "playoff": 10} for w in weeks for sw in "abcd"}


def daily(j, n, start=T0, status="scheduled"):
    return [(start + DAY * i, status, j) for i in range(n)]


def titles(evs):
    return [e["title"] for e in evs]


# ── games ─────────────────────────────────────────────────────────────────

def test_daily_subweek_sim_labels_weeks_and_end_of_season():
    st = new_state(phase="REGULAR_SEASON", league_year=2027, week=51, subweeks_done=["a", "b"],
                   weeks_in_season=52, games=season_games(range(1, 53)), postseason_weeks_guess=1)
    sim = job(1, "sim_next_subweek", params={"auto_advance": True})
    evs = project(st, daily(sim, 12))
    t = titles(evs)
    assert t[:3] == ["Week 51 games (subweek c)", "Week 51 games (subweek d)", "Week 52 games (subweek a)"]
    assert "Regular season ends" in t and "Postseason begins" in t
    # week 53 is unscheduled: tentative postseason placeholders, then nothing
    post = [e for e in evs if e["detail"].get("week") == 53 and e["category"] == "postseason"]
    assert post and all(e["tentative"] for e in post)
    assert max(e["detail"]["week"] for e in evs) == 53
    assert evs[0]["start"] == "2027-01-04T11:00:00Z" and evs[0]["status"] == "scheduled"
    assert all(e["public"] for e in evs)


def test_sim_job_skipped_outside_its_phase():
    st = new_state(phase="OFFSEASON", league_year=2027)
    sim = job(1, "sim_next_subweek", guards={"require_phase": ["REGULAR_SEASON"]})
    assert project(st, daily(sim, 3)) == []
    skipped = project(st, daily(sim, 1), include_skipped=True)
    assert skipped[0]["status"] == "skipped" and "OFFSEASON" in skipped[0]["detail"]["reason"]


def test_run_week_one_event_per_week():
    st = new_state(phase="REGULAR_SEASON", league_year=2027, week=1, weeks_in_season=52,
                   games=season_games(range(1, 53)))
    evs = project(st, daily(job(1, "run_week", guards={"require_phase": ["REGULAR_SEASON"]}), 2))
    assert titles(evs) == ["Week 1 games", "Opening day 2027", "Week 2 games"]


# ── offseason chain ───────────────────────────────────────────────────────

def test_planned_phase_change_unlocks_later_rounds():
    st = new_state(phase="OFFSEASON", league_year=2027)
    opener = job(1, "phase_action", schedule_kind="planned", params={"action": "start_free_agency"})
    rounds = job(2, "fa_advance_round", guards={"require_phase": ["FREE_AGENCY"]})
    closer = job(3, "fa_end", schedule_kind="once", guards={"require_phase": ["FREE_AGENCY"]})
    timeline = daily(rounds, 6) + [(T0 + DAY * 2 - timedelta(hours=1), "planned", opener),
                                   (T0 + DAY * 4 + timedelta(hours=1), "scheduled", closer)]
    evs = project(st, timeline)
    assert titles(evs) == ["Free agency opens", "Free agency round 2 processes",
                           "Free agency round 3 processes", "Free agency round 4 processes",
                           "Free agency closes"]
    assert evs[0]["status"] == "planned" and evs[0]["category"] == "free_agency"


def test_end_season_then_new_season_uses_next_years_schedule():
    st = new_state(phase="REGULAR_SEASON", league_year=2026, week=60, games={},
                   next_games=season_games(range(1, 53)))
    timeline = [(T0, "planned", job(1, "end_season")),
                (T0 + DAY, "planned", job(2, "start_new_season")),
                (T0 + DAY * 2, "scheduled", job(3, "sim_next_subweek", guards={"require_phase": ["REGULAR_SEASON"]}))]
    evs = project(st, timeline)
    assert titles(evs) == ["Season 2026 ends: contracts, aging and progression", "Season 2027 begins",
                           "Week 1 games (subweek a)", "Opening day 2027"]


def test_recruiting_stops_at_total():
    st = new_state(phase="RECRUITING", recruiting={"week": 18, "total": 20})
    evs = project(st, daily(job(1, "recruiting_advance_week"), 4))
    assert titles(evs) == ["Recruiting week 19 of 20 processes", "Recruiting week 20 of 20 processes (final week)"]


# ── categories, visibility, titles ────────────────────────────────────────

def test_categories_and_visibility():
    assert job_category(job(1, "books_run_week")) == "finance" and not job_is_public(job(1, "books_run_week"))
    assert job_is_public(job(1, "books_run_week", calendar_public=True))
    assert not job_is_public(job(1, "sim_next_subweek", calendar_public=False))
    assert job_category(job(1, "phase_action", params={"action": "start_draft"})) == "draft"
    assert job_category(job(1, "milestone", params={"category": "free_agency"})) == "free_agency"
    assert job_category(job(1, "sim_next_subweek", calendar_category="special_events")) == "special_events"
    assert job_category(job(1, "nope")) == "admin"


def test_calendar_title_template_and_note():
    st = new_state(phase="REGULAR_SEASON", league_year=2027, week=3, games=season_games(range(1, 10)))
    sim = job(1, "sim_next_subweek", calendar_title="Game day: week {week}{subweek} {unknown}",
              calendar_note="Lineups lock at sim time")
    ev = project(st, daily(sim, 1))[0]
    assert ev["title"] == "Game day: week 3a {unknown}"
    assert ev["note"] == "Lineups lock at sim time"


def test_milestone():
    st = new_state()
    ev = project(st, [(T0, "planned", job(9, "milestone", params={"title": "Trade deadline", "category": "season"}))])[0]
    assert ev["title"] == "Trade deadline" and ev["category"] == "season" and ev["public"]


# ── fire times ────────────────────────────────────────────────────────────

def test_job_fires_kinds():
    now, end = T0, T0 + DAY * 10
    planned = job(1, "milestone", schedule_kind="planned", run_at="2027-01-06T12:00:00Z")
    assert job_fires(planned, now - DAY, end, now) == [(datetime(2027, 1, 6, 12), "planned")]
    late = dict(planned, run_at="2027-01-02T12:00:00Z")
    assert job_fires(late, now - DAY, end, now) == [(now, "delayed")]
    ran = dict(late, last_run_at="2027-01-02T13:00:00Z", last_status="succeeded")
    assert job_fires(ran, now - DAY, end, now) == []
    assert job_fires(dict(planned, enabled=False), now, end, now) == []
    iv = job(2, "fa_advance_round", schedule_kind="interval", interval_s=86400, next_run_at="2027-01-01T06:00:00Z")
    fires = job_fires(iv, now, now + DAY * 3, now)
    assert [t for t, _ in fires] == [datetime(2027, 1, 5, 6), datetime(2027, 1, 6, 6), datetime(2027, 1, 7, 6)]
    once = job(3, "fa_end", schedule_kind="once", next_run_at="2027-01-05T00:00:00Z")
    assert job_fires(once, now, end, now) == [(datetime(2027, 1, 5), "scheduled")]
    assert job_fires(job(4, "fa_end", schedule_kind="manual"), now, end, now) == []


def test_past_events_from_runs():
    sim = job(1, "sim_next_subweek")
    runs = [{"id": 7, "job_id": 1, "status": "succeeded", "finished_at": "2027-01-01T11:05:00Z",
             "summary": {"week": 4, "subweek": "c"}}]
    ev = past_events(runs, {1: sim})[0]
    assert ev["title"] == "Week 4 games (subweek c)" and ev["status"] == "done" and ev["id"] == "r7"


# ── iCalendar ─────────────────────────────────────────────────────────────

def test_ics():
    st = new_state(phase="REGULAR_SEASON", league_year=2027, week=3, games=season_games(range(1, 10)))
    sim = job(1, "sim_next_subweek", calendar_note="Long note, with commas; and semicolons " * 4)
    cal = {"generated_at": "2027-01-04T10:00:00Z", "events": project(st, daily(sim, 2))}
    out = to_ics(cal, name="Test")
    assert out.startswith("BEGIN:VCALENDAR\r\n") and out.endswith("END:VCALENDAR\r\n")
    assert out.count("BEGIN:VEVENT") == 2
    assert "DTSTART:20270104T110000Z" in out
    assert "\\, with commas\\;" in out.replace("\r\n ", "")
    assert all(len(line.encode()) <= 75 for line in out.split("\r\n"))
    with pytest.raises(KeyError):
        to_ics({"events": []})
