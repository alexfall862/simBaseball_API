# Statistics page views

What the interface's Statistics page reads beyond the leaderboards
(`/stats/batting`, `/stats/pitching`, `/stats/fielding`, `/stats/team`, which
are in `frontend_stats_expansion_guide.md` and `playoff_stats.md`). Code:
`services/stat_views.py`, routes at the end of `stats/__init__.py`. Tests:
`tests/test_stat_views.py`, which run the SQL against an in-memory database.

Every endpoint takes `league_year_id` and `league_level` (both required) and,
except the rankings and qualifying, `stat_type` (`regular` or `playoff`).
Rates are served the way the leaderboards serve them: `"0.305"`, and shares
of plate appearances as fractions (`"0.147"`).

| Endpoint | What it answers |
|---|---|
| `GET /stats/leaders` | The top few (`limit`, default 5) in each headline batting and pitching stat, in one answer. Averages and rates list qualified players only. |
| `GET /stats/qualifying` | `{team_games, min_pa, min_ip, min_inn}`: 3.1 plate appearances and 1 inning for each game a team at the level has played, and 4.5 innings in the field. |
| `GET /stats/club?team_id=&category=` | A club's hitters or pitchers, each line with `percentiles` and `ranks` by stat against the pool of regulars at the level (1.5 PA or 0.3 IP for each team game), plus the level's own line (`league`). |
| `GET /stats/splits/<batting\|pitching>` | By month or by opponent (`by`). Without `slice`: a row for each month or opponent, for `team_id` or the whole level. With `slice` (a month number, or an opponent's team id): the players, ordered by `sort`, with `min_pa` or `min_ip`, at most `limit` (default 100, max 500). |
| `GET /stats/highs` | The best single games of a season (hits, home runs, RBI, total bases, steals, strikeouts, a team's runs), for the level or one `team_id`. |
| `GET /stats/rankings` | One row a team: record, Elo and its trend, RPI and strength of schedule, expected record and luck, runs a game, and the power score with its rank. |

Also changed: `GET /stats/team` takes `stat_type`.

## Notes

- **Months** are twelve of 4, 4 and 5 weeks; weeks past 52 are month 13,
  "Postseason". The interface uses the same definition.
- **Splits come from the per-game lines** (`game_batting_lines`,
  `game_pitching_lines`), reached through `gamelist` by season and level so
  a level's season is a few tens of thousands of rows, not the whole table.
- **The public power score is results only.** `compute_power_rankings` takes
  `include_roster=False`, which leaves out the roster-strength part (built
  from true player ratings) and shares its weight among Elo, recent record
  and run difference. The admin panel's version is unchanged.
- **A traded player** has a season row for each team, and is ranked as each.
