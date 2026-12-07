# Financial outlook

`GET /api/v1/orgs/<abbrev>/financial_outlook?years=5` (1 to 8 seasons,
default 5). Read-only. Code: `services/financial_outlook.py`.

A club's cash now, and a projection for this season and the ones after it:
what should come in, what is committed to go out, what contract renewals are
likely to cost, and where cash should stand at each year's end.

## What is exact and what is estimated

| Figure | Source |
|---|---|
| Cash now | The signing budget: seed cash plus every ledger entry, less bonuses not yet posted |
| Held by offers | What the club's active free agency offers reserve |
| Committed salary | Every remaining contract year, with retained salary (the payroll projection) |
| Media money | `league_years.media_total` x the club's media share. Exact for a year the league has created; later years grow the last budget by the inflation range (`low` / `expected` / `high`) |
| Performance money | `league_years.performance_budget` x the club's share of all wins over the last three seasons with a record. An estimate: it assumes the club keeps that share |
| Minor and pre-arbitration renewals | Exact amounts ($40K, $800K), but which players get them is a projection |
| Arbitration | `compute_arb_salary` with today's WAR and market rate, at 40 / 60 / 80% for arbitration years 1 / 2 / 3. A player with no estimate is counted in `unpriced_players` and left out of the totals |
| Interest | The books' rate on the projected year-end balance |

Not projected: playoff money, new signings, bonuses, buyouts, trades, scouting
purchases, and the cost of replacing players who leave.

## How a player is carried forward

A player is assumed to stay at his present level, and at MLB to earn one
service year a season. After his last contract year the End Season rules apply
each year:

- below MLB: renews at the minor salary, whatever his service time;
- MLB, under 3 service years: renews at the pre-arbitration salary;
- MLB, 3 to 5: an arbitration salary (`arb_year` 1 to 3);
- MLB, 6 or more: he becomes a free agent. `free_agent_after` is the last
  season he is the club's, and is given even when it falls after the seasons
  asked for.

A pending extension is a second contract; the player's contracts are merged
into one schedule, so he appears once.

## Response

```json
{
  "org": {"id": 1, "abbrev": "NYM"}, "org_id": 1, "current_league_year": 2027,
  "cash": {"now": 136122173.45, "held_by_offers": 0.0, "free": 136122173.45},
  "season_progress": {"weeks_total": 52, "weeks_posted": 0, "weeks_remaining": 52,
                      "media_posted": false, "interest_posted": false},
  "parameters": {"media_share": 0.078, "win_share": 0.0377, "win_share_seasons": [2026],
                 "interest_rate": 0.05, "inflation": {"min": 0.02, "mean": 0.035, "max": 0.05},
                 "minor_salary": 40000.0, "pre_arb_salary": 800000.0,
                 "arbitration_threshold": 3, "free_agency_threshold": 6},
  "seasons": [{
    "league_year": 2027, "is_current": true, "budgets_exact": true,
    "starting_cash": 136122173.45,
    "revenue": {"media": {"low": 0, "expected": 0, "high": 0},
                "performance": {"low": 0, "expected": 0, "high": 0},
                "expected": 0, "ahead": 0},
    "payroll": {"committed_mlb": 0, "committed_minors": 0, "retained": 0,
                "minor_renewals": 0, "pre_arb": 0, "arbitration": 0,
                "committed": 0, "estimated": 0, "total": 0, "ahead": 0,
                "unpriced_players": 0},
    "mlb_players_accounted_for": 26, "open_mlb_spots": 0,
    "becoming_free_agents": [{"player_id": 49138, "player_name": "Adrian Adams"}],
    "operating_result": 0, "interest": 0, "projected_year_end_cash": 0
  }],
  "players": [{
    "player_id": 49138, "player_name": "Adrian Adams", "ptype": "Position", "age": 30,
    "level": 9, "service_years": 7, "phase": "fa_eligible", "free_agent_after": 2027,
    "seasons": [{"league_year": 2027, "kind": "committed", "amount": 1503716.0}]
  }],
  "history": [{"league_year": 2026, "entry_type": "media", "total": 191880000.0, "entries": 1}],
  "assumptions": ["..."]
}
```

- For the current season, `revenue.ahead` and `payroll.ahead` are what is
  still to come: the share of weeks not yet posted, and media money only if it
  has not been paid. `expected` and `total` are the whole season. For later
  seasons the two are equal.
- `becoming_free_agents` lists players whose last season with the club is
  that one. `open_mlb_spots` is 26 less the MLB players still accounted for.
- A player's `seasons[].kind` is `committed`, `minor_renewal`, `pre_arb` or
  `arbitration`; `amount` is null for an arbitration case with no estimate.
- `history` is the club's ledger totalled by league year and entry type, for
  showing last season's actuals beside the projection.

## Related change: `financial_summary`

`GET /orgs/<abbrev>/financial_summary` now returns `other_year_events` (playoff
gate and media money, scouting purchases, cash in trades) and counts them in
`ending_balance_before_interest` and `ending_balance`. They were in the
revenue and expense totals but missing from the balances, so the ending
balance of any club with one of them was wrong. `weeks[].cumulative_balance`
still excludes them, because they have no week.
