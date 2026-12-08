# Roster rules, organization movement and the trade block

Code: `services/roster_rules.py`; routes at the end of
`transactions/__init__.py`; admin settings in `admin/__init__.py`.
Tests: `tests/test_roster_rules.py`.

## Turning it on

Run `migrations/season2_roster_rules.sql` (five tables, idempotent). Until
it has run nothing changes: limits stay a warning, a player can leave the
injured list at any time, and the trade block answers "not installed".

**Running it turns enforcement on with the defaults below.** To install the
tables without enforcing yet, set `enforce_limits` to false straight after
(`POST /admin/roster-rules`).

## The rules

| Setting | Default | |
|---|---|---|
| `enforce_limits` | true | In season, before each subweek's games are built, a club over a level's `max_roster` has its surplus moved to the unassigned level (4). |
| `il_min_weeks` | 2 | Weeks a player must stay on the injured list from the week he was placed. |
| `il_requires_injury` | true | In season, only a player with an active injury may be placed. |

- **Who is moved.** The lowest by the club's OWN scouts' overall (the fogged
  `displayovr` that club is shown, never the true ratings), then the oldest,
  then the highest player id. Players on the injured list do not count and
  are never moved.
- **Offseason.** Nothing is enforced while `timestamp_state.is_offseason` is
  set: a level may hold any number, any player may be placed on the injured
  list, and terms do not bind.
- **Unassigned (level 4).** Never over a limit: its `max_roster` (40) is a
  warning only.
- **Minimums** (`min_roster`) are reported, not enforced.
- **A forced move** is an ordinary `demote` in `transaction_log`
  (`executed_by = "roster limits"`) plus a row in `roster_forced_moves`,
  open until the club acknowledges it or the player is moved again.
- **An injured-list term** binds only in the league year it was set in.

Why `il_requires_injury`: injured-list players do not count against a
limit, so without it a club could park healthy players there.

## When it runs

`_sim_one_subweek` (the simulation jobs) calls `enforce_limits` before the
games are built. A failure is logged and the games go ahead. The job
**Roster limits: move surplus players to unassigned** (`roster_enforce_limits`)
runs the same step by hand; its dry run (the default) only lists who would
move.

## Endpoints

| | |
|---|---|
| `GET /transactions/movement/<org_id>?league_year_id=` | A club's players from unassigned to MLB as its scouts see them: `levels` (counts against limits), `players` (position, overall, contract, injury, stamina, `il_term`, `on_block`, `forced`), `rules`, `forced_moves`, `needs`. Club token checked. |
| `POST /transactions/movement/forced/<id>/resolve` | `{org_id, resolved_by?}`: acknowledge a forced move. |
| `GET /trade-block?viewing_org_id=` | Every listed player as the viewer's scouts see him, and each club's needs. |
| `POST /trade-block` | `{org_id, player_id, note?, created_by?}`: list a player, or change his note. Only a player the club holds. |
| `DELETE /trade-block/<org_id>/<player_id>` | Take him off. |
| `PUT /trade-block/needs` | `{org_id, positions[], note?, updated_by?}`. |
| `GET` / `POST /admin/roster-rules` | The settings (admin). |

Changed: `POST /transactions/ir/place` refuses a healthy player in season
and returns `il_term`; `POST /transactions/ir/activate` refuses before the
term is up, with the week he can come off.

A listing is dropped when its player is no longer held by the club that
listed him (traded, released): the block is tidied when it is read.
