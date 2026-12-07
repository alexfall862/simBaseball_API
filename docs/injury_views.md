# Injury report and history — frontend guide

Base URL: `/api/v1`. Both routes are read-only.

## `GET /injuries`

Everyone hurt today, longest absence first.

Query: `org_id`, `team_id`, `league_year_id` (all optional).

`league_year_id` is the season the injury **happened** in. An injury carries
over into the next season, so leave it out to see everyone who is hurt now;
passing the current season in the offseason returns nobody.

```json
{
  "injuries": [{
    "player_id": 68056, "name": "…", "ptype": "Pitcher",
    "team_id": 9, "team_abbrev": "ARI", "org_id": 9, "current_level": 9,
    "on_ir": false,
    "injury_name": "shattered ribcage", "injury_code": "shattered_ribcage",
    "weeks_assigned": 71, "weeks_remaining": 42,
    "status": "injured", "source": "ingame",
    "effects": {"pthrowpower": 0.8, "stamina_pct": 0.6},
    "league_year_id": 1
  }],
  "total": 63
}
```

`effects` holds rating multipliers while he is hurt: `0.8` is 20% off.
`team_id`, `team_abbrev`, `org_id` and `current_level` are null for a player
with no active contract.

## `GET /injuries/history`

Every injury event, newest first, healed or not.

Query (all optional):

| Param | Meaning |
|---|---|
| `league_year_id` | season the injury happened in |
| `player_id` | one player |
| `org_id`, `team_id` | where the player is **now** |
| `level`, `level_min`, `level_max` | his level **now** (3 college, 4–9 pro) |
| `status` | `active` (weeks remaining) or `healed`; anything else is a 400 |
| `page`, `page_size` | one page, `page_size` at most 500 |

Without `page_size` every matching event is returned and `total` is their
count, as before. A whole season for the whole league is over 12,000 events,
so pass `page_size`. With it the answer is one page and carries
`page` and `page_size`; `total` then counts every match, not the page.

Each event has the report's fields plus `event_id`, `created_at`, and
`season_week` / `season_subweek` when the injury came from a game.
