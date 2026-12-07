/**
 * The broadcast furniture: the score bug (top left) and the matchup bar along
 * the bottom, which carries the league logo at its right-hand end.
 */
import { drawFitted, fittedWidth, teamLogo, type Assets } from './assets.js';
import { roundRect, type Ctx2D } from './canvas.js';
import { COLORS, font, lastName, teamColors, textOn } from './theme.js';
import type { BaseState, Count, MatchupView, Score, Team } from './types.js';

export interface GameState {
  score: Score;
  outs: number;
  count: Count;
  bases: BaseState;
  /** Pitches the pitcher has thrown in the game, or null when not known. */
  pitchCount: number | null;
}

const BUG = { x: 16, y: 14, w: 410, h: 68 };

export function drawScoreBug(ctx: Ctx2D, view: MatchupView, assets: Assets, state: GameState): void {
  const { x, y, w, h } = BUG;
  const { home, away } = view.teams;

  ctx.save();
  roundRect(ctx, x, y, w, h, 8);
  ctx.fillStyle = COLORS.panel;
  ctx.fill();
  ctx.lineWidth = 1;
  ctx.strokeStyle = COLORS.panelEdge;
  ctx.stroke();

  // Two team rows: logo, abbreviation on the team colour, score.
  const rowH = (h - 10) / 2;
  const rows: Array<[Team, number, boolean]> = [
    [away, state.score.away, view.matchup.half === 'top'],
    [home, state.score.home, view.matchup.half === 'bottom'],
  ];
  rows.forEach(([team, score, batting], i) => {
    const ry = y + 5 + i * rowH;
    const fill = teamColors(team, i === 0 ? '#c0392b' : '#1f4e8c').fill;
    roundRect(ctx, x + 6, ry + 1, 118, rowH - 2, 4);
    ctx.fillStyle = fill;
    ctx.fill();
    const logo = teamLogo(view, assets, team);
    let textX = x + 16;
    if (logo) {
      // The logo on a white chip, so any logo reads on any team colour.
      ctx.fillStyle = '#ffffff';
      ctx.beginPath();
      ctx.arc(x + 21, ry + rowH / 2, 11.5, 0, Math.PI * 2);
      ctx.fill();
      drawFitted(ctx, logo, x + 12, ry + rowH / 2 - 9, 18, 18);
      textX = x + 40;
    }
    ctx.fillStyle = textOn(fill);
    ctx.font = font(19, 700);
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText((team.abbrev ?? '').toUpperCase(), textX, ry + rowH / 2 + 1, 80);
    ctx.fillStyle = COLORS.text;
    ctx.font = font(24, 800);
    ctx.textAlign = 'center';
    ctx.fillText(String(score), x + 146, ry + rowH / 2 + 1);
    if (batting) {
      ctx.fillStyle = COLORS.warn;
      ctx.beginPath();
      ctx.arc(x + 168, ry + rowH / 2, 3, 0, Math.PI * 2);
      ctx.fill();
    }
  });

  // Inning.
  const ix = x + 198;
  ctx.fillStyle = COLORS.text;
  ctx.font = font(22, 700);
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(String(view.matchup.inning), ix, y + h / 2 + 9);
  ctx.fillStyle = COLORS.warn;
  ctx.beginPath();
  if (view.matchup.half === 'top') {
    ctx.moveTo(ix, y + 12);
    ctx.lineTo(ix + 7, y + 22);
    ctx.lineTo(ix - 7, y + 22);
  } else {
    ctx.moveTo(ix, y + 24);
    ctx.lineTo(ix + 7, y + 14);
    ctx.lineTo(ix - 7, y + 14);
  }
  ctx.closePath();
  ctx.fill();

  // Bases, lit when occupied, with the outs beneath.
  const bx = x + 250;
  const by = y + 28;
  const s = 9;
  const spots: Array<[keyof BaseState, number, number]> = [
    ['1B', bx + 14, by],
    ['2B', bx, by - 14],
    ['3B', bx - 14, by],
  ];
  for (const [key, cx, cy] of spots) {
    ctx.beginPath();
    ctx.moveTo(cx, cy - s);
    ctx.lineTo(cx + s, cy);
    ctx.lineTo(cx, cy + s);
    ctx.lineTo(cx - s, cy);
    ctx.closePath();
    ctx.fillStyle = state.bases[key] != null ? COLORS.warn : 'rgba(255, 255, 255, 0.16)';
    ctx.fill();
  }
  for (let i = 0; i < 3; i++) {
    ctx.beginPath();
    ctx.arc(bx - 11 + i * 11, y + h - 12, 4, 0, Math.PI * 2);
    ctx.fillStyle = i < state.outs ? COLORS.bad : 'rgba(255, 255, 255, 0.16)';
    ctx.fill();
  }

  // Count.
  ctx.fillStyle = COLORS.text;
  ctx.font = font(27, 800);
  ctx.textAlign = 'center';
  ctx.fillText(`${Math.min(state.count.balls, 4)}-${Math.min(state.count.strikes, 3)}`, x + 312, y + h / 2 - 6);
  ctx.fillStyle = COLORS.dim;
  ctx.font = font(12, 600);
  ctx.fillText(`${state.outs} OUT${state.outs === 1 ? '' : 'S'}`, x + 312, y + h - 13);

  // The pitcher's pitch count.
  if (state.pitchCount != null) {
    ctx.fillStyle = 'rgba(255, 255, 255, 0.12)';
    ctx.fillRect(x + 346, y + 10, 1, h - 20);
    ctx.fillStyle = COLORS.text;
    ctx.font = font(22, 700);
    ctx.fillText(String(state.pitchCount), x + 378, y + h / 2 - 6);
    ctx.fillStyle = COLORS.dim;
    ctx.font = font(12, 600);
    ctx.fillText('PITCHES', x + 378, y + h - 13);
  }
  ctx.restore();
}

/** The bar along the bottom: who is at bat, who is pitching, what just happened, the league. */
export function drawTicker(ctx: Ctx2D, view: MatchupView, assets: Assets, width: number, height: number, text: string, detail: string): void {
  const h = 40;
  const y = height - h;
  ctx.save();
  ctx.fillStyle = COLORS.panel;
  ctx.fillRect(0, y, width, h);
  ctx.fillStyle = COLORS.panelEdge;
  ctx.fillRect(0, y, width, 1);

  ctx.textBaseline = 'middle';
  ctx.textAlign = 'left';
  ctx.font = font(13, 600);
  ctx.fillStyle = COLORS.dim;
  ctx.fillText('AT BAT', 16, y + 13);
  ctx.fillText('PITCHING', 220, y + 13);
  ctx.font = font(19, 700);
  ctx.fillStyle = COLORS.text;
  ctx.fillText(lastName(view.matchup.batter?.name).toUpperCase(), 16, y + 28, 190);
  ctx.fillText(lastName(view.matchup.pitcher?.name).toUpperCase(), 220, y + 28, 190);

  // The league logo closes the bar on the right, at its own proportions.
  const league = assets.logos.league;
  const logoH = h - 8;
  const logoW = Math.min(fittedWidth(league, logoH), 90);
  let right = width - 16;
  if (league && logoW > 0) {
    drawFitted(ctx, league, width - 12 - logoW, y + 4, logoW, logoH);
    right = width - 12 - logoW - 14;
  }

  ctx.textAlign = 'right';
  ctx.fillStyle = COLORS.text;
  ctx.font = font(detail ? 18 : 21, 700);
  ctx.fillText(text.toUpperCase(), right, y + (detail ? 13 : 21), right - 430);
  if (detail) {
    ctx.font = font(13, 600);
    ctx.fillStyle = COLORS.dim;
    ctx.fillText(detail.toUpperCase(), right, y + 29, right - 430);
  }
  ctx.restore();
}
