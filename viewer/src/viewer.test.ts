import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { createCanvas } from '@napi-rs/canvas';
import type { Ctx2D } from './canvas.js';
import { cameraFor, toScreen } from './field.js';
import { drawFrame, gameStateAt, prepare } from './frame.js';
import { ballAt, pitchAt, playerAt } from './interp.js';
import { beatStarts, frameTimes, matchupTimeline, momentAt } from './timeline.js';
import { finalCard, gameSequence } from './sequence.js';
import type { Highlights, Manifest, MatchupView } from './types.js';
import { FONT_FILES, font } from './theme.js';
import { registerFonts } from '../scripts/node-assets.js';

registerFonts();

const viewsDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'reference', 'views');
const names = readdirSync(viewsDir).filter((f) => f.endsWith('.json') && f !== 'manifest.json');
const views = new Map(names.map((f) => [f.replace(/\.json$/, ''), JSON.parse(readFileSync(join(viewsDir, f), 'utf8')) as MatchupView]));
const view = (name: string): MatchupView => views.get(name)!;

test('sample views are present', () => {
  for (const name of ['strikeout', 'walk', 'groundout', 'flyout', 'double', 'home_run', 'steal']) assert.ok(views.has(name), name);
});

test('playerAt interpolates and holds at both ends', () => {
  const k = [
    { t_ms: 0, x: 0, y: 0, state: 'ready' },
    { t_ms: 1000, x: 10, y: 20, state: 'run' },
    { t_ms: 1000, x: 10, y: 20, state: 'safe' },
  ];
  assert.deepEqual({ ...playerAt(k, -5) }, { x: 0, y: 0, state: 'ready', moving: false, heading: 0 });
  const mid = playerAt(k, 500);
  assert.equal(mid.x, 5);
  assert.equal(mid.y, 10);
  assert.equal(mid.state, 'run');
  assert.equal(mid.moving, true);
  assert.equal(playerAt(k, 5000).state, 'safe');
  assert.equal(playerAt([], 10).state, 'ready');
});

test('ballAt follows a parabola and rests between segments', () => {
  const g = 32.17;
  const T = 2;
  const seg = { kind: 'hit_air', from_ms: 0, to_ms: T * 1000, from: [0, 0, 3] as [number, number, number], to: [0, 200, 0] as [number, number, number], vz0: (0 - 3 + 0.5 * g * T * T) / T, gravity: g };
  const throwSeg = { kind: 'throw', from_ms: 3000, to_ms: 4000, from: [0, 200, 5] as [number, number, number], to: [60, 60, 5] as [number, number, number], vz0: 0, gravity: 0 };
  assert.equal(ballAt([], 0), null);
  const apex = ballAt([seg, throwSeg], 1000)!;
  assert.equal(apex.y, 100);
  assert.ok(apex.z > 15 && apex.live);
  const landed = ballAt([seg, throwSeg], 2000)!;
  assert.ok(Math.abs(landed.z) < 0.01);
  const resting = ballAt([seg, throwSeg], 2500)!;
  assert.deepEqual([resting.x, resting.y, resting.live], [0, 200, false]);
  const thrown = ballAt([seg, throwSeg], 3500)!;
  assert.deepEqual([thrown.x, thrown.y, thrown.segment], [30, 130, 1]);
  const after = ballAt([seg, throwSeg], 9000)!;
  assert.deepEqual([after.x, after.y], [60, 60]);
});

test('pitchAt runs from release to the recorded location', () => {
  const pitch = view('strikeout').beats.find((b) => b.pitch)!.pitch!;
  assert.deepEqual(pitchAt(pitch.path, 0).d, pitch.release.d);
  const end = pitchAt(pitch.path, 1);
  assert.equal(end.x, pitch.location.x);
  assert.equal(end.z, pitch.location.z);
  assert.equal(end.d, 0);
  const mid = pitchAt(pitch.path, 0.5);
  assert.ok(mid.d > 0 && mid.d < pitch.release.d);
});

test('timeline covers every beat in order with no gaps', () => {
  for (const [name, v] of views) {
    const tl = matchupTimeline(v);
    assert.equal(tl.segments[0]!.phase, 'intro', name);
    let t = 0;
    let beat = 0;
    for (const s of tl.segments) {
      assert.equal(s.startMs, t, name);
      assert.ok(s.endMs > s.startMs, name);
      assert.ok(s.beat >= beat, name);
      beat = s.beat;
      t = s.endMs;
    }
    assert.equal(t, tl.durationMs, name);
    assert.deepEqual([...new Set(tl.segments.map((s) => s.beat))], v.beats.map((_, i) => i), name);
    // A ball in play is followed on the field; steals and pickoffs happen there.
    v.beats.forEach((b, i) => {
      const phases = tl.segments.filter((s) => s.beat === i && s.phase !== 'intro').map((s) => s.phase);
      if (b.kind === 'pitch' && b.field_tracks) assert.deepEqual(phases, ['set', 'flight', 'call', 'field', 'field_hold'], name);
      else if (b.kind === 'pitch') assert.deepEqual(phases, ['set', 'flight', 'call'], name);
      else if (b.field_tracks) assert.deepEqual(phases, ['field', 'field_hold'], name);
    });
    const starts = beatStarts(tl);
    assert.equal(starts.length, v.beats.length, name);
    assert.ok(tl.durationMs > 3000 && tl.durationMs < 120000, `${name} ${tl.durationMs}`);
  }
});

test('momentAt clamps and frameTimes spans the clip', () => {
  const v = view('walk');
  const tl = matchupTimeline(v);
  assert.equal(momentAt(v, tl, -100)!.segment.phase, 'intro');
  const end = momentAt(v, tl, tl.durationMs + 5000)!;
  assert.equal(end.segment, tl.segments[tl.segments.length - 1]);
  assert.equal(end.progress, 1);
  const times = frameTimes(tl, 30);
  assert.equal(times[0], 0);
  assert.ok(times[times.length - 1]! < tl.durationMs);
  assert.ok(Math.abs(times.length - (tl.durationMs / 1000) * 30) <= 1);
});

test('score bug: the count moves on the pitch, outs and score when the play ends', () => {
  const v = view('home_run');
  const tl = matchupTimeline(v);
  const last = v.beats.length - 1;
  const beat = v.beats[last]!;
  const at = (phase: string, f = 0.5) => {
    const s = tl.segments.find((x) => x.beat === last && x.phase === phase)!;
    return gameStateAt(v, momentAt(v, tl, s.startMs + (s.endMs - s.startMs) * f)!);
  };
  assert.deepEqual(at('flight').count, beat.count_before);
  assert.deepEqual(at('flight').score, beat.score_before);
  assert.deepEqual(at('field').score, beat.score_before); // the ball is still in the air
  assert.deepEqual(at('field_hold').score, beat.score_after);
  assert.ok(beat.score_after.home + beat.score_after.away > beat.score_before.home + beat.score_before.away);

  const k = view('strikeout');
  const ktl = matchupTimeline(k);
  const kb = k.beats[k.beats.length - 1]!;
  const call = ktl.segments.find((x) => x.beat === k.beats.length - 1 && x.phase === 'call')!;
  const state = gameStateAt(k, momentAt(k, ktl, call.startMs + 10)!);
  // The pitch count counts every pitch of the matchup once it has arrived.
  assert.equal(state.pitchCount, (k.matchup.pitcher_pitches_before ?? 0) + k.beats.filter((b) => b.pitch).length);
  assert.equal(state.outs, kb.outs_after);
  assert.equal(state.count.strikes, 3);
});

test('camera keeps the whole play on screen', () => {
  for (const [name, v] of views) {
    for (const b of v.beats) {
      if (!b.field_tracks) continue;
      const cam = cameraFor(v, b.field_tracks, 960, 540);
      assert.ok(cam.scale > 0.5 && cam.scale <= 3.1, `${name} scale ${cam.scale}`);
      for (const s of b.field_tracks.ball) {
        for (const [x, y] of [[s.from[0], s.from[1]], [s.to[0], s.to[1]]] as const) {
          const p = toScreen(cam, x, y);
          assert.ok(p.x >= 0 && p.x <= 960 && p.y >= 60 && p.y <= 500, `${name} ball off screen ${p.x},${p.y}`);
        }
      }
      for (const base of Object.values(v.field.bases)) {
        const p = toScreen(cam, base[0], base[1]);
        assert.ok(p.x >= 0 && p.x <= 960 && p.y >= 60 && p.y <= 500, `${name} base off screen`);
      }
    }
  }
});

test('every frame of every sample view draws, and the same time draws the same picture', () => {
  for (const [name, v] of views) {
    const tl = matchupTimeline(v);
    const p = prepare(v, tl);
    const canvas = createCanvas(p.width, p.height);
    const ctx = canvas.getContext('2d') as unknown as Ctx2D;
    const times = frameTimes(tl, 4); // four frames a second covers every phase
    for (const t of times) drawFrame(ctx, p, t);
    // Frames stand alone: drawing out of order gives the same pixels.
    const t = times[Math.floor(times.length * 0.6)]!;
    drawFrame(ctx, p, t);
    const a = canvas.toBuffer('image/png');
    drawFrame(ctx, p, 0);
    drawFrame(ctx, p, t);
    assert.ok(a.equals(canvas.toBuffer('image/png')), name);
  }
});

test('the graphics fonts are registered and each weight is its own face', () => {
  const ctx = createCanvas(10, 10).getContext('2d');
  const widths = (Object.keys(FONT_FILES) as unknown as Array<600 | 700 | 800>).map((w) => {
    ctx.font = font(40, Number(w) as 600 | 700 | 800);
    return ctx.measureText('SWINGING STRIKE 94.6 MPH').width;
  });
  // Heavier weights are wider; a fallback font would give three equal or unrelated widths.
  assert.ok(widths[0]! < widths[1]! && widths[1]! < widths[2]!, widths.join(' '));
  ctx.font = '700 40px Arial, sans-serif';
  const arial = ctx.measureText('SWINGING STRIKE 94.6 MPH').width;
  assert.ok(widths[1]! < arial * 0.85, `condensed ${widths[1]} vs arial ${arial}`);
});

const gameDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'reference', 'game');
const manifest = JSON.parse(readFileSync(join(gameDir, 'manifest.json'), 'utf8')) as Manifest;
const reel = JSON.parse(readFileSync(join(gameDir, 'highlights.json'), 'utf8')) as Highlights;

test('full game: every matchup in order, an inning card at each half-inning', () => {
  const items = gameSequence(manifest.matchups, manifest.teams, 'full');
  assert.deepEqual(items.map((i) => i.n), manifest.matchups.map((m) => m.n));
  assert.ok(items.every((i) => !i.lastBeatOnly));
  assert.deepEqual(items[0]!.card, { title: 'Top of the 1st', subtitle: 'NYY 0  ·  MIA 0' });
  let halves = 0;
  items.forEach((item, k) => {
    const prev = items[k - 1]?.entry;
    const newHalf = !prev || prev.inning !== item.entry.inning || prev.half !== item.entry.half;
    assert.equal(item.card !== null, newHalf);
    if (newHalf) halves += 1;
    // The card shows the score as the half-inning begins.
    if (item.card) assert.ok(item.card.subtitle.includes(`NYY ${item.entry.score_before.away}`));
  });
  assert.ok(halves >= 17, String(halves));
});

test('condensed game and highlight reel play only the deciding beat', () => {
  const condensed = gameSequence(manifest.matchups, manifest.teams, 'condensed');
  assert.equal(condensed.length, manifest.matchups.length);
  assert.ok(condensed.every((i) => i.lastBeatOnly));
  const items = gameSequence(reel.highlights, reel.teams, 'highlights');
  assert.equal(items.length, reel.count);
  assert.ok(items.length >= 3 && items.length < manifest.matchups.length);
  for (const item of items) {
    assert.ok(item.lastBeatOnly && item.card);
    assert.ok(item.card!.title.includes(' vs '));
    assert.ok(/of the \d+(st|nd|rd|th)/.test(item.card!.subtitle), item.card!.subtitle);
  }
  assert.deepEqual(finalCard(manifest.teams, manifest.final), { title: 'Final', subtitle: 'NYY 5  ·  MIA 7' });
});

test('a matchup can start at its last beat, with its own cards', () => {
  const v = view('strikeout');
  const last = v.beats.length - 1;
  const tl = matchupTimeline(v, { startBeat: last, introCard: { title: 'A', subtitle: 'B' }, introMs: 1300, outroCard: { title: 'Final', subtitle: 'X' } });
  assert.deepEqual([...new Set(tl.segments.map((s) => s.beat))], [last]);
  assert.deepEqual(tl.segments.map((s) => s.phase), ['intro', 'set', 'flight', 'call', 'outro']);
  assert.equal(tl.segments[0]!.endMs, 1300);
  assert.ok(tl.durationMs < matchupTimeline(v).durationMs);
  // Earlier pitches are skipped, but the count still stands where they left it.
  const flight = tl.segments.find((s) => s.phase === 'flight')!;
  assert.deepEqual(gameStateAt(v, momentAt(v, tl, flight.startMs + 5)!).count, v.beats[last]!.count_before);
  // The closing card shows the finished state, and it draws.
  const outro = tl.segments[tl.segments.length - 1]!;
  assert.deepEqual(gameStateAt(v, momentAt(v, tl, outro.startMs + 5)!).outs, v.beats[last]!.outs_after);
  const p = prepare(v, tl);
  const ctx = createCanvas(p.width, p.height).getContext('2d') as unknown as Ctx2D;
  drawFrame(ctx, p, 10);
  drawFrame(ctx, p, outro.startMs + 100);
});

test('every matchup of the reference game draws in every mode', () => {
  for (const entry of manifest.matchups) {
    const v = JSON.parse(readFileSync(join(gameDir, `${entry.n}.json`), 'utf8')) as MatchupView;
    assert.equal(v.matchup.n, entry.n);
    for (const startBeat of [0, v.beats.length - 1]) {
      const tl = matchupTimeline(v, { startBeat });
      const p = prepare(v, tl);
      const ctx = createCanvas(p.width, p.height).getContext('2d') as unknown as Ctx2D;
      for (const t of frameTimes(tl, 2)) drawFrame(ctx, p, t);
    }
  }
});

test('a ball in play with no field tracks ends on a result card', () => {
  // As a game stored before the engine recorded fielding would arrive.
  const v = JSON.parse(JSON.stringify(view('double'))) as MatchupView;
  const last = v.beats.length - 1;
  v.beats[last]!.field_tracks = null;
  const tl = matchupTimeline(v);
  const phases = tl.segments.filter((s) => s.beat === last && s.phase !== 'intro').map((s) => s.phase);
  assert.deepEqual(phases, ['set', 'flight', 'call', 'card']);
  const card = tl.segments[tl.segments.length - 1]!;
  assert.ok(card.endMs - card.startMs >= 1500);
  // The score bug shows the finished play, and the card draws.
  const state = gameStateAt(v, momentAt(v, tl, card.startMs + 10)!);
  assert.deepEqual(state.bases, v.beats[last]!.bases_after);
  const p = prepare(v, tl);
  const ctx = createCanvas(p.width, p.height).getContext('2d') as unknown as Ctx2D;
  drawFrame(ctx, p, card.startMs + 200);
});
