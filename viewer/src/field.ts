/**
 * The field scene: the park from overhead, with every fielder, runner and
 * the ball where the view's tracks put them.
 */
import { drawFitted } from './assets.js';
import { roundRect, type Ctx2D, type ImageLike } from './canvas.js';
import { ballAt, playerAt } from './interp.js';
import { COLORS, font, lastName, outlinedText, type Cast, type MarkerColors } from './theme.js';
import type { Beat, FieldGeometry, FieldTracks, MatchupView } from './types.js';

/** Maps field feet to screen pixels for one play. */
export interface Camera {
  scale: number;
  cx: number;
  cy: number;
  width: number;
  height: number;
}

const MARGIN = { top: 96, bottom: 58, side: 28 };
const MAX_SCALE = 3.1;

export function fenceDistance(field: FieldGeometry, angleDeg: number): number {
  const f = field.fence;
  const t = Math.min(Math.abs(angleDeg) / f.foul_line_deg, 1);
  return f.center_ft - (f.center_ft - f.line_ft) * t ** f.curve_exponent;
}

/**
 * One fixed camera per play, framed on everything that happens in it: the
 * diamond, every place the ball goes, every runner. An infield play is shown
 * close; a ball to the wall pulls back to the whole park.
 */
export function cameraFor(view: MatchupView, tracks: FieldTracks, width: number, height: number): Camera {
  let minX = -70;
  let maxX = 70;
  let minY = -12;
  let maxY = 138;
  const grow = (x: number, y: number): void => {
    minX = Math.min(minX, x);
    maxX = Math.max(maxX, x);
    minY = Math.min(minY, y);
    maxY = Math.max(maxY, y);
  };
  for (const s of tracks.ball) {
    grow(s.from[0], s.from[1]);
    grow(s.to[0], s.to[1]);
  }
  for (const p of tracks.players) {
    // Fielders who never move stay out of the framing; anyone who runs is in it.
    const moved = p.keyframes.some((k) => k.x !== p.keyframes[0]!.x || k.y !== p.keyframes[0]!.y);
    if (!moved) continue;
    for (const k of p.keyframes) grow(k.x, k.y);
  }
  const pad = 26;
  const w = maxX - minX + pad * 2;
  const h = maxY - minY + pad * 2;
  const availW = width - MARGIN.side * 2;
  const availH = height - MARGIN.top - MARGIN.bottom;
  const scale = Math.min(availW / w, availH / h, MAX_SCALE);
  return { scale, cx: (minX + maxX) / 2, cy: (minY + maxY) / 2, width, height };
}

export function toScreen(cam: Camera, x: number, y: number): { x: number; y: number } {
  const midY = MARGIN.top + (cam.height - MARGIN.top - MARGIN.bottom) / 2;
  return { x: cam.width / 2 + (x - cam.cx) * cam.scale, y: midY - (y - cam.cy) * cam.scale };
}

function polar(dist: number, angleDeg: number): [number, number] {
  const a = (angleDeg * Math.PI) / 180;
  return [dist * Math.sin(a), dist * Math.cos(a)];
}

function drawPark(ctx: Ctx2D, cam: Camera, field: FieldGeometry, homeLogo: ImageLike | null): void {
  ctx.fillStyle = COLORS.outside;
  ctx.fillRect(0, 0, cam.width, cam.height);
  const line = field.fence.foul_line_deg;

  const fencePath = (extra: number): void => {
    ctx.beginPath();
    const home = toScreen(cam, 0, 0);
    ctx.moveTo(home.x, home.y);
    for (let a = -line; a <= line + 0.01; a += 1.5) {
      const [x, y] = polar(fenceDistance(field, a) + extra, a);
      const p = toScreen(cam, x, y);
      ctx.lineTo(p.x, p.y);
    }
    ctx.closePath();
  };

  // Foul territory: a strip outside each line, narrowing toward the wall,
  // and the circle behind the plate. Then the warning track, then the grass.
  const home0 = toScreen(cam, 0, 0);
  ctx.fillStyle = COLORS.grassDark;
  ctx.beginPath();
  ctx.arc(home0.x, home0.y, 58 * cam.scale, 0, Math.PI * 2);
  ctx.fill();
  ctx.beginPath();
  const wide = 13;
  for (let a = -(line + wide); a <= line + wide + 0.01; a += 1.5) {
    const over = Math.max(Math.abs(a) - line, 0) / wide; // 0 on the line, 1 at the outer edge
    const reach = (fenceDistance(field, Math.max(-line, Math.min(line, a))) + 12) * (1 - 0.72 * over);
    const p = toScreen(cam, ...polar(Math.max(reach, 58), a));
    if (a === -(line + wide)) ctx.moveTo(p.x, p.y);
    else ctx.lineTo(p.x, p.y);
  }
  ctx.lineTo(home0.x, home0.y);
  ctx.closePath();
  ctx.fill();
  fencePath(0);
  ctx.fillStyle = COLORS.dirtDark;
  ctx.fill();
  fencePath(-13);
  ctx.fillStyle = COLORS.grass;
  ctx.fill();

  // Mowing stripes, kept inside the grass.
  ctx.save();
  fencePath(-13);
  ctx.clip();
  ctx.fillStyle = 'rgba(255, 255, 255, 0.035)';
  for (let d = 150; d < field.fence.center_ft; d += 60) {
    ctx.beginPath();
    for (let a = -line; a <= line; a += 3) {
      const p = toScreen(cam, ...polar(d + 30, a));
      if (a === -line) ctx.moveTo(p.x, p.y);
      else ctx.lineTo(p.x, p.y);
    }
    for (let a = line; a >= -line; a -= 3) {
      const p = toScreen(cam, ...polar(d, a));
      ctx.lineTo(p.x, p.y);
    }
    ctx.closePath();
    ctx.fill();
  }

  // The home team's logo, painted on the grass in centre field, under the players.
  if (homeLogo) {
    const at = toScreen(cam, 0, field.fence.center_ft * 0.66);
    const size = 92 * cam.scale;
    ctx.globalAlpha = 0.3;
    drawFitted(ctx, homeLogo, at.x - size / 2, at.y - size / 2, size, size);
    ctx.globalAlpha = 1;
  }

  // The infield dirt: an arc from the mound, and the cutouts around home.
  const mound = toScreen(cam, field.mound[0], field.mound[1]);
  ctx.fillStyle = COLORS.dirt;
  ctx.beginPath();
  ctx.arc(mound.x, mound.y, 95 * cam.scale, 0, Math.PI * 2);
  ctx.fill();
  ctx.restore();

  const home = toScreen(cam, 0, 0);
  ctx.fillStyle = COLORS.dirt;
  ctx.beginPath();
  ctx.arc(home.x, home.y, 13 * cam.scale, 0, Math.PI * 2);
  ctx.fill();

  // Infield grass: the square inside the basepaths.
  const inset = 5;
  const b1 = field.bases['1'];
  const b2 = field.bases['2'];
  const b3 = field.bases['3'];
  const corners: Array<[number, number]> = [[0, inset * 1.4], [b1[0] - inset, b1[1]], [0, b2[1] - inset * 1.4], [b3[0] + inset, b3[1]]];
  ctx.beginPath();
  corners.forEach(([x, y], i) => {
    const p = toScreen(cam, x, y);
    if (i === 0) ctx.moveTo(p.x, p.y);
    else ctx.lineTo(p.x, p.y);
  });
  ctx.closePath();
  ctx.fillStyle = COLORS.infieldGrass;
  ctx.fill();

  ctx.fillStyle = COLORS.dirt;
  ctx.beginPath();
  ctx.arc(mound.x, mound.y, 9 * cam.scale, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = COLORS.chalk;
  ctx.fillRect(mound.x - 1 * cam.scale, mound.y - 0.25 * cam.scale, 2 * cam.scale, Math.max(0.5 * cam.scale, 1.5));

  // Foul lines.
  ctx.strokeStyle = COLORS.chalk;
  ctx.lineWidth = Math.max(1.2, 0.35 * cam.scale);
  for (const sign of [-1, 1]) {
    const far = toScreen(cam, ...polar(fenceDistance(field, line), sign * line));
    // From the front of the batter's box, not through it.
    const near = toScreen(cam, ...polar(4.3, sign * line));
    ctx.beginPath();
    ctx.moveTo(near.x, near.y);
    ctx.lineTo(far.x, far.y);
    ctx.stroke();
  }

  // Bases and home plate.
  const size = Math.max(4, 2.6 * cam.scale);
  for (const b of [b1, b2, b3]) {
    const p = toScreen(cam, b[0], b[1]);
    ctx.save();
    ctx.translate(p.x, p.y);
    ctx.rotate(Math.PI / 4);
    ctx.fillStyle = COLORS.chalk;
    ctx.fillRect(-size / 2, -size / 2, size, size);
    ctx.restore();
  }
  ctx.fillStyle = COLORS.chalk;
  ctx.beginPath();
  ctx.moveTo(home.x - size / 2, home.y - size / 2);
  ctx.lineTo(home.x + size / 2, home.y - size / 2);
  ctx.lineTo(home.x + size / 2, home.y);
  ctx.lineTo(home.x, home.y + size / 2);
  ctx.lineTo(home.x - size / 2, home.y);
  ctx.closePath();
  ctx.fill();
}

export function drawMarker(ctx: Ctx2D, x: number, y: number, r: number, c: MarkerColors, label: string, alpha: number, face?: unknown): void {
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.fillStyle = 'rgba(0, 0, 0, 0.28)';
  ctx.beginPath();
  ctx.ellipse(x + 1.5, y + r * 0.55, r * 0.95, r * 0.5, 0, 0, Math.PI * 2);
  ctx.fill();
  ctx.beginPath();
  ctx.arc(x, y, r, 0, Math.PI * 2);
  ctx.fillStyle = c.fill;
  ctx.fill();
  if (face) {
    // The player's face in the marker, with his number on a badge.
    ctx.save();
    ctx.beginPath();
    ctx.arc(x, y, r - 1, 0, Math.PI * 2);
    ctx.clip();
    ctx.fillStyle = '#dfe6ee';
    ctx.fillRect(x - r, y - r, r * 2, r * 2);
    ctx.drawImage(face, x - r, y - r, r * 2, r * 2);
    ctx.restore();
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.lineWidth = Math.max(2, r * 0.16);
    ctx.strokeStyle = c.ring;
    ctx.stroke();
    if (label) {
      const br = Math.max(7, r * 0.5);
      ctx.beginPath();
      ctx.arc(x + r * 0.78, y + r * 0.78, br, 0, Math.PI * 2);
      ctx.fillStyle = c.fill;
      ctx.fill();
      ctx.lineWidth = 1.5;
      ctx.strokeStyle = c.ring;
      ctx.stroke();
      ctx.fillStyle = c.text;
      ctx.font = font(Math.round(br * 1.2), 800);
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(label, x + r * 0.78, y + r * 0.78 + 1);
    }
    ctx.restore();
    return;
  }
  ctx.lineWidth = Math.max(1.5, r * 0.2);
  ctx.strokeStyle = c.ring;
  ctx.stroke();
  if (label) {
    ctx.fillStyle = c.text;
    ctx.font = font(Math.round(r * (label.length > 1 ? 1.05 : 1.25)), 800);
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(label, x, y + r * 0.08);
  }
  ctx.restore();
}

const CALLOUT: Record<string, { text: string; color: string }> = {
  out: { text: 'OUT', color: COLORS.bad },
  safe: { text: 'SAFE', color: COLORS.good },
  error: { text: 'ERROR', color: COLORS.warn },
  catch: { text: 'CAUGHT', color: COLORS.info },
  home_run: { text: 'HOME RUN', color: COLORS.warn },
};
const CALLOUT_MS = 1300;

function drawBadge(ctx: Ctx2D, text: string, x: number, y: number, color: string, alpha: number, px = 17): void {
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.font = font(px, 800);
  const w = ctx.measureText(text).width + px * 0.9;
  roundRect(ctx, x - w / 2, y - px * 0.75, w, px * 1.5, 5);
  ctx.fillStyle = 'rgba(8, 14, 26, 0.9)';
  ctx.fill();
  ctx.lineWidth = 2;
  ctx.strokeStyle = color;
  ctx.stroke();
  ctx.fillStyle = color;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(text, x, y + 1);
  ctx.restore();
}

export interface FieldMoment {
  beat: Beat;
  /** Milliseconds into the play (held at its end during the result hold). */
  tMs: number;
  /** True once the play is over and its result is on screen. */
  finished: boolean;
}

export function drawFieldScene(ctx: Ctx2D, view: MatchupView, cast: Cast, m: FieldMoment, width: number, height: number): void {
  const tracks = m.beat.field_tracks;
  if (!tracks) return;
  const cam = cameraFor(view, tracks, width, height);
  const t = m.tMs;
  drawPark(ctx, cam, view.field, cast.assets.logos.home);

  const faces = cast.assets.faces;
  const r = faces.size ? Math.max(15, Math.min(20, cam.scale * 6.5)) : Math.max(10, Math.min(14, cam.scale * 4.8));
  const ball = ballAt(tracks.ball, t);

  // Runners over fielders, so a slide into a covered base stays visible.
  const order = [...tracks.players].sort((a, b) => Number(a.role === 'runner' || a.role === 'batter') - Number(b.role === 'runner' || b.role === 'batter'));
  const positions = new Map<number, { x: number; y: number }>();
  for (const track of order) {
    const p = playerAt(track.keyframes, t);
    const s = toScreen(cam, p.x, p.y);
    const offence = track.role === 'runner' || track.role === 'batter';
    if (offence) positions.set(track.player_id, s);
    const person = cast.people.get(track.player_id);
    const last = track.keyframes[track.keyframes.length - 1]!;
    const done = t >= last.t_ms;
    let alpha = 1;
    if (offence && done && (last.state === 'out' || last.state === 'score')) {
      // He leaves the picture once his part is over.
      alpha = Math.max(0, 1 - (t - last.t_ms) / 700) * 0.9;
      if (m.finished) alpha = 0;
    }
    if (alpha <= 0.02) continue;
    // Every icon is the same size, offence and defence.
    drawMarker(ctx, s.x, s.y, r, offence ? cast.battingColors : cast.fieldingColors, person?.jersey_number ?? '', alpha, faces.get(track.player_id));
    // Names for the people in the play: anyone moving, and the batter.
    if (p.moving || track.role === 'batter' || ['catch', 'throw', 'field', 'error'].includes(p.state)) {
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.font = font(13, 700);
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      outlinedText(ctx, lastName(person?.name).toUpperCase(), s.x, s.y + r + 9);
      ctx.restore();
    }
  }

  if (ball) {
    const s = toScreen(cam, ball.x, ball.y);
    // Height: the ball rises off its shadow and grows, joined to it by a
    // thin line, so a fly ball never reads as a ball on the grass.
    const lift = ball.z * cam.scale * 1.0;
    const br = Math.max(4, Math.min(5.5, cam.scale * 1.5)) * (1 + Math.min(ball.z, 90) / 45);
    ctx.save();
    if (ball.z > 0.5) {
      ctx.fillStyle = 'rgba(0, 0, 0, 0.34)';
      ctx.beginPath();
      ctx.ellipse(s.x, s.y, br * 0.8, br * 0.42, 0, 0, Math.PI * 2);
      ctx.fill();
    }
    if (ball.live && ball.z > 6) {
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.45)';
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 4]);
      ctx.beginPath();
      ctx.moveTo(s.x, s.y);
      ctx.lineTo(s.x, s.y - lift);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.font = font(12, 700);
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      outlinedText(ctx, `${Math.round(ball.z)} FT UP`, s.x + br + 5, s.y - lift);
    }
    ctx.fillStyle = COLORS.ball;
    ctx.strokeStyle = 'rgba(0, 0, 0, 0.55)';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.arc(s.x, s.y - lift, br, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    ctx.restore();
  }

  // Calls: where they happened, for a moment after they happen.
  for (const a of tracks.anchors) {
    const call = CALLOUT[a.label];
    if (!call) continue;
    const age = t - a.t_ms;
    if (age < 0 || age > CALLOUT_MS || (m.finished && a.label === 'home_run')) continue;
    const alpha = m.finished ? 1 : Math.min(1, age / 120) * Math.min(1, (CALLOUT_MS - age) / 300 + 0.25);
    if (a.label === 'home_run') {
      drawBadge(ctx, call.text, width / 2, MARGIN.top + 26, call.color, alpha, 30);
      continue;
    }
    let at: { x: number; y: number } | undefined;
    if (a.base && a.base >= 1 && a.base <= 3) {
      const b = view.field.bases[String(a.base) as '1' | '2' | '3'];
      at = toScreen(cam, b[0], b[1]);
    } else if (a.base === 4) {
      at = toScreen(cam, 0, 0);
    } else if (a.player_id != null) {
      const track = tracks.players.find((p) => p.player_id === a.player_id && p.role !== 'runner' && p.role !== 'batter');
      if (track) {
        const p = playerAt(track.keyframes, a.t_ms);
        at = toScreen(cam, p.x, p.y);
      }
    }
    if (at) drawBadge(ctx, call.text, at.x, at.y - r - 16, call.color, alpha);
  }

  if (m.finished) drawResult(ctx, m.beat, width, height);
}

function drawResult(ctx: Ctx2D, beat: Beat, width: number, _height: number): void {
  const display = beat.in_play?.display;
  const title = (beat.in_play ? (beat.in_play.text ?? beat.in_play.result ?? 'out') : (beat.attempt?.result ?? beat.kind)).replace(/_/g, ' ').toUpperCase();
  const bits: string[] = [];
  if (display?.exit_velocity_mph != null) bits.push(`${display.exit_velocity_mph.toFixed(1)} MPH`);
  if (display?.distance_ft != null && display.trajectory === 'air') bits.push(`${Math.round(display.distance_ft)} FT`);
  if (display?.contact) bits.push(display.contact.toUpperCase());
  // Top right, level with the score bug and clear of the field.
  const w = 420;
  const h = 70;
  const x = width - w - 16;
  const y = 14;
  ctx.save();
  roundRect(ctx, x, y, w, h, 10);
  ctx.fillStyle = COLORS.panel;
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.strokeStyle = COLORS.panelEdge;
  ctx.stroke();
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillStyle = COLORS.text;
  ctx.font = font(title.length > 26 ? 22 : 28, 800);
  ctx.fillText(title, x + w / 2, y + (bits.length ? 26 : 36), w - 30);
  if (bits.length) {
    ctx.fillStyle = COLORS.dim;
    ctx.font = font(16, 600);
    ctx.fillText(bits.join('   ·   '), x + w / 2, y + 53, w - 30);
  }
  ctx.restore();
}
