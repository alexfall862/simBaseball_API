/**
 * drawFrame: one frame of a matchup clip. Every frame stands alone (any time,
 * any order), so the same call serves playback, scrubbing and the MP4 encoder.
 */
import { NO_ASSETS, type Assets } from './assets.js';
import { drawBatteryScene, drawCard, matchupTitle } from './battery.js';
import { drawScoreBug, drawTicker, type GameState } from './bug.js';
import type { Ctx2D } from './canvas.js';
import { drawFieldScene } from './field.js';
import { castOf, type Cast } from './theme.js';
import { momentAt, type Moment, type Timeline } from './timeline.js';
import type { Beat, MatchupView } from './types.js';

export interface Prepared {
  view: MatchupView;
  timeline: Timeline;
  assets: Assets;
  cast: Cast;
  width: number;
  height: number;
}

/** `assets` are the faces and logos (loadAssets in a browser). Without them, icons show jersey numbers. */
export function prepare(view: MatchupView, timeline: Timeline, assets: Assets = NO_ASSETS): Prepared {
  return { view, timeline, assets, cast: castOf(view, assets), width: view.playback.width, height: view.playback.height };
}

/**
 * What the score bug shows at a moment. The count and the pitch count move
 * when the pitch arrives; outs, bases and score move when the play is over.
 */
export function gameStateAt(view: MatchupView, m: Moment): GameState {
  const b: Beat = m.beat;
  const phase = m.segment.phase;
  const hasField = !!b.field_tracks;
  const pitchArrived = phase === 'call' || phase === 'field' || phase === 'field_hold' || phase === 'card' || phase === 'outro';
  const playOver = phase === 'outro' || phase === 'field_hold' || phase === 'card' || (phase === 'call' && !hasField);

  let pitchCount: number | null = null;
  const before = view.matchup.pitcher_pitches_before;
  if (before != null) {
    pitchCount = before;
    for (const other of view.beats) {
      if (other === b) {
        if (other.pitch && pitchArrived) pitchCount += 1;
        break;
      }
      if (other.pitch) pitchCount += 1;
    }
  }
  return {
    score: playOver ? b.score_after : b.score_before,
    outs: playOver ? b.outs_after : b.outs_before,
    bases: playOver ? b.bases_after : b.bases_before,
    count: pitchArrived ? b.count_after : b.count_before,
    pitchCount,
  };
}

function tickerFor(m: Moment): { text: string; detail: string } {
  const b = m.beat;
  const phase = m.segment.phase;
  if (phase === 'intro' || phase === 'outro') return { text: '', detail: '' };
  if (phase === 'set' || phase === 'flight') return { text: b.pitch?.pitch_type ?? '', detail: '' };
  if (phase === 'field') return { text: b.kind === 'pitch' ? 'In play' : `${b.kind} attempt`, detail: '' };
  const display = b.in_play?.display;
  const detail = display?.exit_velocity_mph != null && phase === 'field_hold'
    ? `${display.exit_velocity_mph.toFixed(1)} mph off the bat`
    : b.pitch && phase === 'call' ? `${b.pitch.velocity_mph.toFixed(1)} mph ${b.pitch.pitch_type ?? ''}` : '';
  return { text: b.text, detail };
}

export function drawFrame(ctx: Ctx2D, p: Prepared, tMs: number): void {
  const { view, timeline, cast, width, height } = p;
  const m = momentAt(view, timeline, tMs);
  if (!m) return;
  const phase = m.segment.phase;

  if (phase === 'intro') {
    const { title, subtitle } = timeline.options.introCard ?? matchupTitle(view);
    drawCard(ctx, view, cast, title, subtitle, width, height);
  } else if (phase === 'outro') {
    const card = timeline.options.outroCard!;
    drawCard(ctx, view, cast, card.title, card.subtitle, width, height);
  } else if (phase === 'card') {
    const inPlay = m.beat.in_play;
    if (inPlay) {
      // The result of a ball in play that has no field animation.
      const name = inPlay.text ?? (inPlay.result ?? 'In play').replace(/_/g, ' ');
      const bits = [matchupTitle(view).title.split(' vs ')[0] ?? ''];
      if (inPlay.display.exit_velocity_mph != null) bits.push(`${inPlay.display.exit_velocity_mph.toFixed(1)} mph`);
      if (inPlay.display.distance_ft != null && inPlay.display.trajectory === 'air') bits.push(`${Math.round(inPlay.display.distance_ft)} ft`);
      drawCard(ctx, view, cast, name, bits.filter(Boolean).join('  ·  '), width, height);
    } else {
      drawCard(ctx, view, cast, m.beat.text || 'Play', matchupTitle(view).title, width, height);
    }
  } else if (phase === 'field' || phase === 'field_hold') {
    const tracks = m.beat.field_tracks!;
    // The play runs faster than the engine's clock; the tracks keep engine time.
    // A trimmed play (fieldTailMs) holds on its last shown moment, not the play's end.
    const shownMs = (m.segment.endMs - m.segment.startMs) * timeline.options.fieldRate;
    const fieldSeg = phase === 'field' ? m.segment : timeline.segments.find((s) => s.beat === m.segment.beat && s.phase === 'field');
    const endMs = fieldSeg ? Math.min((fieldSeg.endMs - fieldSeg.startMs) * timeline.options.fieldRate, tracks.duration_ms) : tracks.duration_ms;
    const trimmed = endMs < tracks.duration_ms - 1;
    const playMs = phase === 'field' ? Math.min(m.localMs * timeline.options.fieldRate, shownMs, tracks.duration_ms) : trimmed ? endMs : tracks.duration_ms;
    drawFieldScene(ctx, view, cast, { beat: m.beat, tMs: playMs, finished: phase === 'field_hold' }, width, height);
  } else {
    drawBatteryScene(ctx, view, cast, { beat: m.beat, phase, progress: m.progress, localMs: m.localMs }, width, height);
  }

  drawScoreBug(ctx, view, p.assets, gameStateAt(view, m));
  const ticker = tickerFor(m);
  drawTicker(ctx, view, p.assets, width, height, ticker.text, ticker.detail);
}
