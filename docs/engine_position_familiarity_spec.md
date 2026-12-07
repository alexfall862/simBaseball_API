# Positional familiarity: engine spec

For the game engine team. The API now sends a per-position familiarity penalty
for every player. This document says what arrives, what the engine does with
it, and what it sends back.

**Status (2026-12-07): implemented in BaseballGameV5**, together with the three
fixes listed under "Things we noticed". Engine tests:
`BaseballGameV5/tests/test_familiarity_and_fixes.py`. The point and timing
values below are engine baselines (`familiarity_points_field`,
`familiarity_points_throwacc`, `familiarity_points_throwpower`,
`familiarity_points_catcher`, `familiarity_decision_sigma`,
`familiarity_transfer_delay`) and can be overridden per level through
`level_configs[level].game`.

With every value at 0 (or the key missing) a game is identical, draw for draw,
to one without the feature.

## What the API sends

Every player dict in `home_side.players` / `away_side.players` carries a new key:

```json
"familiarity_penalty": {
  "c": 0.87, "fb": 0.0, "sb": 0.0, "tb": 0.0, "ss": 0.0,
  "lf": 0.16, "cf": 0.28, "rf": 0.17, "p": 0.44, "dh": 0.0
}
```

- Keys are the same position codes as the `defense` dict (`c fb sb tb ss lf cf rf`),
  plus `p` (fielding while pitching) and `dh` (always 0).
- Values run from `0.0` to `1.0`. `0.0` means the player fields that position
  exactly to his attributes. `1.0` is the largest unfamiliarity effect.
- The value is **never negative**. Familiarity removes a penalty; it never makes
  a player better than his attributes.
- Everything that produces the number is already folded in on our side: the
  player's experience, transfer between related positions, his league level,
  how demanding the position is, and the league-wide intensity dial. The engine
  does not need to know any of that. It only needs the number for the slot the
  player is standing in.
- While the intensity dial is at 0 every value is `0.0`.

The existing `defensive_xp_mod` key is still sent. It is an API-internal lineup
input and the engine can keep ignoring it.

## What we are asking the engine to do

Look up `familiarity_penalty[slot]` for the slot each fielder occupies and
apply it to **fielding only**. Call the value `pen`.

### 1. Fielding attributes: subtract points, do not multiply

The fielding formulas are linear around 50, and real payloads contain fielding
attributes below 20 and even below 0. A multiplier barely touches a bad fielder
and helps a negative one, so please apply the penalty as points subtracted:

| Attribute | Points off at `pen = 1.0` |
|---|---|
| `fieldreact`, `fieldspot`, `fieldcatch` | 25 |
| `throwacc` | 20 |
| `throwpower` | 10 |
| `catchframe`, `catchsequence` (slot `c` only) | 30 |

Effective value = attribute − points × `pen`, used for defensive reads only.
With the current formulas, 25 points on the range composite is roughly −2% outs
on routine ground balls and −13% on deep gap balls, plus more errors through
`Error_Catch` and `Error_Throw`. We would like these maxima to be engine
constants that `level_configs[level].game` can override later.

`Player.AbilityMod` rebuilds every attribute from its `og_` value on each
action, so the penalty has to be applied there (or after it) to survive. It
also has to compose with fatigue and injuries.

**Do not change `speed`.** It is shared with baserunning. If you want a range
effect beyond the attributes above, please apply it inside
`_fielder_skill_modifier` and `total_field_time` only.

**Do not change hitting, baserunning or pitching attributes.** `p` familiarity
is about the pitcher as a fielder: comebackers, covering a base, throws, and
pickoff throw errors. It must not touch pitch quality, control or stamina.

### 2. Defensive decisions

Today `DefenseDecisionTree.choose_target` has perfect information and no player
attribute. We are asking for a familiarity term there:

- Add noise to the fielder's estimate of each runner's margin, scaled by `pen`
  (suggested: Gaussian, σ = 0.25 s × `pen`), so an unfamiliar fielder sometimes
  throws to the wrong base or holds the ball.
- Add `0.15 s × pen` to `catch_transfer_time` for the fielder making the play.

### 3. Catcher

For the player in slot `c`, the `catchframe` and `catchsequence` reduction above
covers framing, blocking (wild pitch / passed ball) and the battery's pitch
calling. The catcher's `throwpower` / `throwacc` / `fieldreact` reductions
already flow into the stolen-base formula.

### 4. Pitcher slot naming

A pitcher's `lineup` value is `starter`, `relief` or (in non-DH games)
`designatedhitter`, so the `"pitcher"` entries in `POSITION_SKILL_WEIGHTS` and
`THROW_DISTANCES` are never matched and pitchers field with the default weights
and a 100 ft throw. For the `p` penalty to mean anything, please map those
lineup values to the pitcher entries and read `familiarity_penalty["p"]` for
whoever is currently pitching.

### 5. Substitutions

Every position is sent for every player, so if the engine later moves players
between slots mid-game, it can read the new slot's value with no further input
from us.

## What we need back

We credit experience from `stats.fielders`. Two things there limit us today:

1. **One entry per player, keyed by his final slot.** If a player moves during
   a game we lose the earlier position. Please emit one entry per
   (player, position) actually played: the existing `"{player_id}_{position}"`
   key shape already supports it.
2. **`innings` is `outs_played // 3`,** so 26 outs reports as 8 innings and a
   reliever who gets two outs reports 0. Please add an `outs` field next to
   `innings` (keep `innings` as it is so nothing else breaks).

Also: an emergency pitcher in a DH game is keyed `"{player_id}_bench"`. That
entry should be `"{player_id}_p"`.

## Things we noticed while reading the engine

These are not part of the request, but they interact with it:

- `Player.AbilityMod` recomputes fielding, hitting and running attributes from
  the `og_` snapshot on every action. Our reading is that in-game and pregame
  injury multipliers are applied to the live attribute only, which would mean
  `AbilityMod` overwrites them on the next pitch. We did not confirm this end to
  end. If it is true, the familiarity penalty would be lost the same way unless
  it is applied inside `AbilityMod`.
- On a steal, the fielder covering the runner's **current** base takes the
  throw (the first baseman on a steal of second).
- `Error_Throw_Catch` returns its tuple with the two labels swapped.

## Suggested test cases

| Case | Expectation |
|---|---|
| Every `familiarity_penalty` value is 0 | Results identical to today for the same seed |
| Key missing from a player | Treated as all zeros |
| Shortstop slot with `pen = 1.0` vs `0.0`, same attributes, many games | Fewer outs on balls to short, more errors, some wrong-base throws |
| Same player, `speed` and batting lines | Unchanged by `pen` |
| Catcher slot with `pen = 1.0` | Fewer framed strikes, more passed balls, more stolen bases allowed |
| Pitcher with `p = 1.0` | Same pitching line distribution; worse on comebackers and pickoff throws |
