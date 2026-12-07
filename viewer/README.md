# simBaseball replay viewer

Draws the API's matchup view payload on a canvas. One renderer for the browser
and for server-side clips, so they cannot look different.

See `docs/game_replay_plan.md` for the whole design. This folder is phase 4.

## What it draws

`GET /api/v1/games/<game_id>/replay/<n>/view` returns one matchup (a pitcher
against a batter) with every position and number already worked out. The
renderer only interpolates and draws. It computes nothing about the game.

- **Battery scene:** the pitcher against the batter from overhead, tilted so
  the plate end is large. Pitcher, batter, catcher and umpire are facesjs
  icons, all one size. Each pitch travels in its family's colour and shape; the
  bat swings from above. A panel on the right holds the strike zone, with the
  pitch arriving in it, and the list of pitches.
- **Field scene:** the park from overhead for balls in play, steals and
  pickoffs, with a camera framed on that play. A ball in the air rises off its
  shadow and shows its height.
- **Score bug** (team logos, score, inning, bases, outs, count, pitch count)
  and a bottom bar with the league logo.

## Use

```ts
import { loadAssets, loadFonts, playMatchup } from './simbb-field-view.js';

await loadFonts('/simbb/fonts');            // once per page: the three .ttf files in fonts/
const view = await (await fetch(`${API}/api/v1/games/${gameId}/replay/${n}/view`)).json();
const assets = await loadAssets(view);      // faces and logos; await before the first frame
const player = playMatchup(canvas, view, { assets, onTime: (t, total) => {/* progress */} });
player.play();          // pause(), seek(ms), setSpeed(0.5), nextBeat(), prevBeat(), destroy()
```

- The canvas is drawn at 960 x 540. Scale the element with CSS
  (`width: 100%; aspect-ratio: 16 / 9`); do not change its drawing size.
- Put controls outside the canvas. The canvas already carries the score bug.
- For a custom player or an encoder: `matchupTimeline(view)`,
  `prepare(view, timeline)` and `drawFrame(ctx, prepared, tMs)`. Every frame
  stands alone, so any time can be drawn in any order.
- `view.prev` / `view.next` are the neighbouring matchup numbers.
  `GET /api/v1/games/<game_id>/replay-manifest` lists every matchup.
- A game with no stored play-by-play answers 404 `not_retained`.

## A whole game, or its highlights

```ts
import { finalCard, gameSequence, loadFonts, playGame } from './simbb-field-view.js';

const manifest = await getJson(`${API}/api/v1/games/${gameId}/replay-manifest`);
const reel = await getJson(`${API}/api/v1/games/${gameId}/replay-highlights`);

// 'full': every pitch.  'condensed': the deciding pitch or play of every matchup.
// 'highlights': the reel, deciding pitch or play only.
const items = gameSequence(reel.highlights, reel.teams, 'highlights');      // or (manifest.matchups, manifest.teams, 'full')
const game = playGame(canvas, {
  items,
  loadView: (n) => getJson(`${API}/api/v1/games/${gameId}/replay/${n}/view`),
  final: finalCard(manifest.teams, manifest.final),
  onItem: (i, item) => {/* which matchup is on screen */},
});
game.play();            // pause(), next(), previous(), goTo(i), setSpeed(2), game.current.seek(ms)
```

`playGame` fetches each matchup's view and its faces as it gets there and the
next one ahead of time. A full game shows an inning card at each half-inning;
a reel shows a card before each highlight saying where the game stood; both
end on the final score.

## Commands

```bash
npm install
npm run typecheck
npm test            # interpolation, timeline, score-bug state, camera, and every sample frame draws
npm run build       # dist/simbb-field-view.js (one ES module) and dist/types/
npm run frames      # PNGs of every sample view into reference/frames/
npm run frames -- double 12     # 12 evenly spaced frames of one sample
npm run browser-check   # drives the demo page in headless Edge or Chrome; screenshots in reference/browser/
```

Demo page: `npm run build`, serve this folder (`npx serve .`), open `/demo/`.
It plays the bundled game in `reference/game/` as a highlight reel, a condensed
game or a full game (`/demo/?mode=full`). `/demo/?api=http://localhost:8080&game=123`
plays a real game from a running API.

## Layout

```text
src/types.ts      the view payload
src/interp.ts     player, ball and pitch position at a time
src/timeline.ts   which beat and phase is on screen at each moment
src/battery.ts    pitcher/batter scene, zone panel, cards
src/field.ts      field scene and camera
src/bug.ts        score bug and bottom bar
src/faces.ts      face data to facesjs (the interface's mapping)
src/assets.ts     faces and logos handed to the renderer; assets-browser.ts loads them and the fonts
fonts/            Barlow Condensed SemiBold, Bold and ExtraBold (SIL OFL, licence alongside)
src/frame.ts      drawFrame
src/player.ts     browser playback of one matchup
src/sequence.ts   what a full game, condensed game or highlight reel plays, in order
src/game-player.ts  browser playback of a sequence
src/faces-node.ts face SVG on the server (the browser draws faces in the page)
reference/views/  sample view payloads from one real engine game
scripts/          build, frame rendering, bundle check
```

`reference/game/` is one whole game (manifest, highlights, every view) for the
demo and the tests. `reference/views/` is a few of its matchups by kind. Both
are regenerated from `tests/fixtures/replay_game.pbz` by
`python viewer/scripts/export-samples.py` (run from the repo root). Regenerate
it when the view payload changes.

## Not here yet

- MP4 clips (phase 6).
- The handoff folder for `simsn-interface-v2`.
