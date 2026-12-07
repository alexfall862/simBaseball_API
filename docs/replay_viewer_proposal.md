# Replay viewer: proposal after first review

Status: **Agreed and built, 2026-12-06.** Decisions: tilted layout; break
drawn closer to true (1.4 times, was 2.6); the pitch colours as shown; facesjs
in the bundle; plays named from events; team logos in the score bug; the
proposed pacing. Changes asked for on the concepts and made in the build: the
league logo sits at the bottom right at its own proportions, every icon is one
size, the umpire has a face, and the pitch-movement chip beside the mound is
gone. The images below are the original concept stills, so they still show
those four things as they were. Current frames: `npm run frames` in `viewer/`.

Follows the first look at phase 4 (see `docs/game_replay_plan.md` section 14).

## Summary

| # | What you raised | Proposed |
|---|---|---|
| 1 | The fly out looked like a ground out | Two causes. The sample was mislabelled: it was not a caught ball. And a real fly ball had no height cue. Fix both (section 1). |
| 2 | Play is too slow | Pitches at real speed, field plays at 1.5x, shorter holds. Clips come out about 40% shorter (section 2). |
| 3 | No facesjs | Faces in every player icon, in both views (section 3). |
| 4 | Pitcher/batter view: drawn bodies do not work | Drop them. An overhead view with face icons, a bat that swings properly from above, and pitch shapes that differ by type. The strike zone and pitch list stay (section 4). |
| 5 | League and team logos | League logo by level beside the score bug; home logo painted on the grass (section 5). |

---

## 1. The fly out that looked like a ground out

**What was on screen.** The clip labelled "flies out" was this play in the
engine's record: the ball dropped in centre field, the centre fielder picked
it up at 5.7 seconds and threw to second, and the batter was out there. No
catch. The animation showed what the engine recorded. The label was wrong.

**Why the label was wrong.** The play-by-play names an out by one rule: an out
on a ball hit in the air is a "fly out". That rule predates the engine
emitting play events, and it cannot tell a catch from a batter thrown out on
the bases.

**Fix A: name plays from what happened.** The view already has the events.
Use them:

| Record | Shown as |
|---|---|
| Caught in the air | Flies out to right (or "lines out", "pops out" by contact and depth) |
| Ground ball, throw to first | Grounds out, short to first |
| Ball drops, batter out on a throw | Out at second, centre field to short |
| Two outs on a ground ball | Double play, 6-4-3 |

This would also correct the v2 play-by-play text and the manifest's `result`.

**Fix B: make a fly ball look like one.** A real caught fly had little to
separate it from a ball on the grass. The ball now rises off its shadow, grows,
is tied to the shadow by a thin line, and carries its height:

![Fly ball in the air](images/replay_concepts/field-1-fly-ball-in-the-air.png)

![Fly ball caught](images/replay_concepts/field-2-fly-ball-caught.png)

**One engine question, not changed.** A batter who reaches base and is thrown
out stretching is scored by the engine as an out with no hit. In real scoring
he has a single. That is a balance decision for you.

---

## 2. Pace

Today a pitch is shown at 0.55 of real speed with long holds, and field plays
run at the engine's own times, which are themselves slower than real life (a
routine ground out takes about 5.2 seconds in the engine against about 4.1 on
a real field).

| Setting | Now | Proposed |
|---|---|---|
| Title card | 1.2 s | 0.7 s |
| Pitcher set, before each pitch | 0.7 s | 0.35 s |
| Pitch flight | 0.55x real | real speed |
| Call shown after a pitch | 1.0 s | 0.6 s |
| Field plays | 1.0x engine time | 1.5x |
| Result shown after a play | 1.5 s | 0.9 s |

Effect on the sample clips:

| Clip | Now | Proposed |
|---|---|---|
| Six-pitch strikeout | 16.8 s | 9.4 s |
| Ground out | 10.6 s | 6.6 s |
| Double | 14.5 s | 9.2 s |
| Home run | 16.5 s | 10.5 s |

The viewer keeps a speed control (0.5x, 1x, 2x) on top of this.

---

## 3. Faces

Every player icon carries his facesjs face, drawn exactly as the interface
draws it, ringed in the team colour, with the jersey number on a badge.

- The API already generates face data (`services/face_generator.py`). The view
  would carry it on each person. It is about 600 bytes a player.
- The renderer turns it into a face with facesjs and the interface's own
  mapping. That mapping is ported in `viewer/src/faces.ts`.
- **Cost:** facesjs adds about 400 KB to the bundle (22 KB today). The
  volleyball viewer carries the same.

The umpire is the one icon without a face.

![Field view with faces](images/replay_concepts/field-3-ground-ball-with-faces.png)

---

## 4. Pitcher and batter: an overhead view

No drawn bodies. The battery is shown from above: the mound at the top, the
plate at the bottom, and the pitcher, batter, catcher and umpire as icons. The
strike zone and pitch list you liked stay, in a panel on the right, and the
zone now shows the pitch arriving as well.

### Two layouts

**A. Tilted overhead (recommended).** The far end is compressed, so the plate
area is large enough for faces to read and the whole pitch still fits.

![Tilted: fastball in flight](images/replay_concepts/tilted-1-fastball-in-flight.png)

![Tilted: swing starting](images/replay_concepts/tilted-2-curveball-swing-starting.png)

![Tilted: swing and miss](images/replay_concepts/tilted-3-curveball-swing-and-miss.png)

**B. Flat overhead.** One true scale from mound to plate. It is more literal,
but the plate area is small, so the batter, catcher and umpire crowd each
other.

![Flat: fastball in flight](images/replay_concepts/flat-1-fastball-in-flight.png)

![Flat: swing and miss](images/replay_concepts/flat-3-curveball-swing-and-miss.png)

### How pitches differ by type

![Pitch types](images/replay_concepts/pitch-types-tilted.png)

Five things change with the pitch:

1. **Colour by family.** Fastballs red, sinkers and two-seamers orange,
   cutters brown, sliders and sweepers yellow, curveballs blue, changeups
   green, splitters teal. The same colour marks the pitch in the list.
2. **Shape.** The ball leaves the hand on a straight line, drawn dotted, and
   the break pulls it off that line. The gap at the plate is the break. A
   sweeper ends far from its line; a four-seamer barely leaves it. The
   sideways break is drawn 2.6 times life size so it reads at this scale.
3. **Trail.** Solid for hard pitches, dashed for breaking balls, dotted for
   off-speed, and thicker the faster the pitch.
4. **Speed.** Flight time is real: about 0.42 s for a 94 mph fastball, 0.49 s
   for an 80 mph curve.
5. **Drop.** The ball is drawn above its shadow and closes on it as it sinks.
   The zone panel shows the same pitch from the catcher's side, where the drop
   is plain. The small target beside the pitch name plots sideways movement
   against drop.

### The swing

The bat is a tapered shape seen from above. The hands travel around the
batter, from behind him, across the plate and out in front. The barrel turns
further and later than the hands: it lags early, then whips through. Faint
copies behind the bat show the sweep. On a take, the bat stays back.

### Catcher and umpire

The catcher's mitt moves to where the pitch is going and shows a ring where it
is caught. The umpire puts an arm out on a called strike. That last one is
described here but not in a still, because the sample at-bats had no called
third strike worth showing.

### What this view gives up

Height. From above, a pitch at the knees and one at the letters look alike on
the field. The zone panel carries that, which is why it stays on screen the
whole time.

---

## 5. Logos

- **League logo** beside the score bug, chosen by level: `simcbl.png` for
  college, `simplb.png` for pro. The view would carry its URL.
- **Home team logo** painted on the grass in front of the plate, as the
  volleyball court carries the home logo.
- **Team logos** could also replace the colour blocks in the score bug. Not
  drawn in these stills; say if you want it.

---

## 6. If this direction is right

Order of work:

1. Pacing and the fly-ball cue (small, in the renderer).
2. Play naming from events (API, with tests).
3. Face data and league logo in the view; facesjs in the bundle; face icons in
   the field view.
4. The overhead pitcher/batter scene, replacing the current plate scene:
   ground, icons, pitch flight by type, bat swing, catcher, umpire, zone panel.
5. Fresh reference frames and a browser check of the demo page.

## 7. Questions

1. **Layout:** tilted (A) or flat (B)?
2. **Break exaggeration:** is 2.6 times about right, or should the paths be
   closer to true?
3. **Pitch colours:** are the family colours acceptable, or do you have a
   scheme in mind?
4. **Bundle size:** is 400 KB for facesjs fine?
5. **Naming:** is "Out at second, centre field to short" the style you want
   for a batter thrown out on the bases?
6. **Score bug:** team logos in place of the colour blocks?
7. **Pace:** do the proposed clip lengths feel right on paper, or faster still?
