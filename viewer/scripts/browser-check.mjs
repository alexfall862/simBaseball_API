/**
 * Run the demo page in a real browser (headless Edge or Chrome already on the
 * machine) and check that it loads fonts, faces and logos, plays, and moves
 * from one matchup to the next.
 *
 *   npm run build && npm run browser-check
 *
 * Writes screenshots to reference/browser/.
 */
import { chromium } from 'playwright-core';
import { createServer } from 'node:http';
import { mkdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, extname, join, normalize } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const out = join(root, 'reference', 'browser');
mkdirSync(out, { recursive: true });

const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.json': 'application/json', '.ttf': 'font/ttf', '.map': 'application/json', '.png': 'image/png' };
const server = createServer((req, res) => {
  let path = normalize(decodeURIComponent(new URL(req.url, 'http://x').pathname)).replace(/^([/\\])+/, '');
  let file = join(root, path);
  try {
    if (path === 'favicon.ico') {
      res.writeHead(204);
      return res.end();
    }
    if (!file.startsWith(root)) throw new Error('outside');
    if (statSync(file).isDirectory()) file = join(file, 'index.html');
    res.writeHead(200, { 'content-type': TYPES[extname(file)] ?? 'application/octet-stream' });
    res.end(readFileSync(file));
  } catch {
    res.writeHead(404);
    res.end('not found');
  }
});
await new Promise((r) => server.listen(0, '127.0.0.1', r));
const base = `http://127.0.0.1:${server.address().port}`;

let browser;
for (const channel of ['msedge', 'chrome']) {
  try {
    browser = await chromium.launch({ channel, headless: true });
    console.log(`browser: ${channel} ${browser.version()}`);
    break;
  } catch { /* try the next one */ }
}
if (!browser) {
  console.error('No Edge or Chrome found to run the check in.');
  server.close();
  process.exit(2);
}

const problems = [];
const page = await browser.newPage({ viewport: { width: 1100, height: 900 } });
page.on('pageerror', (e) => problems.push(`page error: ${e.message}`));
page.on('console', (m) => { if (m.type() === 'error') problems.push(`console: ${m.text()}`); });
page.on('requestfailed', (r) => problems.push(`request failed: ${r.url()}`));
page.on('response', (r) => { if (r.status() >= 400) problems.push(`HTTP ${r.status()}: ${r.url()}`); });

const demo = () => page.evaluate(() => ({ ...window.__demo.state, count: window.__demo.items.length, playing: window.__demo.game?.playing, error: document.getElementById('error').textContent }));
const shot = (name) => page.locator('#stage').screenshot({ path: join(out, name) });
const check = (ok, what) => { console.log(`${ok ? 'ok  ' : 'FAIL'}  ${what}`); if (!ok) problems.push(what); };

// On any failure, say what the page reported before giving up.
const giveUp = async (error) => {
  console.error(String(error?.message ?? error).split(String.fromCharCode(10))[0]);
  const shown = await page.evaluate(() => document.getElementById('error')?.textContent).catch(() => '');
  if (shown) console.error(`page shows: ${shown}`);
  for (const p of [...new Set(problems)]) console.error('  ' + p);
  await browser.close().catch(() => undefined);
  server.close();
  process.exit(1);
};
process.on('unhandledRejection', giveUp);
process.on('uncaughtException', giveUp);

// --- Highlight reel -------------------------------------------------------
await page.goto(`${base}/demo/?mode=highlights`);
await page.waitForFunction(() => window.__demo?.ready === true, null, { timeout: 30000 });
await page.waitForFunction(() => window.__demo.state.index === 0, null, { timeout: 30000 });
let s = await demo();
check(s.count >= 3, `highlight reel has ${s.count} items`);
check(s.playing === true && !s.error, 'reel is playing with no error shown');
check(await page.evaluate(() => ['SimBB Semibold', 'SimBB Bold', 'SimBB Extrabold'].every((f) => document.fonts.check(`20px "${f}"`))), 'the three graphics fonts are loaded');
await page.waitForTimeout(600);
await shot('1-reel-card.png');
await page.waitForTimeout(1500);
await shot('2-reel-pitch.png');
// The canvas holds a real picture: a flat frame compresses to almost nothing.
const png = await page.locator('#stage').screenshot();
check(png.length > 40000, `canvas has a real picture (${Math.round(png.length / 1024)} KB as PNG)`);
s = await demo();
check(s.faces >= 10, `faces drawn by facesjs in the page (${s.faces})`);
check(s.logos === 3, `team and league logos loaded (${s.logos} of 3)`);
// It moves on to the next highlight by itself.
await page.waitForFunction(() => window.__demo.state.index >= 1, null, { timeout: 40000 });
check(true, 'the reel advanced to the second highlight on its own');
await page.waitForTimeout(2600);
await shot('3-reel-second-item.png');

// Controls: next, pause, scrub, speed.
await page.click('#next');
await page.waitForFunction(() => window.__demo.state.index >= 2, null, { timeout: 20000 });
await page.click('#toggle');
s = await demo();
check(s.playing === false, 'pause works');
await page.locator('#scrub').evaluate((el) => { el.value = '900'; el.dispatchEvent(new Event('input')); });
await page.waitForTimeout(200);
await shot('4-scrubbed-near-end.png');
const t = await page.evaluate(() => window.__demo.game.current.timeMs / window.__demo.game.current.durationMs);
check(t > 0.85 && t < 0.95, `scrubbing moves the clip (at ${(t * 100).toFixed(0)}%)`);
await page.selectOption('#speed', '2');
await page.click('#toggle');

// Jump to the last highlight and let it finish: the final card, then the end.
await page.evaluate(() => window.__demo.game.goTo(window.__demo.items.length - 1));
await page.waitForFunction(() => window.__demo.state.ended === true, null, { timeout: 60000 });
await shot('5-final-card.png');
check(true, 'the reel reaches its final card and ends');

// --- Full game ------------------------------------------------------------
await page.selectOption('#mode', 'full');
await page.waitForFunction(() => window.__demo.items.length > 50 && window.__demo.state.index === 0, null, { timeout: 30000 });
s = await demo();
check(s.count > 50, `full game has ${s.count} matchups`);
await page.waitForTimeout(700);
await shot('6-full-game-inning-card.png');
await page.waitForFunction(() => window.__demo.state.index >= 2, null, { timeout: 60000 });
check(true, 'the full game plays through its first matchups');
await page.waitForTimeout(1500);
await shot('7-full-game-playing.png');

// --- Condensed ------------------------------------------------------------
await page.selectOption('#mode', 'condensed');
await page.waitForFunction(() => window.__demo.state.index === 0 && window.__demo.items[0]?.lastBeatOnly === true, null, { timeout: 30000 });
await page.waitForFunction(() => window.__demo.state.index >= 3, null, { timeout: 60000 });
check(true, 'the condensed game plays through its first matchups');

s = await demo();
check(s.errors.length === 0 && !s.error, 'no load errors');
await browser.close();
server.close();
if (problems.length) {
  console.log('\nProblems:');
  for (const p of [...new Set(problems)]) console.log('  ' + p);
  process.exit(1);
}
console.log('\nBrowser check passed.');
