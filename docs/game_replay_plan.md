# Visual Game Replay: Plan

Status: **Phases 0-5 and 7 built; deployed by the owner 2026-12-06.** The interface handoff folder is built (`docs/interface-handoff/replay-viewer/`). College play-by-play is on. Phase 6 (MP4 clips, Discord) is not started. The college switch, the handoff and the later viewer changes were made after that deployment and still need deploying.
See section 14 for what was built, how to deploy it, and what the work found.

Goal: let users watch simulated baseball games, in the way the volleyball sim
(`H:\volleyball\volleyball`) lets users watch rallies: a browser viewer, a
whole-game mode, a highlight reel, and MP4 clips for Discord.

Related docs: [play_by_play_schema.md](play_by_play_schema.md) (raw and v2
play-by-play), the engine's own `PLAY_BY_PLAY_SCHEMA.md` in
`D:\BBall\BaseballGameV5\BaseballGameV5`.

---

## 1. The idea in one page

The volleyball engine simulates in space, so its replays are recordings of
coordinates the engine computed. The baseball engine does not. A ball in play
is a contact type, one of 7 directions, a depth zone and a targeted fielder,
resolved by probability tables and a scalar timing model. There are no x/y
positions, and a pitch is only "Inside" or "Outside" the zone.

So baseball replays are **dramatized**: a deterministic step turns each
recorded play into player tracks and ball flights that agree with the recorded
outcome. We are not adding a physics engine. The engine's categories and
timings are the guide; everything spatial is reconstructed.

Everything downstream of that step copies the volleyball design: a view
payload holding finished tracks, a renderer that only interpolates, the same
renderer used in the browser and for MP4s.

### Principles

1. **The engine's outcomes never change.** Engine edits only add output. See
   section 4 for the rule that enforces this.
2. **The record is the truth.** A replay never shows anything that contradicts
   the play-by-play: who fielded it, who was out, where runners ended up.
3. **The renderer never computes.** It draws tracks it is given. The browser
   and the MP4 encoder therefore cannot disagree.
4. **Same input, same replay.** All invented detail (pitch location, velocity
   noise, landing spot within a zone) comes from a seed derived from the game
   and action ids.
5. **Raw ratings never leave the API.** Display stats are derived server-side.

---

## 2. Decisions made

| Topic | Decision |
|---|---|
| Unit of replay | The pitcher/batter **matchup** (plate appearance). It holds an ordered stream of pitches, pickoffs and steal attempts, then the ball in play if there is one. |
| Views | Two. **Plate view**: strike zone, count, outs, base diamond, each pitch arriving. **Field view**: overhead field for balls in play. Steals and pickoffs also cut to the field view. |
| Edge cases | A half-inning ended by a pickoff or caught stealing is a matchup with no plate result. Intentional walks and wild pitches get a small plate-view treatment. |
| Pitch location | Keep the engine's `final_location`. The exact spot is invented from a seed, biased by pitch type and handedness. |
| Display stats | Derived for flavour: pitch velocity (falls with fatigue), exit velocity, distance, sprint time, throw speed. Shown in the viewer and clips only. Not aggregated, no leaderboards. |
| Fog-of-war | Accepted. Working ratings out from watching games is scouting. No special handling at any level. |
| Runner identity on steals/pickoffs | Exact, from the engine, not inferred. |
| Playback modes | Jump to a matchup from the play-by-play feed; whole game; per-game highlight reel (scoring plays, strong defensive plays, high-leverage pitching). |
| Levels and retention | Unchanged: MLB only, current season, pruned by the season archive. College may be switched on later (section 11). |
| Look | Faces, poses and a broadcast score bug from the first version, matching volleyball. |
| Field | One standard field for every team. |
| Choreography | Written in **Python, in this API**. Tracks are generated on request and cached, never stored. |
| Renderer and clips | TypeScript, in a `viewer/` folder in this repo, with a small Node service deployed beside the API. |
| Storage | Play-by-play is compressed on write. Existing rows are backfilled. |
| Jersey numbers | Generated, stored, and choosable by the organisation's user (section 9). |
| Logos | A `logo_url` on each team, seeded from the interface's logo map (section 10). |
| Engine edits | Made directly in `D:\BBall\BaseballGameV5`, output-only. |

---

## 3. Architecture

```text
Engine (Python)            adds output-only fields to each play-by-play action
   |
API ingestion              keeps the fields the viewer needs, compresses, stores
   |
API view builder           matchup manifest, display stats, plate + field choreography
   |                       -> view payload (finished tracks, teams, options)
   +--> Browser            vendored renderer bundle draws the payload on a canvas
   +--> Node clip service  same renderer, node canvas + ffmpeg -> MP4 -> Discord
```

Only the Python API reads the database. The Node service asks the API for view
payloads.

### What is reused from volleyball

| Volleyball piece | Use here |
|---|---|
| Replay shape (player keyframes, parabolic ball segments, anchors) | Adopted nearly as is |
| `interpolate.ts` | Ported |
| Clip timeline (hold on the result, slow-motion repeat) | Ported |
| Faces, score bug, fonts, team colours | Same approach; baseball already generates facesjs 4.3.3 faces in `services/face_generator.py` and teams have `color_one/two/three` |
| Vendored bundle + reference frames handed to the interface | Same process |
| `@napi-rs/canvas` + ffmpeg rendering, sound | Same approach in the Node service |
| Court drawing, poses | New (field, plate scene, baseball poses) |

---

## 4. Engine changes (output-only)

### The rule

The engine uses one global seeded random generator. Any added random draw
shifts every later outcome in that game. Therefore:

- New fields are computed only from values the engine already holds.
- No new calls to `random` anywhere, including inside diagnostics.
- All jitter is done by the API with its own seed.
- **Check:** run a fixed set of seeded games before and after each engine
  change and require identical box scores and play-by-play outcomes.

Note: the existing timing diagnostics block in `defense.py` draws a runner
variance value when enabled, so it is not neutral today. The new timing output
must not copy that.

### Additions (existing keys stay untouched)

All additions are new keys, so the API's current parsers keep working.

1. **`Play_Events`** on every ball in play, steal and pickoff: an ordered list
   of structured steps replacing the English strings in `Defensive Actions`.
   Each step: sequence, type (`fielded`, `catch`, `throw`, `receive`, `tag`,
   `force`, `out`, `safe`, `error`, `hold`), fielder id and position, target
   base, runner id, and the time in seconds from contact where the engine
   knows it.
2. **Timings on every ball in play**, not only the hit path: ball travel,
   reaction, reach, retrieval, each throw time, and each runner's time to the
   base they were heading for.
3. **Runner movement per action:** for each runner, the base before and after,
   and whether they were out. This covers steals, pickoffs, wild pitches and
   tag-ups exactly.
4. **`Viz` block per action:** `final_location`, batter and pitcher
   handedness, effective throw power, effective batter power, batter speed.
   These exist today inside `Interaction_Data`, which the API strips.

### To confirm while doing this

- How an intentional walk is recorded (it has no pitch).
- How a wild pitch or passed ball records runner movement.
- The full list of `Defensive Outcome` values (still open in
  play_by_play_schema.md section 5).

---

## 5. Storage: compression

Measured on the engine's sample game (219 actions):

| Per game | Plain JSON | zlib |
|---|---|---|
| Stored today | 341 KB | 8.5 KB |
| With the new fields | 396 KB | 13 KB |

Timing for one game: compress 2.8 ms, decompress 0.6 ms, JSON parse 3.4 ms.
The parse already happens on every read today, so the added read cost is the
0.6 ms, and the database returns about 30 times less data.

### Implementation

- **Column:** add `play_by_play_z MEDIUMBLOB` to `game_results`.
- **Codec:** `services/pbp_codec.py` with `encode(actions) -> bytes` (JSON,
  zlib, short version header) and `load_pbp(row) -> list`, which reads
  whichever column is populated.
- **Write:** `_prepare_result_json` in `services/game_payload.py` writes the
  blob and leaves `play_by_play_json` NULL.
- **Read:** the read sites in `games/__init__.py`, `services/analytics.py`
  and `services/game_export.py` select both columns and call `load_pbp`.
- **Filters and archive:** `IS NOT NULL` checks and the NULL-out statements in
  `services/season_archive.py` cover both columns.
- **Backfill:** a batched script compresses existing rows. Season 1 is already
  archived, so this is the retained MLB playoff games.
- **Ingestion keeps more:** stop stripping `Pre_R1/R2/R3`, `Timing_Diagnostics`
  and `Catch Probability`; keep the new `Play_Events` and `Viz`. Still strip
  `Interaction_Data` and `At_Bat_Modifiers`.
- **Export allowlist:** `services/pbp_normalize.py` keeps blocking ratings. The
  effective ratings in `Viz` are read only by the view builder and never
  exported.
- **Tests:** round-trip, legacy text row, archive behaviour.

Cost: SQL can no longer look inside the play-by-play. Nothing does today.

---

## 6. View builder (Python)

### Manifest

`GET /games/<id>/replay-manifest`: the game's matchups in order, built on the
existing `group_at_bats` in `services/pbp_normalize.py`. Each entry: sequence,
inning and half, batter, pitcher, result, score after, and highlight tags and
score.

### View

`GET /games/<id>/replay/<matchup_seq>/view`: everything the renderer needs,
in the same spirit as volleyball's `/replay/:Set/:Rally/view`:

```text
{ viewVersion,
  game, matchup,                       ids and context
  teams:   [home, away] each { id, name, abbrev, colors, logoUrl },
  people:  batter, pitcher, fielders, runners each { id, name, jersey, face },
  beats:   ordered list, one per action:
           { kind: pitch | pickoff | steal | intentional_walk | in_play,
             scene: plate | field,
             count/outs/bases before and after,
             display: { velocityMph, pitchType, exitVelocityMph, distanceFt, ... },
             tracks: { players: keyframes, ball: segments, anchors } },
  options: score bug, caption, outcome call,
  playback: { width, height, fps, speeds, holds } }
```

Responses are cached. Tracks are regenerated when `viewVersion` changes.

### Display stats

One module, `services/replay_display.py`, converts effective ratings to
display numbers with seeded per-event noise. Constraints:

- Velocity uses the engine's effective throw power, so it falls as the pitcher
  tires, and depends on pitch type.
- Exit velocity and distance must agree with the recorded depth zone. A home
  run clears the fence; a `shallow_of` fly does not travel 400 feet.
- Sprint and throw times come from the engine's own timings where emitted.

### Plate choreographer

Per pitch: release, flight to a seeded location consistent with
`final_location` and the call (a framed strike sits just off the edge), break
shape by pitch type, and the batter's take, swing, miss or foul.

### Field choreographer

Per field beat:

1. Map direction and depth zone to a landing point on the standard field, with
   seeded spread inside the zone.
2. Start fielders at standard positions; start runners on their recorded bases.
3. Build the ball's flight from contact type, air or ground, and travel time.
4. Walk the engine's `Play_Events`: route the fielder to the ball, then each
   throw as a ball segment to the covering fielder at the recorded base.
5. Move each runner along the basepaths to their recorded end state.
6. Fit timing to the outcome. Where the engine gives times, use them. Where
   the engine decided out or safe by probability, adjust the visual timing so
   the picture agrees with the call.

Covered cases: fly outs, ground outs, hits by base count, errors, double and
triple plays, tag-ups and sacrifice flies, home runs, steals, caught stealing,
pickoffs, wild pitches.

---

## 7. Renderer and Node service (`viewer/`)

```text
viewer/
  packages/field-view/   drawing: plate scene, field scene, score bug, faces, poses
  packages/replay/       interpolation and clip timeline (ported from volleyball)
  packages/clips/        node canvas + ffmpeg MP4 encoder, sound
  service/               small Node HTTP service: render a matchup or a reel
  handoff/               built browser bundle, types, fonts, reference frames
```

- Fixed 960 x 540 drawing size, scaled with CSS, as in volleyball.
- Every frame is drawable on its own, so scrubbing works in any order.
- Reference frames and a browser comparison page guard against drift between
  the server render and the interface.
- The interface (`simsn-interface-v2`) vendors the bundle; it does not redraw
  anything itself.

---

## 8. Playback modes and highlights

- **Matchup:** deep link from the play-by-play feed; play, pause, scrub, speed,
  step to next pitch.
- **Whole game:** matchups chained with quick cuts and inning cards.
- **Highlight reel:** the manifest filtered and ranked.

Highlight scoring, all from recorded data:

| Kind | Source |
|---|---|
| Scoring plays | Runs scored on the action |
| Defensive plays | Low `Catch Probability` that became an out; double and triple plays; outfield assists |
| Leverage | A static win-expectancy table keyed by inning, half, outs, bases and score margin; the swing in win expectancy across the matchup |

The win-expectancy table is new. Nothing in the engine or API has one.

---

## 9. Jersey numbers

- Two columns on players: `jersey_number` (the number worn, visible) and
  `preferred_jersey_number` (hidden from users, nullable).
- At generation, a share of players get a preferred number (share is tunable);
  the rest have none.
- **Every roster move assigns a number automatically**: signing, trade,
  promotion, demotion, draft, waiver claim. If the player has a preferred
  number and it is free on the new team, they take it. Otherwise they get a
  random free number.
- Unique within a team at that level.
- The organisation's user can change a player's worn number to any free one.
  The hidden preference is not changed by that.
- One-off script assigns numbers to all existing players.

---

## 10. Logos

- Add `logo_url` to `teams`.
- Seed once from `BaseballLogos` (pro) and `CBLLogos` (college) in
  `D:\simsn-interface-v2\src\_constants\logos.tsx`, matching on team
  abbreviation. The script reports abbreviations that do not match.
- URLs point at the existing CDN (`https://calebrose.io/simfba-logo-cdn`).
  This is how volleyball handles team logos: a URL on the team row.
- One league logo file is kept locally and used when a team logo fails to
  load.

---

## 11. College (optional, later)

Switching college play-by-play on is a level check at ingestion.

| In-season peak | Games | Plain JSON | Compressed |
|---|---|---|---|
| MLB (162 games, 30 teams) | ~2,430 | ~0.95 GB | ~32 MB |
| College (310 orgs x 50 games, before postseason) | ~7,750 | ~3.1 GB | ~100 MB |

With compression in place college costs about 100 MB in season and returns to
zero at archive. The engine already returns play-by-play for every level, so
there is no engine cost.

---

## 12. Phases

Each phase is usable on its own.

| # | Phase | Delivers | Depends on |
|---|---|---|---|
| 0 | Groundwork | Compression and backfill; ingestion keeps the needed fields; `logo_url`; jersey numbers | none |
| 1 | Engine output | `Play_Events`, timings, runner movement, `Viz`; seeded before/after check | none |
| 2 | Manifest and plate view data | Manifest endpoint, display stats, plate choreographer, view endpoint | 0, 1 |
| 3 | Field view data | Field choreographer for all covered cases | 1, 2 |
| 4 | Renderer | Plate scene, field scene, score bug, faces, poses; reference frames; interface bundle | 2 (plate), 3 (field) |
| 5 | Modes and highlights | Whole game, highlight scoring and reel | 4 |
| 6 | Clips | Node service, MP4, Discord posting | 4 |
| 7 | College | Level switch | 0 |

Phases 0 and 1 can run in parallel. The renderer's plate scene can start as
soon as phase 2 produces a payload.

---

## 13. Risks

- **The picture will expose engine shortcuts.** Throw distances are a fixed
  table per position, ball travel has only a few distinct values, and outs are
  decided by probability before timing. The field choreographer must fit the
  picture to the outcome, and some plays will look closer or less close than
  the engine's numbers imply.
- **The engine's `pbp_sample.json` is not representative.** It was generated
  with an empty defensive alignment, so the pitcher fields nearly everything.
  Development needs games simulated with the real alignment tables.
- **Display stats become quotable.** They are flavour only and are not stored,
  so a formula change alters what an old game shows. `viewVersion` records
  which formula produced a view.
- **Old games have no new fields.** Games ingested before phase 1 lack
  `Play_Events` and `Viz`; the retained season 1 playoff games will not be
  replayable unless a fallback choreography from the old strings is written.

---

## 14. Built so far (phases 0 to 3)

### Phase 0, in this repo

| Piece | Where |
|---|---|
| Compression codec, public / internal read views | `services/pbp_codec.py` |
| Write path, ingestion keeps replay fields | `services/game_payload.py` (`_trim_play_by_play`, `_prepare_result_json`, both result INSERTs) |
| Readers switched to the codec | `games/__init__.py`, `services/analytics.py`, `services/game_export.py` |
| Archive clears both columns | `services/season_archive.py` |
| Jersey numbers | `services/jersey_numbers.py`, `POST /transactions/jersey`, `jersey_number` on `/orgs/<abbrev>/roster` |
| Logo seed data | `seeding/team_logos.json` |
| Migration | `migrations/game_replay_phase0.sql` |
| Migration and one-off steps | `scripts/game_replay_phase0.py` |
| Tests | `tests/test_game_replay_phase0.py` |

Differences from the plan above:

- Jersey numbers live in a `player_jersey` table, not columns on
  `simbbPlayers`. Roster queries select every player column, which would have
  exposed the hidden preference.
- Roster moves are written from too many places to hook one by one, so numbers
  are reconciled: after every successful `/transactions/*` write, and before
  each batch of games is built. A move made by another route (draft, free
  agency, waivers, rollover) gets its number at the next of those two moments.
- 75% of players have a preferred number, weighted to 1-5, round tens, doubles
  and 0 / 00.
- On a move a player takes the first of these that is free on the new roster:
  the number he wears if a user chose it, his preferred number, the number he
  wears, a random number.
- The compressed column keeps the engine's whole action list, diagnostics
  included (`Interaction_Data`, `At_Bat_Modifiers`). The codec hides them from
  every public reader. This replaces the duplicate the engine put inside the
  boxscore, which is no longer stored (see "Found along the way").
- National (WBC) teams get no logo: their abbreviations collide with pro teams
  (COL is both Colombia and Colorado).

### Deploying phase 0

1. Back up the database.
2. `python scripts/game_replay_phase0.py migrate --apply`
3. Deploy the code. **The migration must come first**: the result INSERT and
   every play-by-play reader name `game_results.play_by_play_z`.
4. `seed-logos --apply`, `backfill-pbp --apply`, `assign-jerseys --apply`,
   `slim-boxscores --apply` (any order; each is a dry run without `--apply`).

`slim-boxscores` handles rows stored before the boxscore change (all of
season 1). It moves the copy of the action list that sits inside
`boxscore_json` to a new column, `play_by_play_archive_z`, compressed, and
rewrites the boxscore without it. **No endpoint reads the archive column**, so
archived games show exactly what they showed before: no play-by-play, no
linescore, the same batting and pitching lines. Each row is verified before it
is written. Checked on the rehearsal database: an archived-style game returned
byte-identical boxscore, raw and v2 play-by-play output before and after, and
its boxscore went from 803 KB to 21 KB plus a 52 KB archive.

### Phase 1, in the engine (`D:\BBall\BaseballGameV5`)

New keys on every play-by-play action, documented in the engine's
`PLAY_BY_PLAY_SCHEMA.md`: `Play_Events`, `Runner_Moves`, `Play_Timing`, `Viz`.
Edits are in `Action.py`, `defense.py` and `Steals.py` and add no random draws.

Check performed: 150 seeded games on a real MLB payload
(`engine_payload_sample.json`), committed engine against edited engine. Every
game was byte-for-byte identical once the four new keys were removed.

### Measured

- One real MLB game: 54 KB compressed play-by-play (everything kept) plus a
  21 KB boxscore. Before: about 340 KB of play-by-play text plus an 836 KB
  boxscore.
- Jersey reconcile: 7 s for the first league-wide run (29,158 players), 0.4 s
  league-wide when nothing moved, a few ms for one organisation.
- Logos: 492 of 505 teams matched. Unmatched: the 13 national teams.

### Phase 2, in this repo

| Piece | Where |
|---|---|
| Display stats (velocity, exit velocity, distance, home-to-first) | `services/replay_display.py` |
| Plate view: pitch location, movement, release, batter action | `services/replay_plate.py` |
| Matchup grouping, manifest, view payload, DB loading | `services/replay_view.py` |
| Endpoints | `games/__init__.py` |
| Tests, and one real game as a fixture | `tests/test_replay_view.py`, `tests/fixtures/replay_game.pbz` |

```
GET /api/v1/games/<game_id>/replay-manifest
GET /api/v1/games/<game_id>/replay/<n>/view        n = matchup number, from 1
```

Both are public and cached for five minutes. 404 `not_retained` means the game
has no stored play-by-play (never stored, or pruned by the archive); 404
`not_found` means no such game or matchup.

- **Manifest:** every matchup with batter, pitcher, result, description, outs,
  score after, pitch count and tags (`scoring`, `home_run`, `strikeout`,
  `double_play`, `baserunning`, `error`). Matchups are the same groups as the
  v2 play-by-play's at-bats.
- **View:** teams (colours, logo), people (name, jersey number, position), the
  defence, the strike zone, and `beats`. A beat is a pitch, a steal, a pickoff
  or an intentional walk, with counts, outs, bases and score before and after.
  - A pitch beat has `pitch`: type, velocity, call, in or out of the zone,
    location, release point, break, flight time and a 7-point path, plus what
    the batter did. Catcher's view, in feet.
  - A pitch put in play also has `in_play`: result, display stats, direction,
    depth, the engine's fielding events and its times.
  - `field_tracks` is null on every field beat until phase 3.
- **No ratings leave the API.** A test scans every view of the fixture game for
  rating keys.
- Games stored before the replay fields existed still build: pitch location
  falls back to the call, and runner detail is absent.
- Sizes on the rehearsal database: manifest 26 KB in 82 ms, a view 8 KB in 26 ms.

### Phase 3, in this repo

| Piece | Where |
|---|---|
| Field choreographer: balls in play, steals, pickoffs | `services/replay_field.py` |
| Wired into the view (`field_tracks`, `field`) | `services/replay_view.py` |
| Tests | `tests/test_replay_view.py` |

Every field beat now carries `field_tracks`:

```text
{ duration_ms,
  players: [ { player_id, role, keyframes: [ { t_ms, x, y, state } ] } ],
  ball:    [ { kind, from_ms, to_ms, from: [x,y,z], to: [x,y,z], vz0, gravity } ],
  anchors: [ { t_ms, label, base?, runner_id?, player_id? } ] }
```

- Feet, home plate at the origin, +y to centre field, +x to the first-base
  side. Milliseconds from contact. The view's `field` block gives the bases,
  mound, fence and standing positions so the renderer can draw the park.
- `players` is all nine fielders plus the batter and every runner. Roles are
  the fielding position, `batter` or `runner`. States: `ready`, `run`, `field`,
  `throw`, `catch`, `error`, `slide`, `safe`, `out`, `score`.
- `ball` segments are parabolas (`z = z0 + vz0*t - gravity*t^2/2`) or, with
  `gravity: 0`, straight rolls. Kinds: `hit_air`, `hit_ground`, `throw`,
  `carry`, `loose`, `pitch`. Between segments the ball rests where the last
  one ended.
- `anchors` mark contact, catch, fielded, throw, out, safe, error, home_run.

What is taken from the engine and what is fitted:

- **Taken:** who fields the ball and when; each throw's thrower, receiver, base,
  duration and result; where every runner ends up; tag-ups.
- **Invented:** the landing spot inside the recorded zone (shared with the
  display stats, so the distance shown is where the ball lands), fielders'
  starting positions, routes.
- **Fitted to the result:** a runner who is out reaches the base just after
  the ball; a runner who is safe reaches it before. A safe runner finishes by
  the time the defence has the ball under control.
- **Steals:** the throw goes to whoever normally covers the base being stolen.
  The engine records the fielder at the base the runner left.
- Engine times that are not believable are replaced by an estimate (it reports
  a 999-second throw for a fielder with no arm strength).
- Games stored before the engine emitted play events have `field_tracks: null`.

Tests assert, over every field beat of the fixture game: all nine fielders
present, times in order, the ball in one place at a time, every runner ending
where the record says, outs arriving after the ball and safes before it, a
caught fly meeting the fielder's glove at the catch, a home run clearing the
fence. On the rehearsal database all 75 views of a game built, averaging 8 KB
and 22 ms, with tracks on all 65 field beats.

### Phase 4, in `viewer/` (in progress)

A TypeScript package, `simbb-field-view`, that draws the view payload on a
canvas. See `viewer/README.md` for use and commands, and
`docs/replay_viewer_proposal.md` for the review that reshaped it.

- **Battery scene** (`battery.ts`): pitcher against batter from a tilted
  overhead. Pitcher, batter, catcher and umpire are facesjs icons of one size.
  A pitch travels in its family's colour, trail style and shape (sideways
  break drawn 1.4 times life size), at real speed. The bat swings from above:
  the hands travel around the batter and the barrel turns further and later.
  The strike zone, with the pitch arriving in it, and the pitch list sit in a
  panel on the right.
- **Field scene** (`field.ts`): overhead, camera framed per play, face icons,
  and a ball in the air that rises off its shadow and shows its height.
- **Score bug** (`bug.ts`): team logos, score, inning, bases, outs, count and
  the pitcher's pitch count. The bottom bar carries the league logo.
- **Pacing** (`timeline.ts`): pitches at real speed, field plays at 1.5 times
  the engine's clock, short holds. A six-pitch strikeout is 9.4 s.
- **Faces and logos** (`faces.ts`, `assets.ts`): the view carries face data;
  the renderer draws it with facesjs and the interface's own mapping.
- Bundle: 353 KB, one ES module (facesjs is most of it), with declarations.
- Tests (9), and frames rendered server-side and checked by eye.
  **`loadAssets` and `playMatchup` have not been run in a real browser yet.**

API changes that came with it (view version 2):

- `people[].face` and `umpire.face`: facesjs face data, generated as the
  interface's faces are, with the team's jersey style.
- `league`: college or pro by level, with its logo URL.
- `matchup.pitcher_pitches_before`, for the pitch count.
- **Plays are named from the engine's events**, not from the old rule that
  called every out on a ball in the air a fly out. `beat.text`,
  `in_play.text`, and the manifest's `play` and `description` use it:
  "Grounds out, short to first", "Out at second, center field to short",
  "Double play, short to second to first", "Flies out to right field".
- **The v2 play-by-play feed uses the same names.** The naming lives in
  `services/pbp_normalize.py` (`play_text`). Each at-bat gains `play`, and its
  `description` reads "Batter: Play." when the engine recorded events. The v2
  endpoints now build from the full stored record; the normalizer's allowlist
  still decides what comes out, and it gained only `Play_Events` and
  `Runner_Moves` (ids, positions, bases, times, results). A test feeds it a
  game with ratings in and checks none come out. The `result` value is
  unchanged, so a ball that dropped with the batter thrown out still has
  `result: "flyout"` beside its correct `play`. Games stored before the engine
  emitted events keep the old wording.
- **Fonts:** Barlow Condensed SemiBold, Bold and ExtraBold (SIL OFL) ship in
  `viewer/fonts/`, registered under the same family names in the browser
  (`loadFonts`) and on the server, so text has the same widths everywhere.

- **Checked in a real browser.** `npm run browser-check` drives the demo page
  in headless Chrome or Edge: fonts, faces and logos load, a reel plays and
  advances on its own, pause, scrub and speed work, and the full and condensed
  games play. Its first run found a real bug (faces used a Node-only facesjs
  call); the browser now draws faces the way the interface does.
- Later visual changes: the home logo is painted in centre field in the field
  view (not in front of the plate), and baselines start at the batter's box.

### Interface handoff (end of phase 4)

`docs/interface-handoff/replay-viewer/`, laid out like the volleyball one and
rebuilt by `npm run handoff` in `viewer/`:

- `simbb-field-view.js` (one ES module, about 380 KB), `simbb-field-view.d.ts`
  and `types/`.
- `fonts/`: the three Barlow Condensed files and their licence.
- `GameReplay.tsx`: a React component with highlights, condensed and full
  modes, start-at-matchup, play, pause, scrub and speed. The build typechecks
  it, strict, against the shipped declarations.
- `README.md` for the interface team: setup, the three routes, which games
  have a replay, the rules that keep it identical, troubleshooting.
- `reference/`: one matchup's view, seven frames drawn on the server, and
  `compare.html`. The build runs the comparison in a real browser: 0.8% to
  1.5% of pixels differ, all of it antialiasing on the edges of text and
  shapes. Under 2% counts as a match.

The component is meant for a Replay tab on the game and box score page
(`BaseballBoxScoreModal.tsx`), and can start at one matchup from a
play-by-play row.

### Phase 7: college play-by-play (on)

- `PBP_STORAGE_BY_LEVEL` in `services/game_payload.py`: MLB stores the full
  record and a slim boxscore; college (level 3) stores a lean record (the two
  diagnostic blocks dropped, everything the replay needs kept) and no
  boxscore JSON. The minors store nothing.
- **Size:** 24.8 KB a college game, about 190 MB for a 7,750-game season,
  cleared at archive. That is more than the 100 MB estimated in section 11,
  because the engine's new replay fields were not in that sample.
- The box score endpoint, for a game with play-by-play and no boxscore JSON,
  takes hits from the batting lines and errors from the fielding lines. This
  fallback has not been run against real line rows: the rehearsal copy holds
  none.
- College views carry the college league logo.
- **College is treated as MLB is** for play-by-play and highlights (owner's
  decision, 2026-12-06; the minors stay off, there is no demand):
  - The bulk export (`/games/export/play-by-play`) covers both, with an
    optional `league_level=9` or `3`.
  - The season archive clears regular-season play-by-play for both and keeps
    postseason games for both. The minors (levels 4-8) are cleared entirely.
    Before this, college was cleared with the minors.
  - The one internal difference: college stores the lean record, so the
    engine's two diagnostic blocks are not kept for college games.

### In the interface (`D:\simsn-interface-v2`, uncommitted)

- `src/_vendor/simbb-field-view/` (bundle and types) and
  `public/simbb/fonts/`.
- `src/components/Schedule/BaseballSchedule/BaseballGameReplay.tsx`: the
  handoff component restyled with the design-system buttons, with an
  `actionId` prop that starts the full game at a play-by-play at-bat.
- `BaseballBoxScoreModal.tsx`: a **Replay** tab, and a **Watch** link on each
  row of the Play-by-Play tab.
- `TechDocs/baseball/replay-viewer.md`.
- Checked: the TypeScript check shows the same 4 errors as before the change
  (none in these files), and a production build to a scratch folder succeeds
  with the viewer in its own lazily loaded chunk (348 KB). Not run in the
  signed-in app.

### Phase 5: whole-game playback and highlight reels

API (`services/replay_highlights.py`, `services/replay_view.py`):

- Every manifest entry now carries `score_before`, `bases_before`,
  `win_probability_home` (before and after), `win_probability_swing` and
  `highlight_score`, and more tags: `go_ahead`, `walk_off`, `great_catch`,
  `outfield_assist`, `big_strikeout`, `high_leverage`.
- `GET /api/v1/games/<game_id>/replay-highlights?limit=12`: every matchup that
  scored or reached the highlight threshold, the best `limit` by score, in
  game order, each with its `rank`.
- **Win expectancy is a small static model**, not a table fitted to this
  league: run expectancy for the bases and outs, and a normal spread for the
  runs still to come. It ranks plays; it is not a stat to publish.
- Highlight score: 100 times the swing in win expectancy, plus 6 a run, and
  bonuses for a go-ahead run (10), a walk-off (30), a home run (12), a double
  play (10), an outfield assist (10), a catch the engine rated 35% or less
  (6 to 27) and a strikeout that moved the game (4). Threshold 14. All of it
  is in one function and easy to retune.
- In the test game (7-5): 10 highlights of 75 matchups, covering all 12 runs.
- The v2 feed's `result` is now `out`, not `flyout`, when a ball in the air
  was not caught and the out was made on the bases.

Viewer:

- `gameSequence(entries, teams, mode)` lists what to play. `full`: every
  pitch. `condensed`: the deciding pitch or play of every matchup.
  `highlights`: the reel, deciding pitch or play only.
- `playGame(canvas, { items, loadView, final })` plays the list on one canvas,
  fetching each view as it arrives and the next ahead of time.
- Cards: the inning and score at each half-inning in a game; where the game
  stood before each highlight; the final score at the end.
- A matchup can start at any beat (`startBeat`); skipped pitches still show on
  the strike zone and in the count.
- The demo page plays the bundled reference game in all three modes.

### Engine bug fixes (2026-12-06, change outcomes)

Asked for after the findings below. Unlike the phase 1 edits, these change
results, so seeded games no longer reproduce older runs.

1. **Lost batters and runners** (`defense.py`, `_settle_runners`). At the end
   of a fielding play every runner who is not out is put on a legal base. A
   batter who had not quite reached first takes first, pushing any forced
   runners up. Two runners who ended on one base no longer overwrite each
   other: the trailing runner holds a base back.
2. **Steals into an occupied base** (`Steals.py`). A runner no longer attempts
   to steal a base another runner holds.

Effect, 400 seeded games of one matchup, both teams combined, per game:

| | Before | After |
|---|---|---|
| Runs | 9.87 | 11.10 |
| Singles | 13.43 | 12.94 |
| Double plays | 1.42 | 1.84 |
| Steal attempts | 2.23 | 2.00 |
| Runners lost (120 games) | 568 | 0 |

Scoring rises about 12% on this matchup, because roughly four batters a game
who used to vanish now stay on base. The matchup is one real MLB payload with
several slow runners, so the league-wide effect may be smaller. Balance will
need another look.

### Found along the way

1. **`boxscore_json` held a second copy of the play-by-play. Fixed for new
   games.** The engine's `boxscore.stats.playbyplay` is the same list it
   returns as `play_by_play`, and the API stored the boxscore verbatim: about
   800 KB per MLB game, kept after the season archive. New games drop that
   copy and keep all of its data in the compressed column instead. Two
   consequences: the diagnostics now leave with the play-by-play at archive
   (before, they survived by accident inside the boxscore), and **existing
   rows are untouched**, so season 1's boxscores still carry their copy. That
   copy is the only place season 1's regular-season play-by-play still exists.
2. **The engine dropped runners. Fixed** (above).
3. **A steal attempt can be followed by a pitch in the same action** (rare,
   not changed): the action carries `Is_StealAttempt` and a pitch result
   together. The view shows it as two beats.
4. **A caught fly ball did not always retire the batter. Fixed** (asked for
   2026-12-06). On a fly with a long hang time the engine had already moved
   the batter off home before the catch, then looked for "the runner at home"
   to call out and found nobody. In 120 seeded games this happened on 50 of
   1,618 caught flies; in 3 the batter ended up safe on second. The batter is
   now found by where he started (`defense.py`). After the fix: 0 of 1,644,
   and scoring on the test matchup is unchanged (11.07 runs a game against
   11.10).

### Phase 6: clips and Discord (built 2026-12-06, not yet deployed)

Operator's guide: `docs/discord_and_clips.md` (environment variables, the bot, the one-time
move of the Coolify resource to Docker Compose).

- **Clip service** (`viewer/service/`, image from `viewer/Dockerfile`, 605 MB): `POST /clips`
  takes a list of matchups (`game_id` + `n`, or an inline view), fetches each view from the
  API, draws it with the same renderer the interface uses and pipes frames to ffmpeg. Silent
  H.264 MP4. Measured in the container: a trimmed home run is about 9 s and 150 KB; four
  plays 33 s, 470 KB, rendered in under 6 s.
- **API side**: `services/clip_client.py`, `services/discord_client.py` (REST only, modes
  off / dry_run / live), `services/discord_posts.py` (`post_home_runs`, `post_weekly_reel`,
  the `discord_posts` idempotency table, created on first use), scheduler jobs
  `discord_home_runs` and `discord_weekly_reel`.
- **What is posted**: after a subweek, the best home runs (up to 10, 80 s) per league; after
  a week, the plays of the week (10 plays, at most two from one game, 120 s). MLB and college
  go to separate channels. Each line links to `/mlb/game/<id>/replay/<n>` or
  `/collegebaseball/game/<id>/replay/<n>` when `PUBLIC_SITE_URL` is set.
- **Interface**: the box score modal is replaced by a routed page (`BaseballGamePage.tsx`,
  routes `/mlb/game/:gameId[/plays|/replay[/:matchup]]` and the same under
  `/collegebaseball/game/`), so those links land on the play.
- **Old games**: a ball in play with no fielding data (anything simulated before the phase 1
  engine output) shows a result card instead of the field.
- **Verified**: both images build; the clip container renders on Linux; a dry run against the
  rehearsal database selected, rendered and logged all four posts (MLB and college, home runs
  and reel) with nothing recorded. **Not verified**: a live post (no token configured yet),
  the Compose stack on Coolify, the routed page inside the signed-in interface.

### News cards and admin routing (built 2026-12-06, not yet deployed)

The user approved the card look and asked for slump cards and for routing to live in the
admin panel instead of `DISCORD_CHANNELS`. Built:

- **Cards**: `viewer/service/cards.ts` (drawn by the clip service, `POST /cards`), data and
  rules in `services/discord_cards.py`. Hitters and pitchers of the week, slumping hitters and
  rough weeks on the mound, hot and cold teams, MLB standings with playoff odds, signing cards
  and a round-up, commitment cards (4 and 5 stars by default) and a commitments-this-week
  round-up, class rankings by each school's best five. The rules are listed in
  `docs/discord_and_clips.md`.
- **Routing and settings**: `services/discord_config.py` (tables `discord_routes`,
  `discord_settings`, `discord_posts`, created on first use), `admin/routes_discord.py`, admin
  area Discord (`admin/static/admin/js/features/discord/`). Fourteen messages, each with its own
  on/off and channel or thread; mode and thresholds are settings. `DISCORD_CHANNELS` is gone.
- **One job**, `discord_post`, replaces the two earlier ones: it posts whatever is due.
- **Verified** on the rehearsal database in dry-run mode: every message selected, drew and
  logged (34 images), with synthetic box-score lines inserted and rolled back because that
  copy has none; the admin page loaded, saved settings and ran a post in headless Chrome; the
  bot token was accepted by Discord. **Not verified**: a live post. The bot is not yet in any
  server, so no channel could be chosen.
- Samples from that run are in `docs/images/card_concepts/` (the weekly stat lines in them are
  synthetic).
