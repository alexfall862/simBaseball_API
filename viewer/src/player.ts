/**
 * Browser playback: draws a matchup on a canvas against the real clock.
 * One canvas per viewer, drawn only by this module.
 */
import type { Assets } from './assets.js';
import type { Ctx2D } from './canvas.js';
import { drawFrame, prepare } from './frame.js';
import { beatStarts, matchupTimeline, type Timeline, type TimelineOptions } from './timeline.js';
import type { MatchupView } from './types.js';

export interface PlayerOptions {
  /** Faces and logos from loadAssets(view). Without them, icons show jersey numbers. */
  assets?: Assets;
  /** Playback rate: 1 is normal, 0.5 is half speed. */
  speed?: number;
  loop?: boolean;
  timeline?: Partial<TimelineOptions>;
  /** Called on every frame drawn, with the clip time and its length. */
  onTime?: (tMs: number, durationMs: number) => void;
  /** Called once when playback reaches the end (not when looping). */
  onEnd?: () => void;
}

export interface MatchupPlayer {
  readonly timeline: Timeline;
  readonly durationMs: number;
  readonly playing: boolean;
  readonly timeMs: number;
  play(): void;
  pause(): void;
  /** Jump to a clip time and draw it. */
  seek(tMs: number): void;
  setSpeed(speed: number): void;
  /** Jump to the start of the next / previous pitch or play. */
  nextBeat(): void;
  prevBeat(): void;
  /** Stop and release the animation frame. */
  destroy(): void;
}

export function playMatchup(canvas: HTMLCanvasElement, view: MatchupView, options: PlayerOptions = {}): MatchupPlayer {
  const timeline = matchupTimeline(view, options.timeline);
  const prepared = prepare(view, timeline, options.assets);
  // The drawing is laid out for this size; scale the element with CSS.
  canvas.width = prepared.width;
  canvas.height = prepared.height;
  const ctx = canvas.getContext('2d') as unknown as Ctx2D;
  const starts = beatStarts(timeline);

  let t = 0;
  let speed = options.speed ?? 1;
  let playing = false;
  let raf = 0;
  let lastClock = 0;

  const draw = (): void => {
    drawFrame(ctx, prepared, t);
    options.onTime?.(t, timeline.durationMs);
  };

  const tick = (clock: number): void => {
    if (!playing) return;
    t += (clock - lastClock) * speed;
    lastClock = clock;
    if (t >= timeline.durationMs) {
      if (options.loop) {
        t = 0;
      } else {
        t = timeline.durationMs;
        playing = false;
        draw();
        options.onEnd?.();
        return;
      }
    }
    draw();
    raf = requestAnimationFrame(tick);
  };

  const player: MatchupPlayer = {
    timeline,
    durationMs: timeline.durationMs,
    get playing() {
      return playing;
    },
    get timeMs() {
      return t;
    },
    play() {
      if (playing) return;
      if (t >= timeline.durationMs) t = 0;
      playing = true;
      lastClock = performance.now();
      raf = requestAnimationFrame(tick);
    },
    pause() {
      playing = false;
      cancelAnimationFrame(raf);
    },
    seek(tMs: number) {
      t = Math.max(0, Math.min(tMs, timeline.durationMs));
      lastClock = performance.now();
      draw();
    },
    setSpeed(next: number) {
      speed = next;
    },
    nextBeat() {
      const next = starts.find((s) => s !== undefined && s > t + 1);
      player.seek(next ?? timeline.durationMs);
    },
    prevBeat() {
      const before = starts.filter((s) => s !== undefined && s < t - 400);
      player.seek(before.length ? before[before.length - 1]! : 0);
    },
    destroy() {
      playing = false;
      cancelAnimationFrame(raf);
    },
  };
  draw();
  return player;
}
