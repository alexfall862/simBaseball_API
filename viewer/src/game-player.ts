/**
 * Browser playback of a whole game or a highlight reel: plays a sequence of
 * matchups one after another on one canvas, fetching each view as it is
 * needed and the next one ahead of time.
 */
import type { Assets } from './assets.js';
import { loadAssets } from './assets-browser.js';
import { playMatchup, type MatchupPlayer } from './player.js';
import type { Card, SequenceItem } from './sequence.js';
import type { MatchupView } from './types.js';

export interface GamePlayerOptions {
  items: readonly SequenceItem[];
  /** Fetch one matchup's view, e.g. from /games/<id>/replay/<n>/view. */
  loadView: (n: number) => Promise<MatchupView>;
  /** The card that closes the sequence (finalCard). */
  final?: Card | null;
  speed?: number;
  /** Start at this item (0-based). */
  startAt?: number;
  /** A new item is on screen. */
  onItem?: (index: number, item: SequenceItem, view: MatchupView, assets: Assets) => void;
  /** Clip time within the current item. */
  onTime?: (tMs: number, durationMs: number) => void;
  onEnd?: () => void;
  onError?: (error: unknown) => void;
}

export interface GamePlayer {
  readonly index: number;
  readonly count: number;
  readonly playing: boolean;
  /** The matchup player on screen, for scrubbing within it. */
  readonly current: MatchupPlayer | null;
  play(): void;
  pause(): void;
  next(): void;
  previous(): void;
  goTo(index: number): void;
  setSpeed(speed: number): void;
  destroy(): void;
}

interface Loaded {
  view: MatchupView;
  assets: Assets;
}

export function playGame(canvas: HTMLCanvasElement, options: GamePlayerOptions): GamePlayer {
  const { items } = options;
  const cache = new Map<number, Promise<Loaded>>();
  let index = Math.max(0, Math.min(options.startAt ?? 0, items.length - 1));
  let current: MatchupPlayer | null = null;
  let speed = options.speed ?? 1;
  let wantPlaying = false;
  let token = 0; // bumps on every jump, so a slow load cannot land on the wrong item
  let dead = false;

  const load = (i: number): Promise<Loaded> => {
    const item = items[i]!;
    let hit = cache.get(item.n);
    if (!hit) {
      hit = options.loadView(item.n).then(async (view) => ({ view, assets: await loadAssets(view) }));
      cache.set(item.n, hit);
      // Keep the cache small: a game has seventy-odd matchups.
      if (cache.size > 8) cache.delete(cache.keys().next().value as number);
    }
    return hit;
  };

  const show = async (i: number): Promise<void> => {
    const mine = ++token;
    index = i;
    const item = items[i];
    if (!item) return;
    let loaded: Loaded;
    try {
      loaded = await load(i);
    } catch (error) {
      cache.delete(item.n);
      if (mine === token) options.onError?.(error);
      return;
    }
    if (dead || mine !== token) return;
    current?.destroy();
    const last = i === items.length - 1;
    current = playMatchup(canvas, loaded.view, {
      assets: loaded.assets,
      speed,
      timeline: {
        startBeat: item.lastBeatOnly ? loaded.view.beats.length - 1 : 0,
        introCard: item.card,
        introMs: item.cardMs,
        outroCard: last ? options.final ?? null : null,
      },
      onTime: options.onTime,
      onEnd: () => {
        if (mine !== token) return;
        if (last) {
          wantPlaying = false;
          options.onEnd?.();
        } else {
          void show(i + 1);
        }
      },
    });
    options.onItem?.(i, item, loaded.view, loaded.assets);
    if (wantPlaying) current.play();
    if (i + 1 < items.length) void load(i + 1).catch(() => undefined); // the next one, ahead of time
  };

  const player: GamePlayer = {
    get index() {
      return index;
    },
    count: items.length,
    get playing() {
      return wantPlaying;
    },
    get current() {
      return current;
    },
    play() {
      wantPlaying = true;
      if (current) current.play();
      else void show(index);
    },
    pause() {
      wantPlaying = false;
      current?.pause();
    },
    next() {
      if (index + 1 < items.length) void show(index + 1);
    },
    previous() {
      // Back to the start of this item first, then to the one before.
      if (current && current.timeMs > 1500) current.seek(0);
      else if (index > 0) void show(index - 1);
    },
    goTo(i: number) {
      if (i >= 0 && i < items.length) void show(i);
    },
    setSpeed(next: number) {
      speed = next;
      current?.setSpeed(next);
    },
    destroy() {
      dead = true;
      token++;
      current?.destroy();
    },
  };
  if (items.length) void show(index);
  return player;
}
