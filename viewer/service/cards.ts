/**
 * Still cards for Discord: league news drawn in the replay's look.
 *
 *   hot_cold   the hottest and coldest teams over their last ten games
 *   leaders    the hitters or pitchers of the week
 *   standings  standings with playoff odds
 *   signing    a free-agent signing
 *   commit     a college commitment
 *   draft_pick a draft pick
 *   classes    the recruiting class rankings
 *   list       a round-up: the week's other commitments or signings
 *
 * Each takes plain data (the API decides what goes on a card) and returns a PNG.
 */
import { createCanvas, type Canvas, type Image, type SKRSContext2D } from '@napi-rs/canvas';
import { faceTile, logo } from '../scripts/node-assets.js';
import type { FaceData } from '../src/faces.js';
import { COLORS, font, textOn, type FontWeight } from '../src/theme.js';

type Ctx = SKRSContext2D;

export interface CardTeam {
  abbrev: string; city?: string | null; nick?: string | null; name?: string | null;
  c1?: string | null; c2?: string | null; c3?: string | null; logo?: string | null;
}
export interface CardPlayer { name: string; face?: FaceData | null; [key: string]: unknown }

const W = 1200;
const LEAGUE_LOGOS: Record<string, string> = {
  MLB: 'https://calebrose.io/simfba-logo-cdn/icons/simplb.png',
  CBL: 'https://calebrose.io/simfba-logo-cdn/icons/simcbl.png',
};
const HOT = '#fb923c';
const COLD = '#60a5fa';
const PANEL = 'rgba(255, 255, 255, 0.045)';
const EDGE = 'rgba(255, 255, 255, 0.10)';

// --------------------------------------------------------------------------- //
// Drawing helpers
// --------------------------------------------------------------------------- //

function text(ctx: Ctx, value: string, x: number, y: number, px: number, weight: FontWeight = 600,
              color: string = COLORS.text, align: 'left' | 'center' | 'right' = 'left', maxWidth?: number): number {
  let size = px;
  ctx.font = font(size, weight);
  while (maxWidth && ctx.measureText(value).width > maxWidth && size > 10) {
    size -= 1;
    ctx.font = font(size, weight);
  }
  ctx.fillStyle = color;
  ctx.textAlign = align;
  ctx.textBaseline = 'alphabetic';
  ctx.fillText(value, x, y);
  return ctx.measureText(value).width;
}

function spaced(value: string): string {
  return value.toUpperCase().split('').join(' ');
}

function roundRect(ctx: Ctx, x: number, y: number, w: number, h: number, r: number): void {
  ctx.beginPath();
  ctx.roundRect(x, y, w, h, r);
}

function panel(ctx: Ctx, x: number, y: number, w: number, h: number, fill: string = PANEL): void {
  roundRect(ctx, x, y, w, h, 14);
  ctx.fillStyle = fill;
  ctx.fill();
  ctx.strokeStyle = EDGE;
  ctx.lineWidth = 1;
  ctx.stroke();
}

function fitted(ctx: Ctx, image: Image | null, x: number, y: number, w: number, h: number): void {
  if (!image) return;
  const k = Math.min(w / image.width, h / image.height);
  ctx.drawImage(image, x + (w - image.width * k) / 2, y + (h - image.height * k) / 2, image.width * k, image.height * k);
}

async function face(ctx: Ctx, player: CardPlayer, team: CardTeam, cx: number, cy: number, r: number): Promise<void> {
  const ring = team.c1 || '#334155';
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.fillStyle = '#dfe5ee';
  ctx.fill();
  if (player.face) {
    const tile: Canvas = await faceTile(player.face, [team.c1 || '#333333', team.c2 || '#ffffff', team.c3 || team.c1 || '#333333'], Math.round(r * 4));
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.clip();
    ctx.drawImage(tile, cx - r, cy - r, r * 2, r * 2);
    ctx.restore();
  }
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.lineWidth = Math.max(3, r * 0.07);
  ctx.strokeStyle = ring;
  ctx.stroke();
  ctx.beginPath();
  ctx.arc(cx, cy, r + ctx.lineWidth / 2 + 1, 0, Math.PI * 2);
  ctx.lineWidth = 2;
  ctx.strokeStyle = 'rgba(255,255,255,0.75)';
  ctx.stroke();
}

function star(ctx: Ctx, cx: number, cy: number, r: number, on: boolean): void {
  ctx.beginPath();
  for (let i = 0; i < 10; i++) {
    const a = -Math.PI / 2 + (i * Math.PI) / 5;
    const rad = i % 2 === 0 ? r : r * 0.45;
    ctx.lineTo(cx + Math.cos(a) * rad, cy + Math.sin(a) * rad);
  }
  ctx.closePath();
  ctx.fillStyle = on ? COLORS.warn : 'rgba(255,255,255,0.14)';
  ctx.fill();
}

function stars(ctx: Ctx, x: number, cy: number, r: number, count: number): void {
  for (let i = 0; i < 5; i++) star(ctx, x + r + i * r * 2.4, cy, r, i < count);
}

function money(value: number): string {
  if (value >= 1e6) return `$${(value / 1e6).toFixed(value >= 1e8 ? 0 : 1)}M`;
  if (value >= 1e3) return `$${Math.round(value / 1e3)}K`;
  return `$${Math.round(value)}`;
}

function teamName(t: CardTeam): string {
  return t.nick && t.city ? `${t.city} ${t.nick}` : t.name || t.abbrev;
}

/** Background, heading and league mark. Returns the canvas and its context. */
async function sheet(h: number, league: string, kicker: string, title: string, accent: string = COLORS.info): Promise<{ canvas: Canvas; ctx: Ctx }> {
  const canvas = createCanvas(W, h);
  const ctx = canvas.getContext('2d');
  const bg = ctx.createLinearGradient(0, 0, W, h);
  bg.addColorStop(0, '#111c30');
  bg.addColorStop(1, '#080d18');
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, W, h);
  // Faint mown-grass bands, the replay field's signature.
  ctx.save();
  ctx.globalAlpha = 0.035;
  ctx.fillStyle = '#ffffff';
  ctx.translate(W * 0.7, -h * 0.2);
  ctx.rotate(0.5);
  for (let i = 0; i < 12; i += 2) ctx.fillRect(i * 70, -200, 70, h * 2.4);
  ctx.restore();
  ctx.fillStyle = accent;
  ctx.fillRect(48, 34, 6, 70);
  text(ctx, spaced(kicker), 70, 56, 19, 700, COLORS.dim);
  text(ctx, title.toUpperCase(), 70, 101, 46, 800, COLORS.text, 'left', W - 260);
  fitted(ctx, await logo(LEAGUE_LOGOS[league]), W - 48 - 150, 30, 150, 76);
  return { canvas, ctx };
}

function png(canvas: Canvas): Buffer {
  return canvas.toBuffer('image/png');
}

// --------------------------------------------------------------------------- //
// Hot and cold
// --------------------------------------------------------------------------- //

export interface HotColdRow { team: CardTeam; w: number; l: number; diff: number; streak: string; season: string }
export interface HotColdData { league: string; week: number; hot: HotColdRow[]; cold: HotColdRow[] }

export async function hotColdCard(d: HotColdData): Promise<Buffer> {
  const { canvas, ctx } = await sheet(675, d.league, `${d.league} · Week ${d.week} · Last 10 games`, "Who's hot, who's not", HOT);
  const side = async (rows: HotColdRow[], x: number, label: string, color: string): Promise<void> => {
    panel(ctx, x, 132, 540, 510);
    roundRect(ctx, x, 132, 540, 50, 14);
    ctx.fillStyle = color;
    ctx.globalAlpha = 0.16;
    ctx.fill();
    ctx.globalAlpha = 1;
    text(ctx, spaced(label), x + 22, 166, 24, 800, color);
    text(ctx, spaced('Last 10'), x + 340, 165, 14, 700, COLORS.dim, 'center');
    text(ctx, spaced('Run diff'), x + 420, 165, 14, 700, COLORS.dim, 'center');
    text(ctx, spaced('Streak'), x + 496, 165, 14, 700, COLORS.dim, 'center');
    let y = 190;
    for (const r of rows.slice(0, 5)) {
      ctx.fillStyle = r.team.c1 || '#334155';
      ctx.fillRect(x + 14, y + 12, 5, 62);
      fitted(ctx, await logo(r.team.logo), x + 30, y + 12, 62, 62);
      text(ctx, teamName(r.team), x + 106, y + 44, 27, 700, COLORS.text, 'left', 190);
      text(ctx, `${r.season} this season`, x + 106, y + 68, 17, 600, COLORS.dim);
      text(ctx, `${r.w}-${r.l}`, x + 340, y + 56, 40, 800, COLORS.text, 'center');
      text(ctx, `${r.diff > 0 ? '+' : ''}${r.diff}`, x + 420, y + 54, 28, 700, r.diff >= 0 ? COLORS.good : COLORS.bad, 'center');
      const won = r.streak.startsWith('W');
      roundRect(ctx, x + 468, y + 28, 56, 32, 8);
      ctx.fillStyle = won ? 'rgba(74,222,128,0.16)' : 'rgba(248,113,113,0.16)';
      ctx.fill();
      text(ctx, r.streak, x + 496, y + 52, 21, 800, won ? COLORS.good : COLORS.bad, 'center');
      y += 88;
      if (r !== rows[Math.min(4, rows.length - 1)]) {
        ctx.fillStyle = EDGE;
        ctx.fillRect(x + 14, y - 1, 512, 1);
      }
    }
  };
  await side(d.hot, 48, 'Hot', HOT);
  await side(d.cold, 612, 'Cold', COLD);
  return png(canvas);
}

// --------------------------------------------------------------------------- //
// Hitters / pitchers of the week
// --------------------------------------------------------------------------- //

export interface LeaderRow { player: CardPlayer; team: CardTeam; stats: [string, string][]; line?: string }
export interface LeadersData { league: string; week: number; title: string; tone?: 'hot' | 'cold'; rows: LeaderRow[] }

export async function leadersCard(d: LeadersData): Promise<Buffer> {
  const accent = d.tone === 'cold' ? COLD : COLORS.warn;
  const { canvas, ctx } = await sheet(675, d.league, `${d.league} · Week ${d.week}`, d.title, accent);
  const top = d.rows[0];
  if (top) {
    const x = 48, w = 410;
    panel(ctx, x, 132, w, 510);
    // A wash of the team's colour behind the week's best.
    ctx.save();
    roundRect(ctx, x, 132, w, 510, 14);
    ctx.clip();
    const g = ctx.createLinearGradient(0, 132, 0, 460);
    g.addColorStop(0, d.tone === 'cold' ? '#1e3a5f' : top.team.c1 || '#1e3a5f');
    g.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.globalAlpha = 0.55;
    ctx.fillStyle = g;
    ctx.fillRect(x, 132, w, 330);
    ctx.restore();
    text(ctx, '1', x + 24, 190, 54, 800, accent);
    fitted(ctx, await logo(top.team.logo), x + w - 92, 148, 70, 70);
    await face(ctx, top.player, top.team, x + w / 2, 290, 96);
    text(ctx, top.player.name.toUpperCase(), x + w / 2, 436, 38, 800, COLORS.text, 'center', w - 40);
    text(ctx, `${teamName(top.team)}${top.line ? `  ·  ${top.line}` : ''}`, x + w / 2, 466, 20, 600, COLORS.dim, 'center', w - 40);
    const cw = (w - 28) / top.stats.length;
    top.stats.forEach(([label, value], i) => {
      const cx = x + 14 + cw * i + cw / 2;
      if (i > 0) { ctx.fillStyle = EDGE; ctx.fillRect(x + 14 + cw * i, 510, 1, 96); }
      text(ctx, value, cx, 566, 40, 800, COLORS.text, 'center', cw - 10);
      text(ctx, spaced(label), cx, 596, 15, 700, COLORS.dim, 'center');
    });
  }
  const x = 482, w = 670, rh = 127.5;
  panel(ctx, x, 132, w, 510);
  for (const [i, r] of d.rows.slice(1, 5).entries()) {
    const y = 132 + rh * i;
    if (i > 0) { ctx.fillStyle = EDGE; ctx.fillRect(x + 16, y, w - 32, 1); }
    text(ctx, String(i + 2), x + 34, y + 78, 36, 800, COLORS.dim, 'center');
    await face(ctx, r.player, r.team, x + 104, y + rh / 2, 40);
    text(ctx, r.player.name, x + 162, y + 58, 28, 700, COLORS.text, 'left', 200);
    fitted(ctx, await logo(r.team.logo), x + 162, y + 70, 28, 28);
    text(ctx, `${r.team.abbrev}${r.line ? `  ·  ${r.line}` : ''}`, x + 198, y + 91, 18, 600, COLORS.dim);
    const cw = 58;
    const sx = x + w - 20 - cw * r.stats.length;
    r.stats.forEach(([label, value], k) => {
      const cx = sx + cw * k + cw / 2;
      text(ctx, value, cx, y + 70, 27, 800, COLORS.text, 'center', cw - 6);
      text(ctx, spaced(label), cx, y + 93, 13, 700, COLORS.dim, 'center');
    });
  }
  return png(canvas);
}

// --------------------------------------------------------------------------- //
// Standings and playoff odds
// --------------------------------------------------------------------------- //

export interface StandingRow { team: CardTeam; w: number; l: number; gb: number; playoff: number }
export interface StandingsData {
  league: string; week: number; games_left: number; runs?: number;
  conferences: Record<string, { division: string; teams: StandingRow[] }[]>;
}

function odds(p: number): string {
  if (p >= 0.995) return '>99%';
  if (p < 0.005) return p > 0 ? '<1%' : '—';
  return `${Math.round(p * 100)}%`;
}

export async function standingsCard(d: StandingsData): Promise<Buffer> {
  const { canvas, ctx } = await sheet(930, d.league, `${d.league} · Through week ${d.week}`, 'Standings & playoff odds', COLORS.good);
  const names: Record<string, string> = { AL: 'American League', NL: 'National League' };
  let x = 48;
  for (const [conf, divisions] of Object.entries(d.conferences)) {
    panel(ctx, x, 132, 540, 752);
    text(ctx, spaced(names[conf] ?? conf), x + 20, 166, 22, 800, COLORS.text);
    let y = 180;
    for (const div of divisions) {
      roundRect(ctx, x + 12, y, 516, 30, 6);
      ctx.fillStyle = 'rgba(255,255,255,0.07)';
      ctx.fill();
      text(ctx, spaced(div.division), x + 24, y + 21, 15, 800, COLORS.dim);
      text(ctx, spaced('W'), x + 286, y + 21, 13, 700, COLORS.dim, 'center');
      text(ctx, spaced('L'), x + 326, y + 21, 13, 700, COLORS.dim, 'center');
      text(ctx, spaced('GB'), x + 372, y + 21, 13, 700, COLORS.dim, 'center');
      text(ctx, spaced('Playoffs'), x + 466, y + 21, 13, 700, COLORS.dim, 'center');
      y += 34;
      for (const r of div.teams) {
        fitted(ctx, await logo(r.team.logo), x + 22, y + 4, 30, 30);
        text(ctx, r.team.abbrev, x + 62, y + 27, 22, 800, COLORS.text);
        text(ctx, r.team.nick || '', x + 116, y + 27, 20, 600, COLORS.dim, 'left', 140);
        text(ctx, String(r.w), x + 286, y + 27, 22, 700, COLORS.text, 'center');
        text(ctx, String(r.l), x + 326, y + 27, 22, 700, COLORS.text, 'center');
        text(ctx, r.gb ? r.gb.toFixed(1).replace('.0', '') : '—', x + 372, y + 27, 20, 600, COLORS.dim, 'center');
        const bx = x + 408, bw = 54;
        roundRect(ctx, bx, y + 14, bw, 10, 5);
        ctx.fillStyle = 'rgba(255,255,255,0.09)';
        ctx.fill();
        const color = r.playoff >= 0.9 ? COLORS.good : r.playoff >= 0.4 ? COLORS.warn : r.playoff >= 0.05 ? HOT : COLORS.bad;
        if (r.playoff > 0.02) {
          roundRect(ctx, bx, y + 14, Math.max(10, bw * r.playoff), 10, 5);
          ctx.fillStyle = color;
          ctx.fill();
        }
        text(ctx, odds(r.playoff), x + 520, y + 27, 20, 800, r.playoff < 0.005 ? COLORS.dim : color, 'right');
        y += 38;
      }
      y += 10;
    }
    x += 564;
  }
  text(ctx, `Odds from ${d.games_left} remaining games, played out ${(d.runs ?? 3000).toLocaleString('en-US')} times. Six teams per league qualify.`, 48, 910, 15, 600, COLORS.dim);
  return png(canvas);
}

// --------------------------------------------------------------------------- //
// Announcements: a signing, a commitment
// --------------------------------------------------------------------------- //

interface Announcement {
  league: string; kicker: string; player: CardPlayer; team: CardTeam;
  verb: string; headline: string; stars?: number; tiles: [string, string][];
}

async function announcementCard(a: Announcement): Promise<Buffer> {
  const h = 675;
  const canvas = createCanvas(W, h);
  const ctx = canvas.getContext('2d');
  const c1 = a.team.c1 || '#1e3a5f';
  const c2 = a.team.c2 || '#ffffff';
  ctx.fillStyle = '#0a101c';
  ctx.fillRect(0, 0, W, h);
  // The team's side of the card: a slanted block of its colour.
  ctx.beginPath();
  ctx.moveTo(0, 0); ctx.lineTo(470, 0); ctx.lineTo(370, h); ctx.lineTo(0, h);
  ctx.closePath();
  ctx.fillStyle = c1;
  ctx.fill();
  ctx.beginPath();
  ctx.moveTo(470, 0); ctx.lineTo(486, 0); ctx.lineTo(386, h); ctx.lineTo(370, h);
  ctx.closePath();
  ctx.fillStyle = c2;
  ctx.fill();
  ctx.save();
  ctx.globalAlpha = 0.16;
  fitted(ctx, await logo(a.team.logo), -70, 300, 420, 420);
  ctx.restore();
  await face(ctx, a.player, { ...a.team, c1: c2 }, 205, 300, 138);
  roundRect(ctx, 150, 438, 110, 110, 55);
  ctx.fillStyle = '#ffffff';
  ctx.fill();
  fitted(ctx, await logo(a.team.logo), 165, 453, 80, 80);
  text(ctx, spaced(a.team.abbrev), 205, 590, 24, 800, textOn(c1), 'center');

  const x = 520;
  text(ctx, spaced(a.kicker), x, 86, 20, 700, COLORS.dim);
  fitted(ctx, await logo(LEAGUE_LOGOS[a.league]), W - 48 - 130, 36, 130, 66);
  let y = 150;
  if (a.stars) { stars(ctx, x, y - 8, 15, a.stars); y += 44; }
  text(ctx, a.verb.toUpperCase(), x, y + 8, 30, 800, COLORS.warn);
  text(ctx, a.player.name.toUpperCase(), x, y + 84, 72, 800, COLORS.text, 'left', W - x - 48);
  text(ctx, a.headline, x, y + 132, 32, 700, '#d5dbe6', 'left', W - x - 48);
  const tw = (W - x - 48 - 16 * 2) / 3;
  a.tiles.slice(0, 6).forEach(([label, value], i) => {
    const tx = x + (tw + 16) * (i % 3);
    const ty = 384 + Math.floor(i / 3) * 124;
    panel(ctx, tx, ty, tw, 108);
    text(ctx, spaced(label), tx + 18, ty + 34, 15, 700, COLORS.dim);
    text(ctx, value, tx + 18, ty + 84, 38, 800, COLORS.text, 'left', tw - 32);
  });
  return png(canvas);
}

export interface SigningData {
  league: string; player: CardPlayer; team: CardTeam; years: number; total: number; aav: number;
  bonus: number; age: number; service: number; war: number; bidders: number;
}

export function signingCard(d: SigningData): Promise<Buffer> {
  const hand = d.player.ptype === 'Pitcher' ? `${d.player.pitch_hand ?? ''}HP` : 'Position player';
  return announcementCard({
    league: d.league, kicker: `${d.league} · Free agency`, player: d.player, team: d.team, verb: 'Signed',
    headline: `${teamName(d.team)}  ·  ${d.years} year${d.years === 1 ? '' : 's'}, ${money(d.total)}`,
    tiles: [['Per season', money(d.aav)], ['Signing bonus', d.bonus ? money(d.bonus) : 'None'], ['Clubs bidding', String(d.bidders)],
            ['Age', String(d.age)], ['Role', hand], ['WAR last season', d.war.toFixed(1)]],
  });
}

export interface CommitData {
  league: string; player: CardPlayer; team: CardTeam; stars: number; rank: number | null; ptype_rank: number | null; year: number;
}

export function commitCard(d: CommitData): Promise<Buffer> {
  const p = d.player;
  const inches = Number(p.height) || 0;
  const pitcher = p.ptype === 'Pitcher';
  return announcementCard({
    league: d.league, kicker: `College · ${d.year} recruiting`, player: p, team: d.team, verb: 'Committed', stars: d.stars,
    headline: `${d.team.name ?? d.team.abbrev} ${d.team.nick ?? ''}`.trim(),
    tiles: [['National rank', d.rank ? `#${d.rank}` : '—'], [pitcher ? 'Among pitchers' : 'Among hitters', d.ptype_rank ? `#${d.ptype_rank}` : '—'],
            ['Role', pitcher ? `${p.pitch_hand ?? ''}HP` : `Bats ${p.bat_hand ?? ''}`],
            ['Hometown', `${p.city ?? ''}, ${p.area ?? ''}`], ['Height', inches ? `${Math.floor(inches / 12)}'${inches % 12}"` : '—'],
            ['Age', String(p.age ?? '—')]],
  });
}

export interface DraftPickData {
  league: string; year: number; player: CardPlayer; team: CardTeam; round: number; pick: number;
  overall: number; origin: string; role: string; slot: number;
}

export function draftPickCard(d: DraftPickData): Promise<Buffer> {
  return announcementCard({
    league: d.league, kicker: `${d.league} · ${d.year} draft`, player: d.player, team: d.team,
    verb: `Round ${d.round} · Pick ${d.pick}`, headline: `Selected by the ${teamName(d.team)}`,
    tiles: [['Overall', `#${d.overall}`], ['Role', d.role], ['From', d.origin],
            ['Age', String(d.player.age ?? '—')], ['Bats / throws', `${d.player.bat_hand ?? '?'} / ${d.player.pitch_hand ?? '?'}`],
            ['Slot value', d.slot ? money(d.slot) : '—']],
  });
}

// --------------------------------------------------------------------------- //
// Recruiting classes
// --------------------------------------------------------------------------- //

export interface ClassRow { team: CardTeam; commits: number; avg: number; top: CardPlayer & { rank: number | null } }
export interface ClassesData { league: string; year: number; depth?: number; rows: ClassRow[] }

export async function classesCard(d: ClassesData): Promise<Buffer> {
  const { canvas, ctx } = await sheet(675, d.league, `College · ${d.year} recruiting`, 'Top recruiting classes', COLORS.warn);
  panel(ctx, 48, 132, W - 96, 510);
  text(ctx, spaced('Commits'), 600, 160, 13, 700, COLORS.dim, 'center');
  text(ctx, spaced(`Best ${d.depth ?? 5}`), 716, 160, 13, 700, COLORS.dim, 'center');
  text(ctx, spaced('Top recruit'), 820, 160, 13, 700, COLORS.dim);
  const rh = 58.5;
  for (const [i, r] of d.rows.slice(0, 8).entries()) {
    const y = 170 + rh * i;
    ctx.fillStyle = EDGE;
    ctx.fillRect(64, y, W - 128, 1);
    text(ctx, String(i + 1), 92, y + 41, 30, 800, i < 3 ? COLORS.warn : COLORS.dim, 'center');
    ctx.fillStyle = r.team.c1 || '#334155';
    ctx.fillRect(122, y + 9, 5, rh - 18);
    fitted(ctx, await logo(r.team.logo), 140, y + 7, 46, 46);
    text(ctx, `${r.team.name ?? r.team.abbrev}`, 202, y + 38, 27, 700, COLORS.text, 'left', 220);
    const nw = Math.min(220, ctx.measureText(`${r.team.name ?? r.team.abbrev}`).width);
    text(ctx, r.team.nick ?? '', 202 + nw + 10, y + 38, 19, 600, COLORS.dim, 'left', 130);
    text(ctx, String(r.commits), 600, y + 40, 30, 800, COLORS.text, 'center');
    stars(ctx, 668, y + 22, 8, Math.round(r.avg));
    text(ctx, r.avg.toFixed(2), 716, y + 50, 15, 700, COLORS.dim, 'center');
    await face(ctx, r.top, r.team, 842, y + rh / 2, 21);
    text(ctx, r.top.name, 876, y + 30, 21, 700, COLORS.text, 'left', 250);
    text(ctx, r.top.rank ? `#${r.top.rank} nationally` : 'Unranked', 876, y + 50, 15, 600, COLORS.dim);
  }
  return png(canvas);
}

// --------------------------------------------------------------------------- //
// Round-up list
// --------------------------------------------------------------------------- //

export interface ListRow { player: CardPlayer; team: CardTeam; sub?: string; stars?: number; value?: string; value_sub?: string }
export interface ListData {
  league: string; kicker: string; title: string; tone?: 'warn' | 'info';
  chips?: [string, string][]; rows: ListRow[]; footer?: string;
}

export async function listCard(d: ListData): Promise<Buffer> {
  // As tall as its rows need: a short round-up is a short card.
  const perCol = Math.max(1, Math.min(6, Math.ceil(d.rows.length / 2)));
  const { canvas, ctx } = await sheet(176 + 77 * perCol + 37, d.league, d.kicker, d.title, d.tone === 'info' ? COLORS.info : COLORS.warn);
  // Totals, as a row of chips under the heading.
  let cx = 48;
  for (const [label, value] of d.chips ?? []) {
    ctx.font = font(20, 800);
    const vw = ctx.measureText(value).width;
    ctx.font = font(14, 700);
    const lw = ctx.measureText(spaced(label)).width;
    const w = vw + lw + 38;
    roundRect(ctx, cx, 126, w, 36, 18);
    ctx.fillStyle = 'rgba(255,255,255,0.07)';
    ctx.fill();
    text(ctx, value, cx + 14, 151, 20, 800, COLORS.text);
    text(ctx, spaced(label), cx + 22 + vw, 150, 14, 700, COLORS.dim);
    cx += w + 10;
  }
  const rh = 77, top = 176;
  for (const col of [0, 1]) {
    const x = 48 + col * 564;
    if (!d.rows[col * perCol]) break;
    panel(ctx, x, top, 540, rh * perCol);
    for (let i = 0; i < perCol; i++) {
      const r = d.rows[col * perCol + i];
      if (!r) break;
      const y = top + rh * i;
      if (i > 0) { ctx.fillStyle = EDGE; ctx.fillRect(x + 14, y, 512, 1); }
      await face(ctx, r.player, r.team, x + 46, y + rh / 2, 26);
      text(ctx, r.player.name, x + 86, y + 34, 24, 700, COLORS.text, 'left', 220);
      text(ctx, r.sub ?? '', x + 86, y + 58, 16, 600, COLORS.dim, 'left', 220);
      fitted(ctx, await logo(r.team.logo), x + 318, y + 18, 40, 40);
      text(ctx, r.team.abbrev, x + 366, y + 46, 20, 800, COLORS.text, 'left', 70);
      if (r.stars) stars(ctx, x + 438, y + 28, 8, r.stars);
      else if (r.value) text(ctx, r.value, x + 524, y + 38, 26, 800, COLORS.text, 'right');
      if (r.value_sub) text(ctx, r.value_sub, x + 524, y + 60, 15, 600, COLORS.dim, 'right');
    }
  }
  if (d.footer) text(ctx, d.footer, W - 48, top + rh * perCol + 24, 16, 700, COLORS.dim, 'right');
  return png(canvas);
}

// --------------------------------------------------------------------------- //
// By name, for the service
// --------------------------------------------------------------------------- //

// eslint-disable-next-line @typescript-eslint/no-explicit-any
const CARDS: Record<string, (data: any) => Promise<Buffer>> = {
  hot_cold: hotColdCard, leaders: leadersCard, standings: standingsCard,
  signing: signingCard, commit: commitCard, draft_pick: draftPickCard, classes: classesCard, list: listCard,
};

export const CARD_KINDS = Object.keys(CARDS);

export function drawCard(kind: string, data: unknown): Promise<Buffer> {
  const draw = CARDS[kind];
  if (!draw) throw new Error(`unknown card '${kind}'`);
  return draw(data);
}
