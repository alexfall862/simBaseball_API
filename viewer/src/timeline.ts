/**
 * The clip schedule for one matchup: which beat is on screen at each moment,
 * and in which phase. Pure and deterministic, so the browser and the clip
 * encoder show the same thing at the same time, and any moment can be drawn
 * on its own (for scrubbing).
 */
import type { Beat, MatchupView } from './types.js';

export type Phase =
  /** The card before the matchup. */
  | 'intro'
  /** A closing card after the matchup (the final score of a game or reel). */
  | 'outro'
  /** Plate view: the pitcher is set, the previous pitches are on the zone. */
  | 'set'
  /** Plate view: the pitch is on its way. */
  | 'flight'
  /** Plate view: the pitch has arrived and its call is shown. */
  | 'call'
  /** Field view: the play is running. */
  | 'field'
  /** Field view: the play is over and its result is shown. */
  | 'field_hold'
  /** A card with no animation (intentional walk). */
  | 'card';

export interface Segment {
  phase: Phase;
  beat: number;
  startMs: number;
  endMs: number;
}

export interface Timeline {
  segments: Segment[];
  durationMs: number;
  options: TimelineOptions;
}

export interface TimelineOptions {
  /** Title card length. */
  introMs: number;
  /** Pitcher set, before each pitch. */
  setMs: number;
  /** Pitch flight speed against real life (1 = real). */
  pitchSpeed: number;
  /** The call stays up this long after a pitch. */
  callMs: number;
  /** The result stays up this long after a field play. */
  fieldHoldMs: number;
  cardMs: number;
  /** Field plays run this many times faster than the engine's own clock. */
  fieldRate: number;
  /**
   * Cut a field play this long after the ball's last flight ends, instead of
   * running it to its end. Null plays it whole. A home-run compilation uses
   * it to leave once the ball is gone and not sit through every trot.
   */
  fieldTailMs: number | null;
  /** Start at this beat, skipping the ones before it (their pitches still show on the zone). */
  startBeat: number;
  /** The intro card's text. Null uses "Batter vs Pitcher" and the inning. */
  introCard: { title: string; subtitle: string } | null;
  /** A closing card, shown for `outroMs` after the last beat. */
  outroCard: { title: string; subtitle: string } | null;
  outroMs: number;
}

export const DEFAULT_TIMELINE: TimelineOptions = {
  introMs: 700,
  setMs: 350,
  pitchSpeed: 1,
  callMs: 600,
  fieldHoldMs: 900,
  cardMs: 1100,
  fieldRate: 1.5,
  fieldTailMs: null,
  startBeat: 0,
  introCard: null,
  outroCard: null,
  outroMs: 2600,
};

/** How long a pitch's flight is on screen. */
export function flightMs(beat: Beat, o: TimelineOptions = DEFAULT_TIMELINE): number {
  return Math.round((beat.pitch?.flight_ms ?? 450) / o.pitchSpeed);
}

export function matchupTimeline(view: MatchupView, options: Partial<TimelineOptions> = {}): Timeline {
  const o = { ...DEFAULT_TIMELINE, ...options };
  const segments: Segment[] = [];
  let t = 0;
  const add = (phase: Phase, beat: number, ms: number): void => {
    if (ms <= 0) return;
    segments.push({ phase, beat, startMs: t, endMs: t + ms });
    t += ms;
  };

  const startBeat = Math.max(0, Math.min(o.startBeat, view.beats.length - 1));
  /** How much of a field play is shown, in the play's own (engine) time. */
  const fieldMs = (tracks: { duration_ms: number; ball: Array<{ to_ms: number }> }): number => {
    if (o.fieldTailMs == null || tracks.ball.length === 0) return tracks.duration_ms;
    const ballDone = Math.max(...tracks.ball.map((s) => s.to_ms));
    return Math.min(tracks.duration_ms, ballDone + o.fieldTailMs);
  };
  add('intro', startBeat, o.introMs);
  view.beats.forEach((beat, i) => {
    if (i < startBeat) return;
    if (beat.kind === 'pitch' && beat.pitch) {
      add('set', i, o.setMs);
      add('flight', i, flightMs(beat, o));
      // A ball put in play cuts to the field quickly.
      add('call', i, beat.field_tracks ? Math.round(o.callMs * 0.45) : o.callMs);
      if (beat.field_tracks) {
        add('field', i, Math.round(fieldMs(beat.field_tracks) / o.fieldRate));
        add('field_hold', i, o.fieldHoldMs);
      } else if (beat.in_play) {
        // A ball in play with nothing to animate it from (a game stored
        // before the engine recorded fielding): say what happened on a card.
        add('card', i, o.cardMs + 500);
      }
    } else if ((beat.kind === 'steal' || beat.kind === 'pickoff') && beat.field_tracks) {
      add('field', i, Math.round(fieldMs(beat.field_tracks) / o.fieldRate));
      add('field_hold', i, o.fieldHoldMs);
    } else {
      add('card', i, o.cardMs);
    }
  });
  if (o.outroCard) add('outro', view.beats.length - 1, o.outroMs);
  return { segments, durationMs: t, options: o };
}

export interface Moment {
  segment: Segment;
  beat: Beat;
  /** Milliseconds into the segment. */
  localMs: number;
  /** 0..1 through the segment. */
  progress: number;
}

/** What is on screen at `tMs` (clamped to the clip). */
export function momentAt(view: MatchupView, timeline: Timeline, tMs: number): Moment | null {
  const { segments } = timeline;
  if (segments.length === 0) return null;
  const t = Math.max(0, Math.min(tMs, timeline.durationMs));
  let found = segments[segments.length - 1]!;
  for (const s of segments) {
    if (t < s.endMs) {
      found = s;
      break;
    }
  }
  const beat = view.beats[found.beat];
  if (!beat) return null;
  const localMs = Math.min(t - found.startMs, found.endMs - found.startMs);
  return { segment: found, beat, localMs, progress: localMs / Math.max(found.endMs - found.startMs, 1) };
}

/** Frame times for a clip at `fps`. */
export function frameTimes(timeline: Timeline, fps: number): number[] {
  const step = 1000 / fps;
  const count = Math.max(1, Math.ceil(timeline.durationMs / step));
  return Array.from({ length: count }, (_, i) => Math.round(i * step));
}

/** The time each beat starts, for "step to next pitch" controls. */
export function beatStarts(timeline: Timeline): number[] {
  const starts: number[] = [];
  for (const s of timeline.segments) {
    if (s.phase === 'intro' || s.phase === 'outro') continue;
    if (starts[s.beat] === undefined) starts[s.beat] = s.startMs;
  }
  return starts;
}
