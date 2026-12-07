# Positional familiarity and in-season practice

How the system works, where each step runs, and how to operate it. Code:
`services/familiarity.py`. Engine-side request: `docs/engine_position_familiarity_spec.md`.
Frontend: `docs/practice_frontend_guide.md`.

## What it is

Every player has a familiarity score from 0 to 100 at each defensive position
he has any experience at. A player fielding a position he is not ready for, at
the level he is playing, carries a fielding penalty there. Familiarity only
removes that penalty: a fully familiar player plays to his attributes and no
better.

Nine positions carry a score: C, 1B, 2B, 3B, SS, LF, CF, RF and P. P is fielding
while pitching, not pitch quality. DH has no score and no penalty.

## The rules

**Levels.** Each level has a ready line and a cap. Play at a level can raise a
score only to that level's cap. The penalty at a level is the shortfall below
that level's ready line.

| Level | Ready line | Cap | Full-time games |
|---|---|---|---|
| High school, Intl. amateur (1, 2) | none | 30 | none |
| College (3) | 25 | 55 | 56 |
| Level 4 | 40 | 60 | 120 |
| A (5) | 45 | 65 | 120 |
| High-A (6) | 50 | 72 | 120 |
| AA (7) | 58 | 80 | 120 |
| AAA (8) | 66 | 90 | 120 |
| MLB (9) | 75 | 100 | 162 |

A full-time season closes 90% of the gap between a player's score and the cap.

**Transfer.** Effective familiarity at a position is the higher of the player's
own score there and a related position's score times a transfer factor (SS to
2B 85%, SS to 3B 75%, CF to a corner 90%, a corner to CF 70%, anything to C 5 to
10%). When a player starts earning at a new position he starts from the
transferred value, not from zero. The defaults are `TRANSFER` in the service.
Every cell can be changed on the admin page (Transfer between positions); a
changed cell is stored as `familiarity_transfer_{from}_{to}` in `league_config`,
and clearing it, or saving the default value, deletes the key. A change takes
effect from the next simulated week. It does not rewrite stored scores: it
changes penalties, tiers and the starting point for learning a new position.

**Age.** Learning speed is 1.25x at 22 and under, 1.0x at 23 to 27, 0.75x at 28
to 31 and 0.5x from 32.

**Penalty.** shortfall below the ready line × position severity × intensity,
from 0 to 1. Severity: C 1.0, SS 0.9, CF 0.85, 2B and 3B 0.8, RF 0.65, LF and P
0.6, 1B 0.5.

**Decay.** At end-season, a position that was active that season or the one
before is untouched. After that it loses 5%, 8%, 10%, 12%, then 15% a year, plus
one flat point each time. A position is active in a season if the player played
at least half a game there in a subweek (any appearance, for pitchers),
practised it, or drilled it in camp. Only the last active season is stored.

**Intensity.** `familiarity_intensity` in `league_config`, 0 to 1, set from the
admin page. The plan is 0.25 per season up to 1.0. At 0 everything is recorded
and shown but no penalty is produced. A per-level override is available.

## How a score is earned

| Source | Amount |
|---|---|
| Games | innings / 9 game-equivalents per subweek at the position played. Pitchers: (1 + innings / 9) per appearance, scaled so a season of starting or relieving is about one season |
| In-season practice position | 25% of a starter's weekly rate, every regular-season week, whether or not he plays |
| Camp position drill | 12 points × age multiplier, up to the level cap |
| New high school and international players | Synthetic: a primary position at 20 to 30 (SS 30%, CF 22%, C 15%, the rest spread over the other five), usually a smaller secondary; pitchers get P and usually a field position |

All-Star and WBC games earn nothing and apply no penalty in the All-Star game.

## In-season attribute practice

Each player also has one practice attribute. Every regular-season week adds one
week of credit to whichever attribute is set when the week is resolved. At
end-season, that attribute's progression die is evaluated
`weeks / weeks in season × practice_attr_steps` grade steps higher (default: one
full step for a full season). Only that attribute's own die moves; nothing is
rerolled and stored potentials do not change. The following training camp
stacks its steps on top.

Practice picks are a standing assignment. They default to the org's camp picks
(position drill, focus skill), then to the player's listed position and his
best potential grade. A pick belongs to the org that made it: after a trade the
new org gets the automatic picks until it sets its own, and the weeks already
banked stay with the player. Injured players, unsigned players and players
below college earn nothing.

## Where each step runs

| When | Step | Where it is called | Run-once key |
|---|---|---|---|
| Every subweek | Experience from games | `game_payload` phase 2, after stat accumulation | none (resims are skipped) |
| Every week | In-season practice | `timestamp.advance_week`, regular-season weeks | `practice:{league_year_id}:{week}` |
| End-season | Practice credit on progression | `progress_all_players` | (reads the weeks table) |
| End-season | Decay | `timestamp.end_regular_season`, after progression | `decay:{year}` |
| End-season | Synthetic experience for the new classes | `graduation.generate_amateur_classes` | (skips players who have rows) |
| Preseason | Camp position drills | `training_camp.apply_camp` (checklist step 14) | `camp_drill:{league_year_id}` |
| Season start | Camp safety net | `timestamp.start_new_season` applies camp if step 14 was skipped | camp is one-shot |
| Once | Backfill | admin page, `POST /admin/familiarity/backfill`, or the `familiarity_backfill` job | `backfill` |

Run-once steps claim a row in `familiarity_runs`, so a repeat is a no-op. The
admin page (Player Engine → Positional Familiarity) shows when each step last
ran and lists any regular-season week whose practice was not resolved, with a
button to resolve them.

## Turning it on

From the API container's terminal (Coolify), after the deploy that contains
this code:

```
python scripts/season2_camp_migration.py --check     # read-only: what is still to apply
python scripts/season2_camp_migration.py --apply     # applies what is missing (type APPLY)
python scripts/familiarity_backfill.py --status
python scripts/familiarity_backfill.py --backfill    # one time (type BACKFILL)
python scripts/familiarity_backfill.py --intensity 0.25   # when ready
```

The migration runner applies the whole Season 2 chain in order and skips what
is already there; the last two files are `fix_growth_curves_n_f_inversion.sql`
and `season2_position_familiarity.sql`. The backfill and the intensity are
also on the admin page.

1. Apply `migrations/season2_position_familiarity.sql`.
2. Run the backfill once. It seeds every player:
   - with recorded fielding time: his most-played position at the cap of the
     level he played it at, the others at cap × √(share of the top position);
   - rostered at college or above with no recorded time: his listed position at
     his level's ready line;
   - everyone else: synthetic amateur experience.
3. Set the intensity. It reaches games only once the engine build that reads
   `familiarity_penalty` is deployed; before that the dial only affects
   automatic lineups and default gameplans.

A player with no familiarity rows at all is treated as neutral, so a missed
seeding never becomes a silent full penalty. Running the backfill again with
`force` fills only those players.

## Tables

| Table | Contents |
|---|---|
| `player_position_experience` | `familiarity`, `last_active_year` per (player, position). The older `starts` and `last_played_week` columns are unused |
| `player_practice` | One row per player per season: practice position, practice attribute, camp drill, owning org |
| `player_practice_attr_weeks` | Weeks of attribute practice per (player, season, attribute) |
| `familiarity_runs` | One row per resolution step that has run |
| `league_config` | `familiarity_intensity`, `familiarity_practice_share`, `familiarity_camp_points`, `familiarity_lineup_weight`, `practice_attr_steps`, and per level `familiarity_line_{n}`, `familiarity_cap_{n}`, `familiarity_games_{n}`, `familiarity_intensity_{n}`; per changed transfer cell `familiarity_transfer_{from}_{to}` (e.g. `familiarity_transfer_ss_sb`) |

`defense_xp_config` and `services/defense_xp.py` belonged to the earlier
starts-based design. The module is removed; the table is no longer read.
