# calendar_feed/__init__.py
"""
Public league calendar (read-only, no auth, like the other /api/v1 GETs).

GET /api/v1/calendar
    ?from=2026-12-01T00:00:00Z&to=2027-02-01   (ISO; default 7 days back .. 60 ahead; max 400 days)
    &categories=games,free_agency               (default: every public category)
    &include_past=0                             (default 1: finished runs in the window as 'done')
GET /api/v1/calendar/next      next upcoming event per category
GET /api/v1/calendar.ics       iCalendar feed (subscribe in Google / Apple / Outlook);
                               ?categories=... ; window 30 days back .. 180 ahead

Times are UTC (ISO 8601 with Z); the client renders them in the user's zone.
Clients on the websocket get {"type": "calendar_updated"} when the schedule
changes and should refetch. See docs/LEAGUE_CALENDAR.md.
"""

from datetime import timedelta

from flask import Blueprint, Response, jsonify, request

calendar_feed_bp = Blueprint("calendar_feed", __name__)


def _engine():
    from db import get_engine
    return get_engine()


def _categories():
    raw = (request.args.get("categories") or "").strip()
    return [c.strip() for c in raw.split(",") if c.strip()] or None


@calendar_feed_bp.get("/calendar")
def api_calendar():
    from services.league_events import get_calendar, parse_dt
    try:
        start = parse_dt(request.args.get("from"))
        end = parse_dt(request.args.get("to"))
        data = get_calendar(_engine(), start=start, end=end, public_only=True,
                            categories=_categories(),
                            include_past=request.args.get("include_past", "1") not in ("0", "false"))
    except ValueError as e:
        return jsonify(error="bad_request", message=str(e)), 400
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp


@calendar_feed_bp.get("/calendar/next")
def api_calendar_next():
    from services.league_events import next_events
    data = next_events(_engine(), public_only=True)
    resp = jsonify(next=data)
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp


@calendar_feed_bp.get("/calendar.ics")
def api_calendar_ics():
    from services.league_events import get_calendar, to_ics, _utcnow
    now = _utcnow()
    try:
        cal = get_calendar(_engine(), start=now - timedelta(days=30), end=now + timedelta(days=180),
                           public_only=True, categories=_categories())
    except ValueError as e:
        return jsonify(error="bad_request", message=str(e)), 400
    body = to_ics(cal, name=request.args.get("name") or "League calendar")
    return Response(body, mimetype="text/calendar", headers={
        "Content-Disposition": 'inline; filename="league-calendar.ics"',
        "Cache-Control": "public, max-age=300",
    })
