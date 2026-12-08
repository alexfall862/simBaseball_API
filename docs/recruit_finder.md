# Recruit finder

What a college program needs to pick recruits out of a pool of thousands.
Code: `services/recruit_finder.py`, called from `GET /scouting/college-pool`
(`scouting/__init__.py`); routes for passes and roster needs in
`recruiting/__init__.py`; tests in `tests/test_recruit_finder.py`.

## Deploying

Run `migrations/season2_recruiting_passes.sql` (idempotent). Until it runs the
finder works without the pass action (`pass_installed: false`).

## `GET /api/v1/scouting/college-pool?finder=1`

The existing pool endpoint, with `finder=1` (and `league_year_id`,
`viewing_org_id`). Everything the pool already takes still works (`age`,
`ptype`, `area`, `search`, `filter_star_rating_min`, `page`, `per_page`,
`sort`, `dir`). In finder mode:

- What the program has not scouted is hidden **before** sorting and filtering,
  so a sort on a potential orders only what the program can see ("?" last).
  A sort on a `_base` attribute is ignored: high-school attributes are never shown.
- Each row gains:

```json
"recruiting": {
  "status": "Listening to Offers",
  "committed_to": null,
  "interest_gauge": "Medium",
  "competitor_team_ids": [410],
  "on_board": true, "passed": false, "your_points": 30, "scouted": false
},
"familiarity": [ { "position": "SS", "tier": "Proficient", "played": true },
                 { "position": "2B", "tier": "Capable", "played": false } ]
```

  `status`, `interest_gauge` (blurred per program) and `competitor_team_ids`
  (other schools with at least half the leader's points, from weeks already
  resolved) follow the same rules as the program's board. `committed_to` is
  `{org_id, org_abbrev, week_committed, team_id}` once he has signed.
  `familiarity` is most familiar first, tiered against the college line; the
  score itself is never sent.
- The response gains `areas` (every home area in the pool) and `pass_installed`.

| Finder parameter | Meaning |
|---|---|
| `fam_pos=SS` | Can play the position: has played it, or is Capable or better by carry-over |
| `fam_played=1` | With `fam_pos`: must have played it |
| `fam_min=Capable` | With `fam_pos`: at least this tier, played or not |
| `bats=L`, `throws=R` | Handedness |
| `hide_committed=1` | Leave out recruits who have signed |
| `competitors_max=0` | At most this many leading competitors |
| `board=on` / `off` | On, or not on, the program's board |
| `passed=hide` (default) / `only` / `all` | Recruits the program passed on |
| `scouted=1` | Only recruits whose potentials the program can see |
| `sort=familiarity` | By familiarity at `fam_pos`, else at his best position |
| `sort=competitors`, `sort=interest` | By leading competitors, by the blurred gauge |

## Passing on a recruit

- `POST /api/v1/recruiting/pass` body `org_id`, `league_year_id`, `player_id`, `created_by?`
- `DELETE /api/v1/recruiting/pass/<org_id>/<player_id>?league_year_id=`

Both answer `{player_id, passed}`. A pass only hides the recruit from that
program's finder; it changes nothing about his recruitment.

## `GET /api/v1/recruiting/needs/<org_id>?league_year_id=`

The program's roster by position and class:

```json
{ "org_id": 31, "players": 34, "leaving": 9, "signed": 2, "pass_installed": true,
  "positions": [ { "position": "SS", "total": 3, "leaving": 1, "returning": 2,
                   "classes": { "FR": 1, "SO": 0, "JR": 1, "SR": 1 } } ] }
```

Positions are P (starters and relievers together), the eight field positions,
and "Other" when anyone is listed elsewhere. `leaving` is players in the last
year of their eligibility; `signed` is recruits committed this cycle.
