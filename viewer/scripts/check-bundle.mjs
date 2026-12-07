// Import the built bundle the way a browser would and draw with it.
import { createCanvas } from '@napi-rs/canvas';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const lib = await import(pathToFileURL(join(root, 'dist', 'simbb-field-view.js')).href);
const view = JSON.parse(readFileSync(join(root, 'reference', 'views', 'double.json'), 'utf8'));
const timeline = lib.matchupTimeline(view);
const prepared = lib.prepare(view, timeline);
const canvas = createCanvas(prepared.width, prepared.height);
for (const t of lib.frameTimes(timeline, 5)) lib.drawFrame(canvas.getContext('2d'), prepared, t);
console.log(`bundle ok: render version ${lib.RENDER_VERSION}, exports ${Object.keys(lib).length}, clip ${(timeline.durationMs / 1000).toFixed(1)}s`);
