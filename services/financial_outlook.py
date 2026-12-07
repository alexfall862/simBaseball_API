# services/financial_outlook.py
"""
A club's financial outlook: cash now, and for this season and the next few,
what is expected to come in, what is committed to go out, what contract
renewals are likely to cost, and where cash should stand at each year's end.

It is a projection, built from the league's own rules:

  * Revenue. Media money is ``league_years.media_total`` x the club's media
    share. Performance money is ``league_years.performance_budget`` x the
    club's share of wins over the last three seasons (financials/books.py).
    A season whose league year exists uses its real budgets; later seasons
    grow the last known budgets by the configured inflation range. Playoff
    money is never projected.
  * Payroll. Committed salary is every remaining contract year, as the
    payroll projection has it (services/contract_ops.get_payroll_projection),
    with retained salary. After a contract's last year, the player is carried
    forward by the End Season rules (contract_ops.process_end_of_season):
    below MLB he renews at the minor salary; at MLB he renews at the pre-arb
    salary with fewer than 3 service years, at an arbitration salary with 3
    to 5, and leaves as a free agent with 6 or more. A player is assumed to
    stay at his present level and, at MLB, to earn a service year a season.
  * Interest. The league pays or charges ``interest_rate`` on the year-end
    balance.

``build_outlook`` is pure and tested; ``get_financial_outlook`` loads its
inputs. Nothing here writes.
"""

import logging
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import text

log = logging.getLogger(__name__)

MLB_LEVEL = 9
ARB_THRESHOLD = 3
FA_THRESHOLD = 6
DEFAULT_YEARS = 5
MAX_YEARS = 8
ACTIVE_ROSTER = 26


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def renewal_kind(level: int, service_years: int) -> str:
    """What End Season does with an expiring contract, by the player's level
    and service years once that season's year has been credited."""
    if level < MLB_LEVEL:
        return "minor_renewal"
    if service_years < ARB_THRESHOLD:
        return "pre_arb"
    if service_years < FA_THRESHOLD:
        return "arbitration"
    return "free_agent"


def project_player(player: Dict[str, Any], seasons: List[int], current_year: int,
                   minor_salary: float, pre_arb_salary: float,
                   arb_salary: Callable[[int, int], Optional[float]]) -> Dict[str, Any]:
    """One player's cost to the club in each season.

    ``player`` has ``player_id``, ``level``, ``service_years`` and ``schedule``
    ({league_year: what the club owes under contract}). Seasons under contract
    are ``committed``. After his last contract year he is renewed season by
    season until the rules make him a free agent.
    """
    schedule = {int(year): float(owes) for year, owes in player["schedule"].items()}
    last_committed = max(schedule) if schedule else current_year - 1
    level = int(player["level"])
    service_now = int(player["service_years"])

    # The last season he is the club's: an MLB player leaves at the first End
    # Season that finds him out of contract with six service years, whether
    # or not that falls inside the seasons asked for. A minor leaguer renews
    # indefinitely.
    free_agent_after = None
    if level == MLB_LEVEL:
        first_year_gone = max(last_committed + 1,
                              current_year + FA_THRESHOLD - service_now)
        free_agent_after = first_year_gone - 1

    rows = []
    for year in seasons:
        if year in schedule:
            rows.append({"league_year": year, "kind": "committed", "amount": schedule[year]})
            continue
        if year < last_committed:
            # A gap inside his contract years: nothing is owed that season.
            continue
        if free_agent_after is not None and year > free_agent_after:
            continue
        # Service years he will have when the season before this one ends.
        service = service_now + (year - current_year if level == MLB_LEVEL else 0)
        kind = renewal_kind(level, service)
        if kind == "minor_renewal":
            amount: Optional[float] = minor_salary
        elif kind == "pre_arb":
            amount = pre_arb_salary
        else:
            amount = arb_salary(int(player["player_id"]), service - ARB_THRESHOLD + 1)
        rows.append({"league_year": year, "kind": kind, "amount": amount,
                     **({"arb_year": service - ARB_THRESHOLD + 1} if kind == "arbitration" else {})})
    return {"seasons": rows, "free_agent_after": free_agent_after}


def _grow(value: float, rate: float, steps: int) -> float:
    return value * (1.0 + rate) ** steps


def project_budgets(known: Dict[int, Dict[str, float]], seasons: List[int],
                    inflation: Dict[str, float]) -> Dict[int, Dict[str, Any]]:
    """The league's media and performance budgets per season. A year the
    league has already created is exact; later years grow the last known one
    by the inflation range (low, expected, high)."""
    last_year = max(known)
    out: Dict[int, Dict[str, Any]] = {}
    for year in seasons:
        if year in known:
            exact = known[year]
            out[year] = {"exact": True, **{
                key: {"low": exact[key], "expected": exact[key], "high": exact[key]}
                for key in ("media_total", "performance_budget")}}
            continue
        steps = year - last_year
        base = known[last_year]
        out[year] = {"exact": False, **{
            key: {"low": _grow(base[key], inflation["min"], steps),
                  "expected": _grow(base[key], inflation["mean"], steps),
                  "high": _grow(base[key], inflation["max"], steps)}
            for key in ("media_total", "performance_budget")}}
    return out


def build_outlook(inputs: Dict[str, Any]) -> Dict[str, Any]:
    """The outlook from loaded inputs. See ``get_financial_outlook`` for what
    each input is."""
    current_year = int(inputs["current_year"])
    seasons = list(inputs["seasons"])
    progress = inputs["progress"]
    weeks_total = max(1, int(progress["weeks_total"]))
    remaining_share = max(0.0, (weeks_total - int(progress["weeks_posted"])) / weeks_total)

    budgets = project_budgets(inputs["budgets"], seasons, inputs["inflation"])
    media_share = float(inputs["media_share"])
    win_share = float(inputs["win_share"])

    players = []
    for player in inputs["players"]:
        projected = project_player(player, seasons, current_year,
                                   inputs["minor_salary"], inputs["pre_arb_salary"],
                                   inputs["arb_salary"])
        players.append({**{k: player[k] for k in (
            "player_id", "player_name", "ptype", "age", "level", "service_years", "phase")},
            **projected})

    retained = {int(year): float(amount) for year, amount in inputs["retained"].items()}
    cash = float(inputs["cash_now"])
    rows = []
    for year in seasons:
        this_season = year == current_year
        share = remaining_share if this_season else 1.0

        payroll = {"committed_mlb": 0.0, "committed_minors": 0.0, "retained": retained.get(year, 0.0),
                   "minor_renewals": 0.0, "pre_arb": 0.0, "arbitration": 0.0}
        unpriced = 0
        mlb_players = 0
        for player in players:
            for row in player["seasons"]:
                if row["league_year"] != year:
                    continue
                if player["level"] == MLB_LEVEL:
                    mlb_players += 1
                if row["amount"] is None:
                    unpriced += 1
                    continue
                if row["kind"] == "committed":
                    key = "committed_mlb" if player["level"] == MLB_LEVEL else "committed_minors"
                elif row["kind"] == "minor_renewal":
                    key = "minor_renewals"
                else:
                    key = row["kind"]
                payroll[key] += row["amount"]
        payroll_total = sum(payroll.values())
        leaving = [{"player_id": p["player_id"], "player_name": p["player_name"]}
                   for p in players if p["free_agent_after"] == year]

        budget = budgets[year]
        media = {k: v * media_share for k, v in budget["media_total"].items()}
        performance = {k: v * win_share for k, v in budget["performance_budget"].items()}
        media_due = 0.0 if (this_season and progress["media_posted"]) else media["expected"]

        # What is still to come this season; the whole year for later ones.
        revenue_ahead = media_due + performance["expected"] * share
        payroll_ahead = payroll_total * share
        before_interest = cash + revenue_ahead - payroll_ahead
        interest = 0.0 if (this_season and progress["interest_posted"]) \
            else before_interest * float(inputs["interest_rate"])
        year_end = before_interest + interest

        rows.append({
            "league_year": year,
            "is_current": this_season,
            "budgets_exact": budget["exact"],
            "starting_cash": round(cash, 2),
            "revenue": {
                "media": {k: round(v, 2) for k, v in media.items()},
                "performance": {k: round(v, 2) for k, v in performance.items()},
                "expected": round(media["expected"] + performance["expected"], 2),
                # Still to be received this season (equal to expected for later ones).
                "ahead": round(revenue_ahead, 2),
            },
            "payroll": {
                **{k: round(v, 2) for k, v in payroll.items()},
                "committed": round(payroll["committed_mlb"] + payroll["committed_minors"]
                                   + payroll["retained"], 2),
                "estimated": round(payroll["minor_renewals"] + payroll["pre_arb"]
                                   + payroll["arbitration"], 2),
                "total": round(payroll_total, 2),
                "ahead": round(payroll_ahead, 2),
                # Arbitration cases with no estimate (no WAR on record) are not in the totals.
                "unpriced_players": unpriced,
            },
            "mlb_players_accounted_for": mlb_players,
            "open_mlb_spots": max(0, ACTIVE_ROSTER - mlb_players),
            "becoming_free_agents": leaving,
            "operating_result": round(revenue_ahead - payroll_ahead, 2),
            "interest": round(interest, 2),
            "projected_year_end_cash": round(year_end, 2),
        })
        cash = year_end

    return {
        "current_league_year": current_year,
        "cash": {"now": round(float(inputs["cash_now"]), 2),
                 "held_by_offers": round(float(inputs["held"]), 2),
                 "free": round(float(inputs["cash_now"]) - float(inputs["held"]), 2)},
        "season_progress": {**progress, "weeks_remaining": weeks_total - int(progress["weeks_posted"])},
        "parameters": {
            "media_share": media_share,
            "win_share": win_share,
            "win_share_seasons": inputs.get("win_share_seasons", []),
            "interest_rate": float(inputs["interest_rate"]),
            "inflation": inputs["inflation"],
            "minor_salary": inputs["minor_salary"],
            "pre_arb_salary": inputs["pre_arb_salary"],
            "arbitration_threshold": ARB_THRESHOLD,
            "free_agency_threshold": FA_THRESHOLD,
        },
        "seasons": rows,
        "players": players,
        "history": inputs.get("history", []),
        "assumptions": [
            "Each player stays at his present level; a player at MLB earns one service year a season.",
            "A contract's remaining years are exact. After its last year a minor leaguer renews at the "
            "minor salary and an MLB player at the pre-arbitration salary, at an arbitration estimate, "
            "or leaves as a free agent, by his service years.",
            "Arbitration estimates use the player's performance to date and today's market rate.",
            "Free agents who leave are not replaced: open roster spots cost nothing here.",
            "Performance money assumes the club keeps its present share of league wins.",
            "Playoff money, new signings, bonuses, buyouts, trades and scouting purchases are not projected.",
        ],
    }


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _f(value: Any) -> float:
    return float(value) if value is not None else 0.0


def _books_interest_rate(configured: float) -> float:
    try:
        from financials.books import INTEREST_RATE
        return float(INTEREST_RATE)
    except Exception:  # noqa: BLE001
        return configured


def get_financial_outlook(conn, org_id: int, years: int = DEFAULT_YEARS) -> Dict[str, Any]:
    """Load a club's outlook for the current season and ``years - 1`` after it."""
    from services.contract_ops import (
        MINOR_SALARY, PRE_ARB_SALARY, _determine_phase, get_payroll_projection,
    )
    from services.transactions import _get_signing_budget

    years = max(1, min(MAX_YEARS, int(years)))
    projection = get_payroll_projection(conn, org_id)
    current_year = int(projection["current_league_year"])
    seasons = [current_year + i for i in range(years)]

    league_years = {int(r["league_year"]): dict(r) for r in conn.execute(text("""
        SELECT id, league_year, performance_budget, media_total, weeks_in_season
        FROM league_years
    """)).mappings().all()}
    if current_year not in league_years:
        raise ValueError(f"league year {current_year} has not been created")
    current = league_years[current_year]
    current_lyid = int(current["id"])
    budgets = {year: {"media_total": _f(row["media_total"]),
                      "performance_budget": _f(row["performance_budget"])}
               for year, row in league_years.items() if year >= current_year}

    config = conn.execute(text("""
        SELECT inflation_min, inflation_max, inflation_mean, interest_rate FROM financial_config LIMIT 1
    """)).mappings().first()
    if not config:
        raise ValueError("financial_config is empty")
    inflation = {"min": _f(config["inflation_min"]), "mean": _f(config["inflation_mean"]),
                 "max": _f(config["inflation_max"])}

    share_row = conn.execute(text("""
        SELECT media_share FROM org_media_shares
        WHERE org_id = :org AND media_share IS NOT NULL
        ORDER BY league_year_id DESC LIMIT 1
    """), {"org": org_id}).first()
    media_share = _f(share_row[0]) if share_row else 0.0

    # The club's share of every organisation's wins over the last three
    # seasons that have a record, as the weekly books use.
    win_years = [int(r[0]) for r in conn.execute(text("""
        SELECT DISTINCT ly.league_year FROM team_weekly_record w
        JOIN league_years ly ON ly.id = w.league_year_id
        WHERE ly.league_year <= :year ORDER BY ly.league_year DESC LIMIT 3
    """), {"year": current_year}).all()]
    win_share = 0.0
    if win_years:
        wins = conn.execute(text("""
            SELECT COALESCE(SUM(CASE WHEN w.org_id = :org THEN w.wins ELSE 0 END), 0),
                   COALESCE(SUM(w.wins), 0)
            FROM team_weekly_record w
            JOIN league_years ly ON ly.id = w.league_year_id
            WHERE ly.league_year >= :first AND ly.league_year <= :last
        """), {"org": org_id, "first": min(win_years), "last": max(win_years)}).first()
        win_share = _f(wins[0]) / _f(wins[1]) if wins and _f(wins[1]) > 0 else 0.0

    posted = conn.execute(text("""
        SELECT COUNT(DISTINCT CASE WHEN entry_type = 'salary' THEN game_week_id END),
               COALESCE(SUM(entry_type = 'media'), 0),
               COALESCE(SUM(entry_type IN ('interest_income', 'interest_expense')), 0)
        FROM org_ledger_entries WHERE org_id = :org AND league_year_id = :ly
    """), {"org": org_id, "ly": current_lyid}).first()
    progress = {
        "weeks_total": int(current["weeks_in_season"] or 52),
        "weeks_posted": int(posted[0] or 0),
        "media_posted": bool(posted[1]),
        "interest_posted": bool(posted[2]),
    }

    history = [{"league_year": int(r["league_year"]), "entry_type": r["entry_type"],
                "total": _f(r["total"]), "entries": int(r["entries"])}
               for r in conn.execute(text("""
        SELECT ly.league_year, l.entry_type, SUM(l.amount) AS total, COUNT(*) AS entries
        FROM org_ledger_entries l JOIN league_years ly ON ly.id = l.league_year_id
        WHERE l.org_id = :org
        GROUP BY ly.league_year, l.entry_type
        ORDER BY ly.league_year, l.entry_type
    """), {"org": org_id}).mappings().all()]

    # One row per player: a pending extension is a second contract, and its
    # years follow the present one's.
    by_player: Dict[int, Dict[str, Any]] = {}
    for row in projection["players"]:
        pid = int(row["player_id"])
        player = by_player.setdefault(pid, {
            "player_id": pid, "player_name": row["player_name"], "ptype": row["position"],
            "age": row["age"], "level": int(row["current_level"]),
            "service_years": int(row["mlb_service_years"] or 0), "schedule": {},
        })
        for entry in row["salary_schedule"]:
            year = int(entry["league_year"])
            player["schedule"][year] = player["schedule"].get(year, 0.0) + _f(entry["team_owes"])
    for player in by_player.values():
        player["phase"] = _determine_phase(player["level"], player["service_years"])

    retained: Dict[int, float] = {}
    for row in projection["dead_money"]:
        for entry in row["remaining"]:
            year = int(entry["league_year"])
            retained[year] = retained.get(year, 0.0) + _f(entry["team_owes"])

    arb_cache: Dict[tuple, Optional[float]] = {}

    def arb_salary(player_id: int, arb_year: int) -> Optional[float]:
        key = (player_id, arb_year)
        if key not in arb_cache:
            try:
                from services.player_demands import compute_arb_salary
                arb_cache[key] = float(compute_arb_salary(conn, player_id, current_lyid, arb_year))
            except Exception as e:  # noqa: BLE001
                # No WAR on record, or no market rate yet: the case is listed
                # as unpriced instead of guessed.
                log.warning("financial outlook: no arbitration estimate for player %d: %s",
                            player_id, e)
                arb_cache[key] = None
        return arb_cache[key]

    held = Decimal("0")
    try:
        from services.fa_auction import _fa_settings, reserved_commitments
        held = reserved_commitments(conn, org_id,
                                    include_salary=_fa_settings(conn)["include_salary"])
    except Exception as e:  # noqa: BLE001
        log.warning("financial outlook: held offers unavailable for org %d: %s", org_id, e)

    outlook = build_outlook({
        "current_year": current_year,
        "seasons": seasons,
        "cash_now": _f(_get_signing_budget(conn, org_id, current_lyid)),
        "held": _f(held),
        "progress": progress,
        "budgets": budgets,
        "inflation": inflation,
        "media_share": media_share,
        "win_share": win_share,
        "win_share_seasons": sorted(win_years),
        # The books charge their own constant, not the configured rate.
        "interest_rate": _books_interest_rate(_f(config["interest_rate"])),
        "minor_salary": float(MINOR_SALARY),
        "pre_arb_salary": float(PRE_ARB_SALARY),
        "arb_salary": arb_salary,
        "players": list(by_player.values()),
        "retained": retained,
        "history": history,
    })
    outlook["org_id"] = int(org_id)
    return outlook
