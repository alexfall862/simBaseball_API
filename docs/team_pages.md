# Organization pages and staff history

One page per organization. For an MLB organization the MLB club stands for the
whole organization, and its affiliates are listed briefly. For a college
program it is the college club.

Code: `services/team_history.py` (the page), `services/staff_history.py` (who
ran the organization), routes in `teams/__init__.py` and `admin/__init__.py`,
tests in `tests/test_team_history.py`.

## Deploying

1. Run `migrations/season2_staff_history.sql`. It is idempotent: it creates
   `org_staff_terms` if missing. Until it runs, the page shows today's seats only
   (`staff.recorded: false`) and recording does nothing.
2. In the admin panel, open **Data → Staff History**, choose **Backfill a
   season…**, pick 2026, look at the dry run and press Backfill. That copies
   today's seats into 2026 as `backfill` terms. Correct any you know were held
   by someone else (Edit), or add the earlier holder for part of the season.
3. Press **Record seats now** once to start the current season's terms. From
   then on they are recorded by themselves.

## How staff terms are recorded

A term is one person in one seat for part of one season:
`(org_id, league_year_id, role, username, first_week, last_week, source, note)`.
Roles are `owner`, `gm`, `manager`, `scout` for MLB and `coach` for college.
An empty seat, `AI` and `CPU` are not people and are never recorded.

Recording reads the seats on `organizations` and, for each filled seat, either
moves the latest term's `last_week` up to now (same person) or opens a new term
(a new person). It runs:

- every week, when the week advances (`services/timestamp.advance_week`);
- when an admin sets or moves a seat (`admin/routes_assignments._write_seat`);
- when a request to join an organization is approved (MLB and college).

A failure to record is logged and never stops the week or the assignment.

`source` says where a term came from: `recorded` (above), `backfill` (copied
from the seats when a past season was filled) or `admin` (added or changed by
hand). Editing a term makes it `admin`.

## Public routes

All are GETs and need a signed-in user like every other route.

### `GET /api/v1/team-pages/<org_id>`

```json
{
  "org_id": 1, "org_abbrev": "NYM", "league": "mlb",
  "team": { "id": 1, "team_abbrev": "NYM", "team_city": "New York", "team_name": "...",
            "team_nickname": "...", "team_level": 9, "conference": "NL", "division": "East",
            "color_one": "#...", "color_two": "#...", "color_three": "#...",
            "ballpark_name": "...", "ballpark_attendance": 41922 },
  "affiliates": [ { "...same shape as team, plus...": "", "season": "the level's latest season row, or null" } ],
  "staff": {
    "current": { "owner": "alex", "gm": null, "manager": null, "scout": null },
    "history": [ { "id": 3, "league_year_id": 4, "league_year": 2027, "role": "owner",
                   "role_label": "Owner", "username": "alex", "first_week": 1, "last_week": 9,
                   "source": "recorded", "note": null, "updated_by": null } ],
    "recorded": true,
    "labels": { "owner": "Owner", "gm": "General manager", "manager": "Manager",
                "scout": "Scouting director", "coach": "Head coach" }
  },
  "payroll": 182000000.0,
  "seasons": [ { "league_year_id": 1, "year": 2026, "wins": 91, "losses": 71, "pct": 0.562,
                 "runs_for": 760, "runs_against": 690, "run_diff": 70, "group": "NL East",
                 "finish": { "place": 2, "of": 5, "games_back": 4.0 },
                 "postseason": { "rounds": [ { "round": "WC", "label": "Wild Card",
                                               "opponent_id": 14, "wins": 2, "losses": 1,
                                               "won": true } ],
                                 "result": "Lost in Division Series", "champion": false } } ],
  "titles": [ { "year": 2026, "league_year_id": 1, "title": "World Series champions" } ],
  "awards": [ { "player_id": 100, "name": "...", "league_year_id": 1, "year": 2026,
                "award_code": "mvp", "award_name": "Most Valuable Player", "category": "major",
                "position": null, "team_id": 1 } ],
  "leaders": {
    "batting":  [ { "key": "hr", "label": "Home runs",
                    "rows": [ { "player_id": 100, "name": "...", "value": 30, "games": 150 } ] } ],
    "pitching": [ { "key": "era", "label": "ERA (150 innings)",
                    "rows": [ { "player_id": 101, "name": "...", "value": "2.50", "games": 30 } ] } ]
  },
  "draft_classes": [ { "league_year_id": 4, "year": 2027,
                       "picks": [ { "round": 1, "pick_in_round": 3, "overall_pick": 3,
                                    "player_id": 102, "name": "...", "ptype": "Position",
                                    "acquired": false } ] } ]
}
```

- `seasons`: regular-season games only, newest first. MLB places a club in its
  division, college in its conference, a minor league club in its level.
- `leaders`: totals over every season with the main club, top five. Batting:
  HR, H, RBI, SB, AVG (300 at bats). Pitching: W, SO, SV, ERA (150 innings).
  Counting values are numbers; AVG and ERA are text (".300", "2.50").
- `payroll`: this year's salaries times the organization's share; `null` for college.
- `draft_classes`: picks the organization made, `acquired` when the pick came
  from another organization. Empty for college.
- No ratings appear anywhere on the page.

### `GET /api/v1/team-pages/<org_id>/activity?league_year_id=`

```json
{
  "org_id": 1, "since": "2027-05-03T12:00:00",
  "internal_moves": [ { "id": 81, "kind": "promote", "player_id": 100, "name": "...",
                        "ptype": "Position", "from_level": 8, "to_level": 9, "level": null,
                        "executed_at": "2027-05-08 14:02:11", "executed_by": "alex" } ],
  "mlb_trades": [ { "id": 77, "partner_org_id": 2, "partner_abbrev": "PHI",
                    "executed_at": "...",
                    "received": [ { "player_id": 100, "name": "...", "ptype": "Position" } ],
                    "sent": [ { "player_id": 101, "name": "...", "ptype": "Pitcher" } ] } ]
}
```

- `internal_moves`: promotions, demotions and injured-list moves from the last
  seven days. `kind` is `promote`, `demote`, `ir_place` or `ir_activate`;
  promotions and demotions carry `from_level`/`to_level`, injured-list moves `level`.
- `mlb_trades`: the season's trades in which any player moved was on an MLB
  roster. Trades record each player's level when they are made
  (`details.player_levels`); for older trades the player's level now is used.

### `GET /api/v1/team-pages/team/<team_id>/lineup?league_year_id=&week=`

The lineup the game engine would field today from the club's gameplan, built
by the engine's own builder: the next starter from the rotation, the batting
order with positions, and the bench (position players). It is read-only: no
pregame injuries are rolled and the rotation does not move. With the
opposing pitcher's hand unknown, a platoon plan uses its default side.

```json
{ "team_id": 1, "week": 9,
  "starting_pitcher": { "player_id": 101, "name": "...", "ptype": "Pitcher" },
  "lineup": [ { "player_id": 100, "name": "...", "ptype": "Position", "order": 1, "position": "CF" } ],
  "bench": [ { "player_id": 102, "name": "...", "ptype": "Position" } ],
  "rotation": [ { "player_id": 101, "name": "...", "ptype": "Pitcher", "slot": 3, "turn": 1,
                  "starts_next": true } ],
  "rotation_set": true }
```

`rotation` is the club's set rotation in the order its turns come, the pitcher
whose turn it is first. `starts_next` marks the projected starter; when nobody
is marked, the man whose turn it is is too tired and a spot starter goes.
`rotation_set` is false (and the list empty) when the club has set no rotation
and the engine picks a starter by itself.

A club with nobody to field returns empty lists, `starting_pitcher: null`,
and a `reason`.

### `GET /api/v1/team-pages/payrolls`

Every MLB organization's salary this season, shares included (the same sum
each organization's page shows as `payroll`), most first. Clubs that pay the
same share a place. The Finances page ranks a club's payroll with it.

```json
{ "count": 30,
  "clubs": [ { "org_id": 12, "org_abbrev": "NYM", "payroll": 251000000.0, "rank": 1 } ] }
```

### `GET /api/v1/team-pages/game/<game_id>/preview`

Who should play in a game not yet played, from each club's gameplan as it
stands. For each side: the probable starter, and the lineup the engine's own
builder fields against the other side's starter's hand. Read-only, like the
projected lineup; only names, positions and order go out.

The probable starter is found by counting the club's games still to play
before this one (earlier weeks, then days, then ids): none, and it is whoever
the engine would start today (`basis: "next"`, rest and spot starts
included); otherwise the rotation turn the game falls on (`"rotation"`). A
club with no set rotation has the engine choose on the day, so today's choice
stands in (`"unset"`).

```json
{ "game_id": 5012, "season_week": 9, "season_subweek": "c", "played": false,
  "league_year_id": 2,
  "home": { "team_id": 1,
            "starting_pitcher": { "player_id": 101, "name": "...", "ptype": "Pitcher", "throws": "L" },
            "lineup": [ { "player_id": 100, "name": "...", "ptype": "Position", "order": 1, "position": "CF" } ],
            "basis": "rotation", "games_before": 2, "vs_hand": "R" },
  "away": { "...": "the same" } }
```

A played game answers `{ "played": true, "home": null, "away": null }`: its
box score has the real lineups. A side with no pitchers has
`starting_pitcher: null`, an empty lineup and a `reason`.

## Admin routes

Under the admin session (`/admin`):

| Route | What it does |
|---|---|
| `GET /admin/staff-history?league_year_id=&org_id=` | Terms, plus `roles`, `seasons`, `orgs` for the panel's pickers |
| `POST /admin/staff-history` | Add a term: `org_id`, `league_year_id`, `role`, `username`, `first_week?`, `last_week?`, `note?` |
| `PUT /admin/staff-history/<id>` | Change a term: `role`, `username`, `first_week?`, `last_week?`, `note?` |
| `DELETE /admin/staff-history/<id>` | Delete a term |
| `POST /admin/staff-history/backfill` | `league_year_id`, `dry_run` (default `true`): one whole-season term per filled seat that has none that season |
| `POST /admin/staff-history/record` | Record today's seats against the current season and week |
