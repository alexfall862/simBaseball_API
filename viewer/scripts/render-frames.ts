/**
 * Draw frames of the sample views to PNG with the server-side canvas, to
 * check the look and to give the interface a reference to compare against.
 *
 *   npm run frames                 a few frames of every sample view
 *   npm run frames -- double 12    12 evenly spaced frames of one view
 */
import { createCanvas } from '@napi-rs/canvas';
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Ctx2D } from '../src/canvas.js';
import { drawFrame, prepare } from '../src/frame.js';
import { matchupTimeline } from '../src/timeline.js';
import type { MatchupView } from '../src/types.js';
import { loadNodeAssets } from './node-assets.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..', 'reference');
const viewsDir = join(root, 'views');
const outDir = join(root, 'frames');
mkdirSync(outDir, { recursive: true });

const only = process.argv[2];
const count = Number(process.argv[3] ?? 0);
const names = readdirSync(viewsDir).filter((f) => f.endsWith('.json') && f !== 'manifest.json').map((f) => f.replace(/\.json$/, ''));

for (const name of names) {
  if (only && only !== name) continue;
  const view = JSON.parse(readFileSync(join(viewsDir, `${name}.json`), 'utf8')) as MatchupView;
  const timeline = matchupTimeline(view);
  const prepared = prepare(view, timeline, await loadNodeAssets(view));
  const canvas = createCanvas(prepared.width, prepared.height);
  const ctx = canvas.getContext('2d') as unknown as Ctx2D;

  // By default: the middle of each phase of the last beat, which is where the
  // matchup is decided, plus the first pitch on its way.
  let times: number[];
  if (count > 0) {
    times = Array.from({ length: count }, (_, i) => Math.round((timeline.durationMs * (i + 0.5)) / count));
  } else {
    const last = Math.max(...timeline.segments.map((s) => s.beat));
    times = timeline.segments.filter((s) => s.beat === last && s.phase !== 'set').map((s) => Math.round(s.startMs + (s.endMs - s.startMs) * (s.phase === 'field' ? 0.55 : s.phase === 'flight' ? 0.8 : 0.6)));
    const firstFlight = timeline.segments.find((s) => s.phase === 'flight');
    if (firstFlight && firstFlight.beat !== last) times.unshift(Math.round(firstFlight.startMs + (firstFlight.endMs - firstFlight.startMs) * 0.6));
  }
  times.forEach((t, i) => {
    drawFrame(ctx, prepared, t);
    const file = join(outDir, `${name}-${String(i).padStart(2, '0')}.png`);
    writeFileSync(file, canvas.toBuffer('image/png'));
  });
  console.log(`${name}: ${times.length} frames, clip ${(timeline.durationMs / 1000).toFixed(1)}s`);
}
