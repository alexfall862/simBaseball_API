/**
 * Build the folder handed to simsn-interface-v2:
 *   ../docs/interface-handoff/replay-viewer/
 *
 *   npm run handoff
 *
 * Bundle, declarations, fonts, the React component, its README, reference
 * frames drawn on the server, and a comparison of those frames against a real
 * browser drawing the same view with the same bundle.
 */
import { createCanvas } from '@napi-rs/canvas';
import { build } from 'esbuild';
import { chromium } from 'playwright-core';
import { execFileSync } from 'node:child_process';
import { cpSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { dirname, extname, join, normalize } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Ctx2D } from '../src/canvas.js';
import { drawFrame, prepare } from '../src/frame.js';
import { RENDER_VERSION } from '../src/theme.js';
import { matchupTimeline } from '../src/timeline.js';
import { VIEW_VERSION_SUPPORTED, type MatchupView } from '../src/types.js';
import { loadNodeAssets } from './node-assets.js';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const out = join(root, '..', 'docs', 'interface-handoff', 'replay-viewer');
const tsc = join(root, 'node_modules', 'typescript', 'bin', 'tsc');
rmSync(out, { recursive: true, force: true });
mkdirSync(join(out, 'reference'), { recursive: true });

// 1. The bundle: one readable ES module.
await build({
  entryPoints: [join(root, 'src', 'index.ts')],
  outfile: join(out, 'simbb-field-view.js'),
  bundle: true,
  format: 'esm',
  platform: 'browser',
  target: 'es2020',
  minify: false,
  legalComments: 'inline',
  // facesjs's server path refers to Node's `global`; browsers have globalThis.
  define: { global: 'globalThis' },
  banner: { js: '// simBaseball replay viewer: generated from the backend (viewer/). Do not edit; rebuild with `npm run handoff`.' },
});

// 2. Declarations.
rmSync(join(root, 'dist', 'types'), { recursive: true, force: true });
execFileSync(process.execPath, [tsc, '-p', join(root, 'tsconfig.build.json')], { stdio: 'inherit' });
cpSync(join(root, 'dist', 'types'), join(out, 'types'), { recursive: true });
writeFileSync(join(out, 'simbb-field-view.d.ts'), "export * from './types/index.js';\n");

// 3. Fonts, component, README.
cpSync(join(root, 'fonts'), join(out, 'fonts'), { recursive: true });
cpSync(join(root, 'handoff-src', 'GameReplay.tsx'), join(out, 'GameReplay.tsx'));
writeFileSync(join(out, 'README.md'), readFileSync(join(root, 'handoff-src', 'README.md'), 'utf8')
  .replace('__RENDER_VERSION__', String(RENDER_VERSION)).replace('__VIEW_VERSION__', String(VIEW_VERSION_SUPPORTED)));

// 4. The component compiles against the declarations as the interface will see them.
const check = join(root, '.handoff-check');
rmSync(check, { recursive: true, force: true });
mkdirSync(join(check, 'src', 'components', 'Baseball'), { recursive: true });
mkdirSync(join(check, 'src', '_constants'), { recursive: true });
cpSync(join(out, 'GameReplay.tsx'), join(check, 'src', 'components', 'Baseball', 'GameReplay.tsx'));
cpSync(join(out, 'types'), join(check, 'src', '_vendor', 'simbb-field-view', 'types'), { recursive: true });
cpSync(join(out, 'simbb-field-view.d.ts'), join(check, 'src', '_vendor', 'simbb-field-view', 'simbb-field-view.d.ts'));
writeFileSync(join(check, 'src', '_constants', 'urls.ts'), 'export const baseballUrl = "https://example.invalid/api/v1/";\n');
writeFileSync(join(check, 'tsconfig.json'), JSON.stringify({
  compilerOptions: { target: 'ES2022', module: 'ESNext', moduleResolution: 'Bundler', lib: ['ES2022', 'DOM'], strict: true, jsx: 'react-jsx', noEmit: true, skipLibCheck: false, types: [], typeRoots: [join(root, 'node_modules', '@types')], baseUrl: root, paths: { '*': [join(root, 'node_modules', '*'), join(root, 'node_modules', '@types', '*')] } },
  include: ['src'],
}));
try {
  execFileSync(process.execPath, [tsc, '-p', join(check, 'tsconfig.json')], { stdio: 'inherit' });
  console.log('GameReplay.tsx typechecks against the shipped declarations (strict)');
} finally {
  rmSync(check, { recursive: true, force: true });
}

// 5. Reference: one matchup, a frame from each phase, drawn on the server.
const view = JSON.parse(readFileSync(join(root, 'reference', 'views', 'double.json'), 'utf8')) as MatchupView;
// No logo URLs: a logo from another origin would stop the compare page reading its canvas back.
view.teams.home.logo_url = null;
view.teams.away.logo_url = null;
if (view.league) view.league.logo_url = null;
writeFileSync(join(out, 'reference', 'view.json'), JSON.stringify(view));
const timeline = matchupTimeline(view);
const prepared = prepare(view, timeline, await loadNodeAssets(view));
const canvas = createCanvas(prepared.width, prepared.height);
const ctx = canvas.getContext('2d') as unknown as Ctx2D;
const last = Math.max(...timeline.segments.map((s) => s.beat));
const frames: Array<{ t: number; phase: string; file: string }> = [];
const add = (phase: string, fraction: number, beat = last): void => {
  const seg = timeline.segments.find((s) => s.phase === phase && s.beat === beat) ?? timeline.segments.find((s) => s.phase === phase);
  if (!seg) return;
  const t = Math.round(seg.startMs + (seg.endMs - seg.startMs) * fraction);
  const file = `frame-${String(t).padStart(5, '0')}.png`;
  drawFrame(ctx, prepared, t);
  writeFileSync(join(out, 'reference', file), canvas.toBuffer('image/png'));
  frames.push({ t, phase, file });
};
add('intro', 0.5);
add('flight', 0.55, 0);
add('call', 0.5, 0);
add('flight', 0.8);
add('field', 0.25);
add('field', 0.7);
add('field_hold', 0.5);
cpSync(join(root, 'handoff-src', 'compare.html'), join(out, 'reference', 'compare.html'));
const framesFile = join(out, 'reference', 'frames.json');
const meta: Record<string, unknown> = { renderVersion: RENDER_VERSION, viewVersion: VIEW_VERSION_SUPPORTED, clipMs: timeline.durationMs, frames };
writeFileSync(framesFile, JSON.stringify(meta, null, 2));

// 6. Compare in a real browser.
const TYPES: Record<string, string> = { '.html': 'text/html', '.js': 'text/javascript', '.json': 'application/json', '.ttf': 'font/ttf', '.png': 'image/png' };
const server = createServer((req, res) => {
  const path = normalize(decodeURIComponent(new URL(req.url ?? '/', 'http://x').pathname)).replace(/^([/\\])+/, '');
  try {
    let file = join(out, path);
    if (!file.startsWith(out)) throw new Error('outside');
    if (statSync(file).isDirectory()) file = join(file, 'index.html');
    res.writeHead(200, { 'content-type': TYPES[extname(file)] ?? 'application/octet-stream' });
    res.end(readFileSync(file));
  } catch {
    res.writeHead(path === 'favicon.ico' ? 204 : 404);
    res.end();
  }
});
await new Promise<void>((r) => server.listen(0, '127.0.0.1', r));
const port = (server.address() as { port: number }).port;
let browser = null;
for (const channel of ['msedge', 'chrome']) {
  try {
    browser = await chromium.launch({ channel, headless: true });
    break;
  } catch { /* try the next one */ }
}
if (!browser) {
  console.log('No Edge or Chrome found: reference frames written, browser comparison skipped.');
} else {
  const page = await browser.newPage();
  const errors: string[] = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto(`http://127.0.0.1:${port}/reference/compare.html`);
  await page.waitForFunction(() => Array.isArray((window as unknown as { __result?: unknown }).__result), null, { timeout: 60000 }).catch(() => undefined);
  const results = await page.evaluate(() => (window as unknown as { __result?: Array<{ file: string; differingPercent: number }> }).__result ?? null);
  const name = `${browser.browserType().name()} ${browser.version()}`;
  await browser.close();
  if (!results) {
    server.close();
    throw new Error(`compare.html did not finish: ${errors.join('; ') || 'no result'}`);
  }
  for (const r of results) console.log(`  ${r.file}  ${r.differingPercent.toFixed(3)}% of pixels differ`);
  const worst = Math.max(...results.map((r) => r.differingPercent));
  meta['browserComparison'] = { browser: name, date: new Date().toISOString().slice(0, 10), worstDifferingPercent: worst, frames: results };
  writeFileSync(framesFile, JSON.stringify(meta, null, 2));
  // Edge antialiasing of text and shapes differs between a browser and the
  // server canvas; a layout difference would be far larger than this.
  console.log(`worst frame: ${worst.toFixed(3)}% (${worst < 2 ? 'a match' : 'NOT a match: over 2%'})`);
  if (worst >= 2) process.exitCode = 1;
  const readme = join(out, 'README.md');
  writeFileSync(readme, readFileSync(readme, 'utf8').replace('__WORST__', worst.toFixed(1)).replace('__BROWSER__', name));
}
server.close();
console.log(`handoff folder: ${out}`);
