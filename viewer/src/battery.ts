/**
 * The battery scene: pitcher against batter from overhead, tilted so the
 * plate end is large. Players are face icons, all one size. The strike zone
 * and the list of pitches sit in a panel on the right.
 */
import { roundRect, type Ctx2D } from './canvas.js';
import { drawMarker } from './field.js';
import { pitchAt } from './interp.js';
import { COLORS, font, lastName, outlinedText, textOn, type Cast, type MarkerColors } from './theme.js';
import type { Phase } from './timeline.js';
import type { Beat, MatchupView, Pitch, PitchCall } from './types.js';

/** The overhead picture's width; the zone panel has the rest. */
const SCENE_W = 644;
const PLATE = { x: 322, y: 372 };
/** One icon size for everyone on screen. */
const ICON = 25;
/** Sideways break is drawn a little larger than life so it reads at this scale. */
const BREAK = 1.4;

const UMPIRE: MarkerColors = { fill: '#1f2937', ring: '#9ca3af', text: '#ffffff' };

// --------------------------------------------------------------------------
// Pitch families: colour and trail style.
// --------------------------------------------------------------------------

export interface PitchFamily {
  key: string;
  color: string;
  /** Solid for hard pitches, dashed for breaking balls, dotted for off-speed. */
  dash: number[];
}

const FAMILIES: PitchFamily[] = [
  { key: 'four-seam', color: '#ef4444', dash: [] },
  { key: 'two-seam', color: '#f97316', dash: [] },
  { key: 'sinker', color: '#f97316', dash: [] },
  { key: 'cutter', color: '#b45309', dash: [] },
  { key: 'slider', color: '#eab308', dash: [10, 5] },
  { key: 'sweeper', color: '#facc15', dash: [10, 5] },
  { key: 'slurve', color: '#38bdf8', dash: [10, 5] },
  { key: 'curve', color: '#3b82f6', dash: [10, 5] },
  { key: 'screw', color: '#8b5cf6', dash: [10, 5] },
  { key: 'splitter', color: '#14b8a6', dash: [3, 6] },
  { key: 'fork', color: '#14b8a6', dash: [3, 6] },
  { key: 'change', color: '#22c55e', dash: [3, 6] },
  { key: 'knuckle', color: '#a855f7', dash: [2, 8] },
  { key: 'eephus', color: '#a855f7', dash: [2, 8] },
];

export function pitchFamily(pitchType: string | null | undefined): PitchFamily {
  const t = (pitchType ?? '').toLowerCase();
  return FAMILIES.find((f) => t.includes(f.key)) ?? (t.includes('fastball') ? FAMILIES[0]! : { key: '', color: '#e5e7eb', dash: [] });
}

const CALL_COLOR: Record<PitchCall, string> = {
  ball: COLORS.good,
  called_strike: COLORS.bad,
  swinging_strike: COLORS.bad,
  foul: COLORS.warn,
  in_play: COLORS.info,
  hit_by_pitch: COLORS.warn,
};

const CALL_LABEL: Record<PitchCall, string> = {
  ball: 'BALL',
  called_strike: 'CALLED STRIKE',
  swinging_strike: 'SWINGING STRIKE',
  foul: 'FOUL',
  in_play: 'IN PLAY',
  hit_by_pitch: 'HIT BY PITCH',
};

// --------------------------------------------------------------------------
// The lane: mound at the top, plate at the bottom, the far end compressed.
// --------------------------------------------------------------------------

/** Screen position of a point `x` ft across (catcher's right positive), `d` ft out from the plate. */
export function laneAt(x: number, d: number): { x: number; y: number; s: number } {
  const s = 1 / (1 + d / 45);
  return { x: PLATE.x + x * 34 * s, y: PLATE.y - 440 * (1 - s), s };
}

function quad(ctx: Ctx2D, pts: Array<[number, number]>): void {
  ctx.beginPath();
  pts.forEach(([x, d], i) => {
    const p = laneAt(x, d);
    if (i === 0) ctx.moveTo(p.x, p.y);
    else ctx.lineTo(p.x, p.y);
  });
  ctx.closePath();
}

function drawGround(ctx: Ctx2D, height: number): void {
  ctx.save();
  ctx.beginPath();
  ctx.moveTo(0, 0);
  ctx.lineTo(SCENE_W, 0);
  ctx.lineTo(SCENE_W, height);
  ctx.lineTo(0, height);
  ctx.closePath();
  ctx.clip();
  ctx.fillStyle = COLORS.grass;
  ctx.fillRect(0, 0, SCENE_W, height);
  ctx.fillStyle = 'rgba(255, 255, 255, 0.04)';
  for (let d = 8; d < 80; d += 12) {
    quad(ctx, [[-40, d], [40, d], [40, d + 6], [-40, d + 6]]);
    ctx.fill();
  }
  const mound = laneAt(0, 60.5);
  ctx.fillStyle = COLORS.dirt;
  ctx.beginPath();
  ctx.ellipse(mound.x, mound.y, 9 * 34 * mound.s, 9 * 13 * mound.s, 0, 0, Math.PI * 2);
  ctx.fill();
  const plate = laneAt(0, 0);
  ctx.beginPath();
  ctx.ellipse(plate.x, plate.y + 6, 250, 106, 0, 0, Math.PI * 2);
  ctx.fill();
  ctx.strokeStyle = 'rgba(245, 245, 240, 0.85)';
  ctx.lineWidth = 3;
  for (const sign of [-1, 1]) {
    // Each baseline starts where it leaves the batter's box (the box's front
    // edge), not at the plate: chalk is not laid through the box.
    const a = laneAt(sign * 3, 3);
    const b = laneAt(sign * 26, 26);
    ctx.beginPath();
    ctx.moveTo(a.x, a.y);
    ctx.lineTo(b.x, b.y);
    ctx.stroke();
  }
  ctx.lineWidth = 2;
  for (const sign of [-1, 1]) {
    quad(ctx, [[sign * 1.2, 3], [sign * 5.2, 3], [sign * 5.2, -3], [sign * 1.2, -3]]);
    ctx.stroke();
  }
  ctx.fillStyle = COLORS.chalk;
  quad(ctx, [[-0.71, 0.7], [0.71, 0.7], [0.71, 0], [0, -0.7], [-0.71, 0]]);
  ctx.fill();
  quad(ctx, [[-1, 60.9], [1, 60.9], [1, 60.1], [-1, 60.1]]);
  ctx.fill();
  ctx.restore();
}

function label(ctx: Ctx2D, text: string, x: number, y: number): void {
  if (!text) return;
  ctx.save();
  ctx.font = font(14, 700);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  outlinedText(ctx, text, x, y);
  ctx.restore();
}

// --------------------------------------------------------------------------
// The bat, from above.
// --------------------------------------------------------------------------

/**
 * The hands travel around the batter: from behind him, across the plate, out
 * in front. The barrel turns further and later than the hands, lagging early
 * and whipping through. `p` is 0 (held back) to 1 (follow-through).
 */
export function batAt(cx: number, cy: number, side: 'L' | 'R', p: number): { hx: number; hy: number; tx: number; ty: number } {
  const ease = p * p * (3 - 2 * p);
  const deg = Math.PI / 180;
  const hands = (100 - 185 * ease) * deg;
  const barrel = (155 - 330 * Math.pow(ease, 1.55)) * deg;
  // A right-handed batter stands to the left of the plate on screen.
  const m = side === 'R' ? 1 : -1;
  const hx = cx + m * Math.cos(hands) * ICON * 0.78;
  const hy = cy + Math.sin(hands) * ICON * 0.78;
  const len = ICON * 3.5;
  return { hx, hy, tx: hx + m * Math.cos(barrel) * len, ty: hy + Math.sin(barrel) * len };
}

function drawBat(ctx: Ctx2D, cx: number, cy: number, side: 'L' | 'R', p: number, alpha: number): void {
  const b = batAt(cx, cy, side, p);
  const len = Math.hypot(b.tx - b.hx, b.ty - b.hy);
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.translate(b.hx, b.hy);
  ctx.rotate(Math.atan2(b.ty - b.hy, b.tx - b.hx));
  // Thin handle, thick barrel.
  ctx.beginPath();
  ctx.moveTo(0, -1.8);
  ctx.lineTo(len * 0.45, -2.4);
  ctx.lineTo(len * 0.78, -4.6);
  ctx.lineTo(len, -4.4);
  ctx.lineTo(len, 4.4);
  ctx.lineTo(len * 0.78, 4.6);
  ctx.lineTo(len * 0.45, 2.4);
  ctx.lineTo(0, 1.8);
  ctx.closePath();
  ctx.fillStyle = '#d9b77c';
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.strokeStyle = 'rgba(60, 40, 15, 0.8)';
  ctx.stroke();
  ctx.restore();
}

// --------------------------------------------------------------------------
// The pitch.
// --------------------------------------------------------------------------

/** Where the pitch would cross the plate with no sideways movement (feet across). */
function noBreakX(pitch: Pitch): number {
  return pitch.location.x - (BREAK * pitch.break_in.x) / 12;
}

interface LaneBall {
  x: number;
  y: number;
  ground: { x: number; y: number };
  r: number;
}

/** The ball `f` of the way in: it leaves the hand on a straight line and the break pulls it off. */
function ballOnLane(pitch: Pitch, f: number): LaneBall {
  const p = pitchAt(pitch.path, f);
  const x = pitch.release.x + (noBreakX(pitch) - pitch.release.x) * f + ((BREAK * pitch.break_in.x) / 12) * f * f;
  const g = laneAt(x, p.d);
  return { x: g.x, y: g.y - p.z * 7.5 * g.s, ground: { x: g.x, y: g.y }, r: (3.4 + p.z * 0.85) * (0.55 + 0.6 * g.s) };
}

function drawPitchTrail(ctx: Ctx2D, pitch: Pitch, upTo: number): void {
  const fam = pitchFamily(pitch.pitch_type);
  const steps = 40;
  ctx.save();
  // The shadow on the ground: a dropping pitch closes on it.
  ctx.strokeStyle = 'rgba(0, 0, 0, 0.22)';
  ctx.lineWidth = 3;
  ctx.beginPath();
  for (let i = 0; i <= steps; i++) {
    const b = ballOnLane(pitch, (upTo * i) / steps);
    if (i === 0) ctx.moveTo(b.ground.x, b.ground.y);
    else ctx.lineTo(b.ground.x, b.ground.y);
  }
  ctx.stroke();
  // The line it left the hand on: the gap at the plate is the break.
  const from = laneAt(pitch.release.x, pitch.release.d);
  const to = laneAt(noBreakX(pitch), 0);
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.45)';
  ctx.lineWidth = 1.5;
  ctx.setLineDash([4, 6]);
  ctx.beginPath();
  ctx.moveTo(from.x, from.y);
  ctx.lineTo(to.x, to.y);
  ctx.stroke();
  ctx.setLineDash(fam.dash);
  ctx.strokeStyle = fam.color;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  // Faster pitches leave a thicker streak.
  ctx.lineWidth = 2.5 + Math.max(0, pitch.velocity_mph - 75) * 0.16;
  ctx.beginPath();
  for (let i = 0; i <= steps; i++) {
    const b = ballOnLane(pitch, (upTo * i) / steps);
    if (i === 0) ctx.moveTo(b.x, b.y);
    else ctx.lineTo(b.x, b.y);
  }
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.restore();
}

function drawBall(ctx: Ctx2D, pitch: Pitch, f: number): void {
  const b = ballOnLane(pitch, f);
  ctx.save();
  ctx.fillStyle = 'rgba(0, 0, 0, 0.3)';
  ctx.beginPath();
  ctx.ellipse(b.ground.x, b.ground.y, b.r * 0.9, b.r * 0.45, 0, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = COLORS.ball;
  ctx.strokeStyle = pitchFamily(pitch.pitch_type).color;
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.arc(b.x, b.y, b.r, 0, Math.PI * 2);
  ctx.fill();
  ctx.stroke();
  ctx.restore();
}

// --------------------------------------------------------------------------
// The strike-zone panel and pitch list.
// --------------------------------------------------------------------------

function drawZonePanel(ctx: Ctx2D, view: MatchupView, pitches: Pitch[], shown: number, live: { pitch: Pitch; f: number } | null, height: number): void {
  const x = 656;
  const y = 14;
  const w = 288;
  ctx.save();
  ctx.fillStyle = COLORS.night;
  ctx.fillRect(SCENE_W, 0, 960 - SCENE_W, height);
  roundRect(ctx, x, y, w, 478, 10);
  ctx.fillStyle = COLORS.panel;
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.strokeStyle = COLORS.panelEdge;
  ctx.stroke();

  // The zone, from the catcher's side.
  const S = 44;
  const cx = x + w / 2;
  const ground = y + 214;
  const z = view.strike_zone;
  const left = cx + z.left * S;
  const top = ground - z.top * S;
  const zw = (z.right - z.left) * S;
  const zh = (z.top - z.bottom) * S;
  ctx.fillStyle = 'rgba(255, 255, 255, 0.05)';
  ctx.fillRect(left, top, zw, zh);
  ctx.strokeStyle = 'rgba(255, 255, 255, 0.2)';
  for (let i = 1; i < 3; i++) {
    ctx.beginPath();
    ctx.moveTo(left + (zw * i) / 3, top);
    ctx.lineTo(left + (zw * i) / 3, top + zh);
    ctx.moveTo(left, top + (zh * i) / 3);
    ctx.lineTo(left + zw, top + (zh * i) / 3);
    ctx.stroke();
  }
  ctx.strokeStyle = COLORS.chalk;
  ctx.lineWidth = 2;
  ctx.strokeRect(left, top, zw, zh);
  ctx.fillStyle = COLORS.chalk;
  ctx.beginPath();
  ctx.moveTo(cx - 0.71 * S, ground + 6);
  ctx.lineTo(cx + 0.71 * S, ground + 6);
  ctx.lineTo(cx + 0.71 * S, ground + 11);
  ctx.lineTo(cx, ground + 18);
  ctx.lineTo(cx - 0.71 * S, ground + 11);
  ctx.closePath();
  ctx.fill();

  pitches.slice(0, shown).forEach((p, i) => {
    const px = Math.max(x + 14, Math.min(x + w - 14, cx + p.location.x * S));
    const py = Math.max(y + 16, Math.min(ground + 2, ground - p.location.z * S));
    const color = CALL_COLOR[p.call];
    const swing = p.batter.action === 'swing';
    ctx.beginPath();
    ctx.arc(px, py, 10, 0, Math.PI * 2);
    ctx.fillStyle = swing ? color : 'rgba(13, 22, 38, 0.95)';
    ctx.fill();
    ctx.lineWidth = i + 1 === shown ? 3.5 : 2.2;
    ctx.strokeStyle = color;
    ctx.stroke();
    ctx.fillStyle = swing ? textOn(color) : color;
    ctx.font = font(13, 800);
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(i + 1), px, py + 1);
  });
  if (live) {
    // The pitch on its way, from the catcher's side: it grows as it arrives, and its drop shows here.
    const p = pitchAt(live.pitch.path, live.f);
    const k = 1 / (1 + p.d / 14);
    const vy = top - 24;
    ctx.fillStyle = COLORS.ball;
    ctx.strokeStyle = pitchFamily(live.pitch.pitch_type).color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(cx + p.x * S * k, vy + (ground - p.z * S - vy) * k, Math.max(2.5, 9 * k), 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
  }

  const ly = y + 250;
  ctx.fillStyle = COLORS.dim;
  ctx.font = font(12, 600);
  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  ctx.fillText('PITCHES', x + 14, ly);
  ctx.textAlign = 'right';
  ctx.fillText('MPH', x + w - 14, ly);
  const offset = Math.max(0, shown - 8);
  pitches.slice(offset, shown).forEach((p, i) => {
    const n = offset + i + 1;
    const ry = ly + 24 + i * 26;
    if (n === shown) {
      roundRect(ctx, x + 6, ry - 12, w - 12, 24, 4);
      ctx.fillStyle = 'rgba(255, 255, 255, 0.09)';
      ctx.fill();
    }
    ctx.beginPath();
    ctx.arc(x + 22, ry, 9, 0, Math.PI * 2);
    ctx.fillStyle = CALL_COLOR[p.call];
    ctx.fill();
    ctx.fillStyle = textOn(CALL_COLOR[p.call]);
    ctx.font = font(12, 800);
    ctx.textAlign = 'center';
    ctx.fillText(String(n), x + 22, ry + 1);
    // A swatch in the pitch family's colour, matching its trail.
    ctx.fillStyle = pitchFamily(p.pitch_type).color;
    ctx.fillRect(x + 38, ry - 7, 5, 14);
    ctx.textAlign = 'left';
    ctx.fillStyle = COLORS.text;
    ctx.font = font(15, 600);
    ctx.fillText(p.pitch_type ?? 'Pitch', x + 50, ry + 1, 150);
    ctx.textAlign = 'right';
    ctx.font = font(15, 700);
    ctx.fillText(p.velocity_mph.toFixed(1), x + w - 14, ry + 1);
  });
  ctx.restore();
}

// --------------------------------------------------------------------------
// The scene.
// --------------------------------------------------------------------------

export interface BatteryMoment {
  beat: Beat;
  phase: Phase;
  /** 0..1 through the phase. */
  progress: number;
  /** Milliseconds into the phase. */
  localMs: number;
}

export function drawBatteryScene(ctx: Ctx2D, view: MatchupView, cast: Cast, m: BatteryMoment, _width: number, height: number): void {
  const pitches = view.beats.filter((b) => b.pitch).map((b) => b.pitch!);
  const pitch = m.beat.pitch ?? null;
  const n = pitch ? pitches.indexOf(pitch) + 1 : pitches.length;
  const arrived = m.phase === 'call';
  const inFlight = m.phase === 'flight';
  const faces = cast.assets.faces;

  drawGround(ctx, height);

  const side = pitch?.batter.side ?? 'R';
  const pitcher = view.matchup.pitcher ? cast.people.get(view.matchup.pitcher.id) : undefined;
  const batter = view.matchup.batter ? cast.people.get(view.matchup.batter.id) : undefined;
  const catcherId = view.defense['catcher'];
  const catcher = catcherId != null ? cast.people.get(catcherId) : undefined;

  const uAt = laneAt(1.7, -8.4);
  const cAt = laneAt(0, -4.4);
  const bAt = laneAt(side === 'R' ? -3.15 : 3.15, 0.3);
  const pAt = laneAt(0, 60.5);

  // Umpire, with a strike call: arm out to the side.
  if (arrived && pitch?.call === 'called_strike') {
    ctx.save();
    ctx.strokeStyle = UMPIRE.ring;
    ctx.lineWidth = 6;
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.moveTo(uAt.x + ICON * 0.7, uAt.y - 4);
    ctx.lineTo(uAt.x + ICON * 1.8, uAt.y - 18);
    ctx.stroke();
    ctx.restore();
  }
  drawMarker(ctx, uAt.x, uAt.y, ICON, UMPIRE, '', 1, view.umpire ? faces.get(view.umpire.id) : undefined);
  drawMarker(ctx, cAt.x, cAt.y, ICON, cast.fieldingColors, catcher?.jersey_number ?? '', 1, catcher ? faces.get(catcher.id) : undefined);

  // The catcher's mitt goes to where the pitch is heading.
  const mittX = pitch && (arrived || (inFlight && m.progress > 0.45)) ? pitch.location.x : 0;
  const mitt = laneAt(mittX, -1.6);
  ctx.save();
  ctx.fillStyle = '#7c4a21';
  ctx.strokeStyle = '#3f2410';
  ctx.lineWidth = 2;
  ctx.beginPath();
  ctx.arc(mitt.x, mitt.y, ICON * 0.32, 0, Math.PI * 2);
  ctx.fill();
  ctx.stroke();
  ctx.restore();

  // The swing starts late in the pitch's flight and finishes just after it arrives.
  const swung = pitch?.batter.action === 'swing';
  let swing = 0;
  if (swung && inFlight) swing = Math.max(0, (m.progress - 0.6) / 0.4) * 0.62;
  else if (swung && arrived) swing = Math.min(1, 0.62 + (m.localMs / 220) * 0.38);
  if (swing > 0.15) {
    for (let i = 4; i >= 1; i--) drawBat(ctx, bAt.x, bAt.y, side, Math.max(0, swing - i * 0.07), 0.1 + 0.05 * (4 - i));
  }
  drawBat(ctx, bAt.x, bAt.y, side, swing, 1);
  drawMarker(ctx, bAt.x, bAt.y, ICON, cast.battingColors, batter?.jersey_number ?? '', 1, batter ? faces.get(batter.id) : undefined);
  label(ctx, lastName(batter?.name).toUpperCase(), bAt.x, bAt.y + ICON + 12);

  drawMarker(ctx, pAt.x, pAt.y, ICON, cast.fieldingColors, pitcher?.jersey_number ?? '', 1, pitcher ? faces.get(pitcher.id) : undefined);
  label(ctx, lastName(pitcher?.name).toUpperCase(), pAt.x, pAt.y + ICON + 12);

  if (pitch) {
    if (inFlight) {
      drawPitchTrail(ctx, pitch, m.progress);
      drawBall(ctx, pitch, m.progress);
    } else if (arrived) {
      drawPitchTrail(ctx, pitch, 1);
      if (pitch.batter.contact !== 'in_play') {
        // Caught: a ring at the mitt in the pitch's colour.
        const at = laneAt(pitch.location.x, -1.6);
        ctx.save();
        ctx.strokeStyle = pitchFamily(pitch.pitch_type).color;
        ctx.lineWidth = 3;
        ctx.globalAlpha = Math.max(0.25, 1 - m.progress * 0.7);
        ctx.beginPath();
        ctx.arc(at.x, at.y, ICON * (0.5 + m.progress * 0.35), 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }
      // The call, over the grass between the mound and the plate.
      const text = CALL_LABEL[pitch.call];
      ctx.save();
      ctx.font = font(30, 800);
      const tw = ctx.measureText(text).width + 36;
      const lx = PLATE.x;
      const ly = PLATE.y - 150;
      roundRect(ctx, lx - tw / 2, ly - 22, tw, 44, 8);
      ctx.fillStyle = COLORS.panel;
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = CALL_COLOR[pitch.call];
      ctx.stroke();
      ctx.fillStyle = CALL_COLOR[pitch.call];
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(text, lx, ly + 1);
      ctx.restore();
    } else {
      // Set: the ball is in the pitcher's hand.
      const hand = laneAt(pitch.release.x, pitch.release.d);
      ctx.save();
      ctx.fillStyle = COLORS.ball;
      ctx.beginPath();
      ctx.arc(hand.x, hand.y - 6, 3.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }
  }

  drawZonePanel(ctx, view, pitches, arrived ? n : Math.max(0, n - 1), pitch && inFlight ? { pitch, f: m.progress } : null, height);
}

/** A card over the dimmed battery scene: the matchup title, or a beat with nothing to animate. */
export function drawCard(ctx: Ctx2D, view: MatchupView, cast: Cast, title: string, subtitle: string, width: number, height: number): void {
  const first = view.beats.find((b) => b.pitch) ?? view.beats[0]!;
  drawBatteryScene(ctx, view, cast, { beat: { ...first, pitch: undefined }, phase: 'set', progress: 0, localMs: 0 }, width, height);
  ctx.save();
  ctx.fillStyle = 'rgba(8, 14, 26, 0.55)';
  ctx.fillRect(0, 0, SCENE_W, height);
  const w = 520;
  const x = (SCENE_W - w) / 2;
  const y = height / 2 - 70;
  roundRect(ctx, x, y, w, 130, 12);
  ctx.fillStyle = COLORS.panel;
  ctx.fill();
  ctx.fillStyle = cast.battingColors.fill;
  ctx.fillRect(x, y + 16, 8, 98);
  ctx.fillStyle = cast.fieldingColors.fill;
  ctx.fillRect(x + w - 8, y + 16, 8, 98);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillStyle = COLORS.dim;
  ctx.font = font(17, 600);
  ctx.fillText(subtitle.toUpperCase(), SCENE_W / 2, y + 32, w - 50);
  ctx.fillStyle = COLORS.text;
  ctx.font = font(40, 800);
  ctx.fillText(title.toUpperCase(), SCENE_W / 2, y + 78, w - 50);
  ctx.restore();
}

export function matchupTitle(view: MatchupView): { title: string; subtitle: string } {
  const b = lastName(view.matchup.batter?.name) || 'Batter';
  const p = lastName(view.matchup.pitcher?.name) || 'Pitcher';
  const half = view.matchup.half === 'top' ? 'Top' : 'Bottom';
  // No result here: the card is shown before the matchup plays.
  return { title: `${b} vs ${p}`, subtitle: `${half} of the ${ordinal(view.matchup.inning)}` };
}

function ordinal(n: number): string {
  const tens = n % 100;
  if (tens >= 11 && tens <= 13) return `${n}th`;
  return `${n}${['th', 'st', 'nd', 'rd'][n % 10] ?? 'th'}`;
}
