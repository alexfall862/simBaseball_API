/**
 * MP4 clips: the renderer's frames, drawn on the server canvas and piped to
 * ffmpeg. The same drawFrame the browser uses, so a clip and the site match.
 */
import { createCanvas } from '@napi-rs/canvas';
import ffmpegStatic from 'ffmpeg-static';
import { spawn } from 'node:child_process';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Ctx2D } from '../src/canvas.js';
import { drawFrame, prepare } from '../src/frame.js';
import type { Card } from '../src/sequence.js';
import { frameTimes, matchupTimeline, type TimelineOptions } from '../src/timeline.js';
import type { MatchupView } from '../src/types.js';
import { loadNodeAssets } from '../scripts/node-assets.js';

export interface ClipItem {
  view: MatchupView;
  /** Play only the matchup's final beat. */
  lastBeatOnly?: boolean;
  /** The card before the matchup; null uses "Batter vs Pitcher". */
  card?: Card | null;
  cardMs?: number;
  /** Leave a field play this long after the ball's last flight ends (home-run compilations). */
  fieldTailMs?: number | null;
}

export interface ClipOptions {
  fps?: number;
  /** The closing card, after the last item. */
  final?: Card | null;
  /** x264 quality: lower is better and larger. */
  crf?: number;
  /** Stop adding items once the clip would pass this length. */
  maxSeconds?: number;
}

export interface Clip {
  mp4: Buffer;
  seconds: number;
  frames: number;
  /** How many of the items made it in (maxSeconds may drop the tail). */
  items: number;
}

const FFMPEG = process.env['FFMPEG_PATH'] || (ffmpegStatic as unknown as string | null) || 'ffmpeg';

export async function renderClip(items: readonly ClipItem[], options: ClipOptions = {}): Promise<Clip> {
  const fps = options.fps ?? 30;
  if (items.length === 0) throw new Error('nothing to render');
  const first = items[0]!.view;
  const width = first.playback.width;
  const height = first.playback.height;
  const canvas = createCanvas(width, height);
  const ctx = canvas.getContext('2d') as unknown as Ctx2D;

  const dir = await mkdtemp(join(tmpdir(), 'simbb-clip-'));
  const out = join(dir, 'clip.mp4');
  const ff = spawn(FFMPEG, [
    '-y', '-loglevel', 'error',
    '-f', 'rawvideo', '-pix_fmt', 'rgba', '-s', `${width}x${height}`, '-r', String(fps), '-i', 'pipe:0',
    '-an', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', String(options.crf ?? 27),
    '-pix_fmt', 'yuv420p', '-movflags', '+faststart', out,
  ], { stdio: ['pipe', 'ignore', 'pipe'] });
  let stderr = '';
  ff.stderr.on('data', (d: Buffer) => (stderr += d.toString()));
  const done = new Promise<void>((resolve, reject) => {
    ff.on('error', reject);
    ff.on('close', (code) => (code === 0 ? resolve() : reject(new Error(`ffmpeg exited ${code}: ${stderr.slice(0, 400)}`))));
  });

  let frames = 0;
  let used = 0;
  try {
    for (let i = 0; i < items.length; i++) {
      const item = items[i]!;
      const last = i === items.length - 1;
      const overrides: Partial<TimelineOptions> = {
        startBeat: item.lastBeatOnly ? item.view.beats.length - 1 : 0,
        introCard: item.card ?? null,
        fieldTailMs: item.fieldTailMs ?? null,
      };
      if (item.cardMs != null) overrides.introMs = item.cardMs;
      let timeline = matchupTimeline(item.view, overrides);
      // The closing card goes on whichever item turns out to be last.
      const wouldBe = (frames + Math.ceil((timeline.durationMs / 1000) * fps)) / fps;
      const overBudget = options.maxSeconds != null && used > 0 && wouldBe > options.maxSeconds;
      if (overBudget) break;
      const nextFits = !last && options.maxSeconds != null
        ? (() => {
            const n = items[i + 1]!;
            const t = matchupTimeline(n.view, { startBeat: n.lastBeatOnly ? n.view.beats.length - 1 : 0, introCard: n.card ?? null, fieldTailMs: n.fieldTailMs ?? null, ...(n.cardMs != null ? { introMs: n.cardMs } : {}) });
            return wouldBe + t.durationMs / 1000 <= options.maxSeconds!;
          })()
        : !last;
      if (!nextFits && options.final) timeline = matchupTimeline(item.view, { ...overrides, outroCard: options.final });
      const prepared = prepare(item.view, timeline, await loadNodeAssets(item.view));
      for (const t of frameTimes(timeline, fps)) {
        drawFrame(ctx, prepared, t);
        if (!ff.stdin.write(canvas.data())) await new Promise((r) => ff.stdin.once('drain', r));
        frames++;
      }
      used++;
      if (!nextFits) break;
    }
    ff.stdin.end();
    await done;
    return { mp4: await readFile(out), seconds: frames / fps, frames, items: used };
  } finally {
    ff.stdin.destroy();
    await rm(dir, { recursive: true, force: true });
  }
}
