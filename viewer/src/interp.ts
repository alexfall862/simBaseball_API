/**
 * Pure interpolation over the view's tracks. The browser player and the
 * server-side clip renderer share this, so they always agree. Never simulates.
 */
import type { BallSegment, Keyframe, PitchPathPoint } from './types.js';

export interface PlayerPoint {
  x: number;
  y: number;
  /** The state he is in or moving into. */
  state: string;
  /** True while he is between two different positions. */
  moving: boolean;
  /** Direction of travel in radians (field coordinates), when moving. */
  heading: number;
}

export function playerAt(keyframes: readonly Keyframe[], tMs: number): PlayerPoint {
  const first = keyframes[0];
  if (!first) return { x: 0, y: 0, state: 'ready', moving: false, heading: 0 };
  if (tMs <= first.t_ms) return { x: first.x, y: first.y, state: first.state, moving: false, heading: 0 };
  for (let i = 1; i < keyframes.length; i++) {
    const a = keyframes[i - 1]!;
    const b = keyframes[i]!;
    if (tMs <= b.t_ms) {
      const f = b.t_ms === a.t_ms ? 1 : (tMs - a.t_ms) / (b.t_ms - a.t_ms);
      const moving = a.x !== b.x || a.y !== b.y;
      return {
        x: a.x + (b.x - a.x) * f,
        y: a.y + (b.y - a.y) * f,
        state: moving ? b.state : a.state,
        moving,
        heading: Math.atan2(b.y - a.y, b.x - a.x),
      };
    }
  }
  const last = keyframes[keyframes.length - 1]!;
  return { x: last.x, y: last.y, state: last.state, moving: false, heading: 0 };
}

export interface BallPoint {
  x: number;
  y: number;
  z: number;
  /** The segment the ball is in, or the last one finished. -1 before the first. */
  segment: number;
  /** True while the ball is in flight (inside a segment). */
  live: boolean;
}

/** Ball position at `tMs`. Between segments it rests where the last one ended. */
export function ballAt(segments: readonly BallSegment[], tMs: number): BallPoint | null {
  const first = segments[0];
  if (!first) return null;
  if (tMs < first.from_ms) return { x: first.from[0], y: first.from[1], z: first.from[2], segment: -1, live: false };
  let resting = 0;
  for (let i = 0; i < segments.length; i++) {
    const s = segments[i]!;
    if (tMs >= s.from_ms && tMs <= s.to_ms) {
      const total = (s.to_ms - s.from_ms) / 1000;
      const dt = (tMs - s.from_ms) / 1000;
      const f = total === 0 ? 1 : dt / total;
      return {
        x: s.from[0] + (s.to[0] - s.from[0]) * f,
        y: s.from[1] + (s.to[1] - s.from[1]) * f,
        z: Math.max(0, s.from[2] + s.vz0 * dt - 0.5 * s.gravity * dt * dt),
        segment: i,
        live: true,
      };
    }
    if (tMs > s.to_ms) resting = i;
  }
  const s = segments[resting]!;
  return { x: s.to[0], y: s.to[1], z: s.to[2], segment: resting, live: false };
}

/** A pitch's position `f` of the way to the plate (0 release, 1 plate). */
export function pitchAt(path: readonly PitchPathPoint[], f: number): PitchPathPoint {
  const first = path[0];
  if (!first) return { t: 0, x: 0, z: 2.5, d: 0 };
  if (f <= first.t) return first;
  const last = path[path.length - 1]!;
  if (f >= last.t) return last; // exactly the recorded location, no rounding
  for (let i = 1; i < path.length; i++) {
    const a = path[i - 1]!;
    const b = path[i]!;
    if (f <= b.t) {
      const k = b.t === a.t ? 1 : (f - a.t) / (b.t - a.t);
      return { t: f, x: a.x + (b.x - a.x) * k, z: a.z + (b.z - a.z) * k, d: a.d + (b.d - a.d) * k };
    }
  }
  return path[path.length - 1]!;
}
