# Practice and positional familiarity — frontend guide

Each organization gives every player on its rosters (college and pro, levels
3 to 9) three picks for a season:

| Pick | When it acts | Effect |
|---|---|---|
| Camp position drill (`camp_position`) | Preseason camp, once | A flat boost to the player's familiarity at that position |
| Practice position (`position_code`) | Every regular-season week | A steady gain at that position, whether or not he plays there |
| Practice attribute (`attr`) | Every regular-season week, paid out at end-season | Up to one potential-grade step on that attribute's yearly progression |

These sit alongside the existing training camp focus skill
(`docs/training_camp_frontend_guide.md`), which is unchanged.

Base URL: `/api/v1`.

## How the picks behave

- **Standing assignment.** The practice position and attribute stay as set
  until changed. They can be changed at any time, including mid-season.
- **Weekly credit.** A week's credit goes to whatever is set when the week is
  simulated. Changing a pick several times inside one week has no extra effect.
- **Switching the attribute.** Weeks already earned on the old attribute are
  kept. A player who spends 14 of 20 weeks on Eye and 6 on Power gets 70% of a
  step on Eye and 30% on Power.
- **Switching the position.** Familiarity already earned is kept.
- **Defaults.** If a pick was never set, the player practises his camp drill
  position (else his listed position) and his camp focus skill (else his best
  potential). `source` is `auto` for these and `user` once the org sets one.
- **Changing teams.** Picks belong to the org that made them. After a trade or
  signing the new org sees the automatic picks until it sets its own. Earned
  credit stays with the player.
- **Camp drill lock.** `camp_position` can be set until camp is applied for
  that season (`camp_applied: true`); after that the API answers 400.
- **No credit** for injured players, in the offseason or postseason, or below
  college level.

## Familiarity

Familiarity is a 0–100 score per position. A player fielding a position he is
not ready for at his level takes a fielding penalty there. Related positions
share experience, so a shortstop already has most of what he needs at second
base.

What a viewer sees depends on who holds the player:

- **Anyone:** a tier per position: `Unfamiliar`, `Learning`, `Capable`,
  `Proficient`. `Proficient` means no penalty at the player's current level.
- **The org holding his contract:** also the score, the current penalty, and
  the last season he was active there.

The league applies the penalty at an `intensity` between 0 and 1. At 0, tiers
and scores are shown but nobody is penalised. Show the intensity so users know
how much the tiers matter this season.

## Endpoints

### `GET /practice/options`

```json
{
  "positions": [{"position_code": "c", "label": "C"}, ...],
  "attributes": [{"attr": "contact", "label": "Contact", "kind": "ability"}, ...,
                 {"attr": "pitch1", "label": "Pitch 1 (all four components)", "kind": "pitch"}],
  "tiers": ["Unfamiliar", "Learning", "Capable", "Proficient"],
  "intensity": 0.25,
  "practice_share": 0.25,
  "camp_points": 12.0,
  "practice_attr_steps": 1.0,
  "levels": {"3": {"ready_line": 25.0, "cap": 55.0}, ...}
}
```

Position codes: `c fb sb tb ss lf cf rf p`. `p` is fielding as a pitcher.

### `GET /practice?org_id=&league_year_id=`

`league_year_id` is optional (default: the current season).

```json
{
  "org_id": 14, "league_year_id": 4, "installed": true,
  "camp_applied": false, "weeks_in_season": 52, "intensity": 0.25,
  "players": [{
    "player_id": 55607, "name": "…", "age": 26, "ptype": "Position", "level": 9,
    "practice_position": "cf", "practice_attr": "eye",
    "camp_position": "cf", "source": "user",
    "attr_weeks": {"eye": 14, "power": 6},
    "positions": [
      {"position_code": "ss", "label": "SS", "tier": "Proficient", "played": true,
       "familiarity": 100.0, "own": 100.0, "penalty": 0.0, "last_active_year": 2026},
      {"position_code": "cf", "label": "CF", "tier": "Learning", "played": false,
       "familiarity": 50.0, "own": 0.0, "penalty": 0.07, "last_active_year": null}
    ]
  }]
}
```

- `familiarity` is the effective score (after transfer); `own` is what he has
  earned at that exact position. `played: false` means the score comes entirely
  from a related position.
- `penalty` is 0 to 1 at his current level and the current intensity.
- `positions` is sorted best first and omits positions with no familiarity.
- Picks set by a previous org are not returned.

### `PUT /practice`

Single player:

```json
{"org_id": 14, "player_id": 55607, "position_code": "cf", "attr": "eye", "camp_position": "cf"}
```

Several players:

```json
{"org_id": 14, "items": [{"player_id": 55607, "position_code": "cf"},
                         {"player_id": 55610, "attr": "pitch2"}]}
```

- Send only the picks you are changing. A key that is absent is left alone;
  `null` clears that pick.
- Optional: `league_year_id`, `set_by`.
- 400 with `{"error": "validation", "message": …}` when the player is not on a
  roster the org controls, a code is unknown, the player lacks that pitch slot,
  or `camp_position` is sent after camp was applied.

### `GET /familiarity/player/<player_id>?org_id=`

```json
{
  "player_id": 55607, "installed": true, "level": 9, "exact": true,
  "intensity": 0.25, "ready_line": 75.0, "level_cap": 100.0,
  "positions": [{"position_code": "ss", "label": "SS", "tier": "Proficient", "played": true,
                 "familiarity": 100.0, "own": 100.0, "penalty": 0.0, "last_active_year": 2026}]
}
```

`exact` is true only when `org_id` holds the player's contract. Otherwise each
position row has just `position_code`, `label`, `tier` and `played`, and
`ready_line` / `level_cap` are null.

## Suggested UI

- **Roster practice screen:** one row per player with the three picks as
  dropdowns, the weeks earned per attribute, and tier chips for his positions.
- **Lineup editor:** show the tier (and, for the user's own players, the
  penalty) next to each defensive assignment so an out-of-position start is
  visible before the week is simulated.
- **Player card:** tier chips for everyone; scores for the holder.
