# College transfer portal

How it works, how to run it, and what the interface calls. Code:
`services/transfer_portal.py`, routes in `transfer_portal/__init__.py`.

## What it is

A short offseason recruiting window for players who are between programs.
It runs after the draft and works like the season-long high school recruiting,
squeezed into five weeks.

**Who is in it**

| Source | Who | Eligibility |
|---|---|---|
| `cut` | A college player his program cut (`POST /transfer-portal/cut`) | What he had left, redshirt flag included |
| `unsigned` | A high school graduate in this year's draft pool with no college commitment and no pro contract once the draft is complete | 4 years |

College players are not entered automatically and cannot enter themselves.

**How a player signs.** Programs spend weekly points on players, as in
recruiting: 100 a week, at most 20 on one player, use it or lose it. A player
commits once total interest crosses his threshold; the winner is drawn by
weighted lottery (`points ^ 1.3`) among programs holding at least half the
leader's points. A program that reaches 80% of the leader in the last week
raises the threshold by 1.3x. In the final week everyone with any interest
goes to his point leader. A commitment signs him at once: a college contract
for the seasons he has left.

**Thresholds.** The recruiting rule is `star base - week x star decay` over 20
weeks. The portal scales the week, so week 5 of 5 stands where week 20 of 20
does: a 3-star needs 48 points of interest in week 1, 36 in week 2, 24, 12, 0.
Stars are the recruiting composite ranked among the portal's own players,
pitchers and position players apart.

**The program that cut a player cannot recruit him back** in the same window.

**When it closes**

1. Cut players nobody recruited are placed as walk-ons where a program is
   under `college_roster_target` (never the program that cut them), best
   first. The rest retire (`portal_unsigned`).
2. Unsigned graduates nobody recruited are placed as walk-ons or retire, by
   the same `enroll_hs_walkons` the draft used to run.
3. Programs under `college_roster_floor` are topped up with generated walk-ons.

Steps 2 and 3 used to run when the draft completed. With the portal on, the
draft leaves them for the portal's close. With it off, nothing changes.

## Installing and switching it on

1. Apply `migrations/season2_transfer_portal.sql` (idempotent).
2. That is all: `portal_enabled` is `1` by default. Set it to `0` in
   `recruiting_config` to go back to walk-ons at draft completion.

Until the migration is applied every read route answers with
`installed: false` and an empty list, and the draft behaves as before.

Settings (`recruiting_config`; a missing portal key falls back as shown):

| Key | Default | Falls back to |
|---|---|---|
| `portal_enabled` | 1 | |
| `portal_weeks` | 5 | |
| `portal_points_per_week` | 100 | `points_per_week` |
| `portal_max_points_per_player_per_week` | 20 | `max_points_per_player_per_week` |
| `portal_snipe_cooldown_weeks` | 1 | |

Star bases and decays, the lottery exponent and floor, and the snipe
percentage and multiplier are the recruiting keys.

## Running it

The window is driven by one action, **advance week**:

| From | What happens |
|---|---|
| pending (week 0) | Unsigned graduates enter, everyone is ranked, the window opens at week 1. Refused until the draft is `COMPLETE`. |
| weeks 1 to 4 | Programs without a coach spend their points, then the week settles. |
| week 5 | The same, everyone with interest goes to his leader, the window closes. |

Three ways to run it:

- **Scheduled job** `transfer_portal_advance_week` (group *market*, param
  `times`). Put it on a weekly `cron` from the day after the draft; it skips
  (not fails) when the draft is not complete, the portal is off, or the window
  has closed. It appears on the league calendar in the *Recruiting* category as
  "Transfer portal opens", then "Transfer portal week N of 5 processes".
- **Planned job** with the same type, run by hand from the admin calendar.
- **Route** `POST /api/v1/transfer-portal/advance-week`.

Programs may cut players from the end of the season until the window closes,
so cuts made before the window opens are waiting in it on day one.

Admin routes (all in the admin route guard):

| Route | Body | |
|---|---|---|
| `POST /transfer-portal/advance-week` | `{league_year_id?}` | |
| `POST /transfer-portal/admin/add` | `{player_id, eligibility_years?}` | Enter a player who has no contract |
| `POST /transfer-portal/admin/remove` | `{player_id}` | Take an uncommitted player out, with his points |
| `POST /transfer-portal/admin/reset` | `{league_year_id?}` | Back to pending. Refused once anyone has signed. Cut players stay in. |

## Interface routes

Base `/api/v1`. `league_year_id` is optional everywhere (default: the current
season). Errors are `400 {"error": "validation", "message": ...}`.

### `GET /transfer-portal/state`

```json
{"league_year_id": 4, "installed": true, "enabled": true, "current_week": 2,
 "total_weeks": 5, "status": "active", "points_per_week": 100, "max_points_per_player": 20}
```

`status` is `pending`, `active` or `complete`.

### `GET /transfer-portal/pool?viewing_org_id=&include_closed=`

```json
{
  "state": {"...": "as above"},
  "budget": {"points_per_week": 100, "max_per_player": 20, "spent_this_week": 40, "remaining": 60},
  "players": [{
    "id": 70685, "player_id": 70685, "bio": {"...": "..."}, "ratings": {"...": "..."}, "potentials": {"...": "..."},
    "source": "cut", "from_org_abbrev": "TCU",
    "eligibility_years": 3, "class_year": "Sophomore", "redshirted": false,
    "star_rating": 4, "entered_week": 0, "status": "available",
    "programs_interested": 3, "interest_stage": "Narrowing",
    "my_points_total": 40, "my_points_this_week": 20, "i_lead": true, "cut_by_me": false,
    "committed_to": null, "week_committed": null
  }]
}
```

- `bio`, `ratings` and `potentials` are the standard player display, fuzzed for
  the viewing program. If the visibility pass fails they come back empty; exact
  attributes are never sent as a fallback.
- Other programs are only a count (`programs_interested`) and a stage
  (`Open`, `Listening`, `Narrowing`, `Ready to commit`). Their points are never
  sent.
- `include_closed=1` adds players who have committed, walked on or retired,
  with `status` and `committed_to`.
- Sorted by stars, then composite.

### `GET /transfer-portal/commitments?org_id=`

Who has signed, newest first: `player_name`, `ptype`, `age`, `org_abbrev`,
`from_org_abbrev`, `source`, `week_committed`, `star_rating`, `class_year`.

### `POST /transfer-portal/invest`

```json
{"org_id": 45, "week": 2, "investments": [{"player_id": 70685, "points": 20}]}
```

Returns `{accepted, errors, budget_remaining}`, as recruiting does. A second
submission for the same player replaces the first; `0` removes it; each item
is accepted or rejected on its own. Errors: not a college program, window not
open, wrong week, over 20 on a player, over the weekly budget, player not in
the portal, already committed, "You cut this player".

### `POST /transfer-portal/cut`

```json
{"org_id": 45, "player_id": 70685}
```

Ends the player's college contract and enters him. Returns
`{player_id, org_id, eligibility_years, status}`. Refused in season, after the
window has closed, for a player not on the program's college roster, and for a
player with no eligibility left. There is no undo: confirm before calling it.

Both writes are checked by the club token (`X-Org-Token`, `ORG_TOKEN_MODE`).

## Known limits

- Roster limits are not checked when a program recruits; the close tops up
  programs that are short but does not trim ones that are over.
- Programs without a coach recruit simply: each one under the roster target
  puts 20 points on its best available players each week. They do not cut
  anyone.
- A player can be in the portal once a year.
- No notifications are sent.
