# Pro scouting board — frontend guide

Code: `services/scouting_board.py`, routes in `scouting/__init__.py`.
Base URL `/api/v1`. Every route here is read-only except the watchlist POST.

## What it is

Every professional player (levels 4 to 9, the 30 MLB organizations) as **one
club's scouts see him**: the same view the roster and trade pages give, with
his contract, his season line and whether the club is watching him.

**Sorting is by what the viewing club is shown, never by the true value.** A
club that has not scouted a player sorts him by its scouts' estimate. To do
that the server builds the whole matching set through the shared visibility
system, sorts it, and returns one page. The built set is kept for two minutes
per club and filter, and is dropped as soon as that club scouts anyone.

`/scouting/mlb-pool` is unchanged and still sorts by true values; new pages
should use the board.

## `GET /scouting/pro-board`

Required: `viewing_org_id`.

| Param | Meaning |
|---|---|
| `page`, `per_page` | default 1 and 50; `per_page` at most 100 |
| `level` | 4 to 9; leave out for every level (slower: about 4,500 players) |
| `org_id` | one club |
| `ptype` | `Pitcher` or `Position` |
| `position` | listed position, as in `positions` |
| `min_age`, `max_age` | |
| `search` | part of the player's name |
| `status` | `watchlist`, `scouted` (ratings or potentials confirmed) or `unscouted` |
| `sort` | see below; default `ovr` |
| `direction` | `asc` or `desc`; default is best first |
| `stats_league_year_id` | the season the stat lines come from |

`sort` takes `name`, `age`, `level`, `club`, `ovr`, `salary`, `years`; any
shown rating (`contact_display`, `sp_rating`, `pitch1_ovr`, ...); any
potential (`power_pot`, ...); or a season stat as `bat:<stat>` /
`pit:<stat>`. A player with no value for the key goes last whichever way the
rest run. Anything else is a 400.

Batting stats: `g pa avg obp slg ops hr rbi sb bb so`.
Pitching stats: `g gs ip w sv era whip k9 bb9 hr9`.

```json
{
  "players": [{
    "player_id": 58324, "level": 9, "org_id": 23, "org_abbrev": "PHI", "team_id": 23,
    "on_ir": false, "listed_position": "1B", "displayovr": 65,
    "bio": {"firstname": "…", "lastname": "…", "age": 27, "ptype": "Position", "…": "…"},
    "ratings": {"contact_display": 70, "sp_rating": null, "…": "…"},
    "potentials": {"contact_pot": "A-", "…": "…"},
    "visibility_context": {"attributes_precise": false, "potentials_precise": false},
    "scouted": {"ratings": false, "potentials": false},
    "contract": {"salary": 12000000.0, "holder_salary": 12000000.0, "years_remaining": 3},
    "batting": {"g": 150, "pa": 600, "avg": 0.3, "obp": 0.4, "slg": 0.53, "ops": 0.93,
                "hr": 25, "rbi": 90, "sb": 12, "bb": 80, "so": 100},
    "pitching": null,
    "watching": true
  }],
  "total": 698, "page": 1, "per_page": 50, "pages": 14,
  "level_counts": {"4": 692, "9": 698},
  "positions": ["1B", "2B", "…"],
  "watchlist_installed": true, "watchlist_count": 3
}
```

A position player carries `batting`, a pitcher `pitching`; the other is null.
`holder_salary` is what his own club pays, less than `salary` when clubs that
traded him before still pay part.

## `GET /scouting/pro-board/players?viewing_org_id=&ids=1,2,3`

Up to eight named players in the same shape, in the order asked, for a
side-by-side comparison. Optional `stats_league_year_id`.

## `GET /scouting/league-context?viewing_org_id=&level=`

What a typical player at each position of a level looks like. Optional
`stats_league_year_id`.

```json
{"level": 9, "players": 698, "avg_age": 28.4, "stats_league_year_id": 1,
 "positions": [{
   "position": "SS", "ptype": "Position", "players": 52, "avg_age": 27.9, "avg_ovr": 54.0,
   "ratings": {"contact_display": 52.3, "…": "…"},
   "batting": {"avg": 0.258, "obp": 0.328, "slg": 0.421, "players": 50, "…": "…"},
   "pitching": null
 }]}
```

The rating averages are of what the viewing club's scouts show for every
player at the level. Estimates err both ways, so the average sits close to the
truth while no one player's true rating is given away. The stat line is the
position's combined real results.

## Watchlist

```
GET  /scouting/watchlist/{orgId}   → {"org_id": 1, "installed": true, "player_ids": [58324]}
POST /scouting/watchlist           {"org_id": 1, "player_id": 58324, "on": true}
```

`on: false` takes the player off. The POST is a club action (`X-Org-Token`).
Needs `migrations/season2_scouting_watchlist.sql`; until it is applied the
list is empty, `watchlist_installed` is false and the POST answers 400. The
list takes any player, so the draft can use it later; international prospects
keep their own (`/ifa/shortlist`).

## Not yet measured

The board has been tested for its rules, not against the league database. One
level is about 700 players; "every level" is about 4,500 and its first build
may take a few seconds before the two-minute cache serves it.
