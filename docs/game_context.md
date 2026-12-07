# Game context — frontend guide

Code: `services/game_context.py`, route in `games/__init__.py`.

## `GET /api/v1/games/<game_id>/context`

Public. Where a played game sits in its season. A game with no result is a 404.

Everything is as it stood **when that game ended**, so a game from May reads
as it did in May, not as the final standings.

```json
{
  "game_id": 10581, "season_week": 20, "season_subweek": "b", "league_level": 9,
  "game_type": "regular", "same_division": false, "same_conference": false,
  "home": {
    "team_id": 3, "abbrev": "DET",
    "record": {"wins": 30, "losses": 34},
    "record_before": {"wins": 30, "losses": 33},
    "home_record": {"wins": 17, "losses": 15}, "away_record": {"wins": 13, "losses": 19},
    "last": {"wins": 4, "losses": 6, "games": 10}, "streak": "L3",
    "standing": {"conference": "AL", "division": "Central", "rank": 4, "teams": 5,
                 "games_back": 6.5, "leader_abbrev": "CLE"},
    "previous_game": {"game_id": 10580, "home": true, "opponent_id": 1, "opponent_abbrev": "NYM",
                      "season_week": 20, "season_subweek": "a", "won": false,
                      "score": 4, "opponent_score": 7},
    "next_game": {"…": "…"}
  },
  "away": {"…": "the same for the visiting club"},
  "series": {"game_number": 2, "games": 3, "home_wins": 0, "away_wins": 2,
             "game_ids": [10580, 10581, 10582]},
  "season_series": {"games": 2, "home_wins": 0, "away_wins": 2}
}
```

- **Records** count regular-season games only. `record` is through this game;
  `record_before` is going into it. A postseason game leaves both the same.
- **`standing`** ranks the club among the teams sharing its conference and
  division (conference alone where a league has no divisions) by winning
  percentage through this game. Clubs level with the one above share its
  place. Null for a team with neither.
- **`series`** is the unbroken run of games between the two clubs that this
  game belongs to; its win counts are as they stood once this game was over.
- **`previous_game` / `next_game`** are each club's nearest other played
  games, of any kind. Only games with a result are linked.
- The route reads one season of results for the game's level in one query
  (about 2,400 rows for MLB).
