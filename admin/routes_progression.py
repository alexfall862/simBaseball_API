# admin/routes_progression.py — offseason progression report and roster explorer.
"""
All read-only, admin session. Data: services/progression_report.py (the
end-season snapshot pair for one league year, cached per worker).

Common query params (filters): league_year_id (required), basis=season|current
(which org/level the org, org-kind and level filters and groupings read).
Set filters take comma lists and match any value: level, org_id, org_kind
(pro|college|amateur|none), ptype (Pitcher|Position), pos, pot (grades), tag
(any of). Also q (name or id), retired (0|1), and ranges age_min/max,
delta_min/max, z_min/max, raw_min/max, dovr_min/max. Filters combine with AND.

GET /admin/progression-report/summary   + group_by=level|org_kind|org|age|age_band|ptype|pos|pot|tag
     {overall, histogram, attributes, groups?, matched, tag_rules, stages, ...}
GET /admin/progression-report/movers    + n, by=delta|z|dovr_delta
     {gainers, losers, attr_gains, attr_losses}
GET /admin/progression-report/players   + sort, dir, limit (≤2000), offset, format=csv
GET /admin/progression-report/player/<id>
GET /admin/progression-report/orgs      + basis  -> {orgs:[{id, abbrev, kind}], org_kinds}
"""

from flask import Response, request

from admin import admin_bp, _prog_call, _require_admin


def _params():
    return {k: v for k, v in request.args.items()}


def _lyid():
    lyid = request.args.get("league_year_id", type=int)
    if not lyid:
        raise ValueError("league_year_id is required")
    return lyid


@admin_bp.get("/progression-report/summary")
def admin_progression_report_summary():
    from services.progression_report import report_summary
    return _prog_call(lambda conn: report_summary(conn, _lyid(), _params()))


@admin_bp.get("/progression-report/movers")
def admin_progression_report_movers():
    from services.progression_report import report_movers
    return _prog_call(lambda conn: report_movers(conn, _lyid(), _params()))


@admin_bp.get("/progression-report/players")
def admin_progression_report_players():
    from services.progression_report import report_players, report_players_csv
    if request.args.get("format") == "csv":
        guard = _require_admin()
        if guard:
            return guard
        from db import get_engine
        try:
            with get_engine().connect() as conn:
                body = report_players_csv(conn, _lyid(), _params())
        except ValueError as e:
            return Response(str(e), status=400, mimetype="text/plain")
        return Response(body, mimetype="text/csv", headers={
            "Content-Disposition": f"attachment; filename=progression_{request.args.get('league_year_id')}.csv"})
    return _prog_call(lambda conn: report_players(conn, _lyid(), _params()))


@admin_bp.get("/progression-report/player/<int:player_id>")
def admin_progression_report_player(player_id: int):
    from services.progression_report import report_player
    return _prog_call(lambda conn: report_player(conn, _lyid(), player_id))


@admin_bp.get("/progression-report/orgs")
def admin_progression_report_orgs():
    from services.progression_report import report_orgs
    return _prog_call(lambda conn: report_orgs(conn, _lyid(), request.args.get("basis") or "season"))
