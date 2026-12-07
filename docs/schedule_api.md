# Schedule: games and results by week

What the interface's Schedule page reads. Code: `games/__init__.py` (routes),
`services/schedule_generator.py` (`schedule_viewer`, `schedule_summary`).
Tests: `tests/test_schedule_summary.py`.

## `GET /schedule`

Games with their results, a page at a time.

| Parameter | |
|---|---|
| `season_year` | Required. |
| `league_level` | 9 MLB, 8-5 the minors, 3 college. |
| `team_id` | Games this team plays in. |
| `week_start`, `week_end` | A range of weeks. |
| `subweek` | One day of the week: `a`, `b`, `c` or `d`. |
| `game_type` | `regular`, `playoff`, `allstar` or `wbc`. |
| `page`, `page_size` | `page_size` defaults to 200, at most 500. |

Each game carries `game_type` and `is_conference` beside the teams and the
score. The answer also has:

- `weeks_summary`: games and series per week, over the rows matched (all
  pages). Asked for with no week filter and `page_size=1`, it is the list of
  weeks a season or a team has games in.
- `seasons`: the years that have games (at the level, when one is given).

## `GET /schedule/summary`

Every team's results by week at one level: what a league-wide month or
season view needs, without paging through thousands of games.

| Parameter | |
|---|---|
| `season_year`, `league_level` | Required. |
| `week_start`, `week_end` | A range of weeks. |
| `conference` | Only teams of this conference (college). |
| `team_id` | Only this team. |

```json
{
  "season_year": 2026,
  "league_level": 9,
  "weeks": [1, 2, 3],
  "rows": [
    {"team_id": 1, "week": 1, "game_type": "regular", "games": 3,
     "wins": 2, "losses": 1, "ties": 0, "home_wins": 2, "home_losses": 1,
     "runs_for": 14, "runs_against": 9}
  ]
}
```

One row for a team, a week and a game type, so the caller rolls weeks up
into months or a season and keeps the postseason apart. `games` counts what
is scheduled; a cancelled or unplayed game adds to `games` and nothing else.
Away wins and losses are the totals less the home part. `weeks` is every
week of the season with a game at the level, whatever the filters.

A "month" is the interface's: twelve of 4, 4 and 5 weeks, with any week past
52 shown as the postseason. The API does not store months.
