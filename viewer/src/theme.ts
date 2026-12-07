/** Colours, fonts and small drawing helpers shared by both scenes. */
import { NO_ASSETS, type Assets } from './assets.js';
import type { Ctx2D } from './canvas.js';
import type { MatchupView, Person, Team } from './types.js';

/** The drawing version. Bump when the look changes; clips are cached by it. */
export const RENDER_VERSION = 2;

export const COLORS = {
  night: '#0d1626',
  panel: 'rgba(8, 14, 26, 0.86)',
  panelEdge: 'rgba(255, 255, 255, 0.14)',
  text: '#f4f6fa',
  dim: '#9aa6b8',
  grass: '#2f7d3b',
  grassDark: '#286c33',
  infieldGrass: '#358a42',
  dirt: '#b3895a',
  dirtDark: '#9c7548',
  outside: '#15291c',
  chalk: '#f5f5f0',
  ball: '#ffffff',
  good: '#4ade80',
  bad: '#f87171',
  warn: '#fbbf24',
  info: '#60a5fa',
} as const;

/**
 * The graphics font: Barlow Condensed (SIL Open Font License), shipped in
 * fonts/. Each weight is registered under its own family name, the same in
 * the browser (loadFonts) and on the server, so every machine draws the same
 * glyphs at the same widths. The fallback only shows if the fonts were not
 * loaded.
 */
export const FONT_FILES = {
  600: { family: 'SimBB Semibold', file: 'BarlowCondensed-SemiBold.ttf' },
  700: { family: 'SimBB Bold', file: 'BarlowCondensed-Bold.ttf' },
  800: { family: 'SimBB Extrabold', file: 'BarlowCondensed-ExtraBold.ttf' },
} as const;

export type FontWeight = keyof typeof FONT_FILES;

/**
 * `px` is the size the layout was drawn for. A condensed face reads smaller
 * than its point size, so it is set a little larger to fill the same space.
 */
const CONDENSED_SCALE = 1.12;

export function font(px: number, weight: FontWeight = 600): string {
  return `${weight} ${Math.round(px * CONDENSED_SCALE)}px "${FONT_FILES[weight].family}", "Arial Narrow", Arial, sans-serif`;
}

function parseHex(hex: string | null | undefined): [number, number, number] | null {
  if (!hex) return null;
  const m = /^#?([0-9a-f]{6})$/i.exec(hex.trim());
  if (!m) return null;
  const n = parseInt(m[1]!, 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}

/** Relative luminance, 0 (black) to 1 (white). */
export function luminance(hex: string | null | undefined): number {
  const rgb = parseHex(hex);
  if (!rgb) return 0.5;
  const [r, g, b] = rgb.map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  }) as [number, number, number];
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function textOn(hex: string): string {
  return luminance(hex) > 0.45 ? '#10151f' : '#ffffff';
}

export interface MarkerColors {
  fill: string;
  ring: string;
  text: string;
}

/**
 * A team's marker colours: its first colour, ringed by the first of its other
 * colours that stands apart from it. A marker must read on grass and on dirt,
 * so a ring too close to the fill is replaced by white or near-black.
 */
export function teamColors(team: Team | undefined, fallback: string): MarkerColors {
  const fill = parseHex(team?.colors[0]) ? team!.colors[0]! : fallback;
  const lf = luminance(fill);
  let ring: string | null = null;
  for (const c of [team?.colors[1], team?.colors[2]]) {
    if (parseHex(c) && Math.abs(luminance(c) - lf) > 0.25) {
      ring = c!;
      break;
    }
  }
  if (!ring) ring = lf > 0.5 ? '#10151f' : '#ffffff';
  return { fill, ring, text: textOn(fill) };
}

export interface Cast {
  assets: Assets;
  people: Map<number, Person>;
  batting: Team;
  fielding: Team;
  battingColors: MarkerColors;
  fieldingColors: MarkerColors;
}

export function castOf(view: MatchupView, assets: Assets = NO_ASSETS): Cast {
  const { home, away } = view.teams;
  const batting = view.teams.batting === home.id ? home : away;
  const fielding = view.teams.fielding === home.id ? home : away;
  return {
    assets,
    people: new Map(view.people.map((p) => [p.id, p])),
    batting,
    fielding,
    battingColors: teamColors(batting, '#c0392b'),
    fieldingColors: teamColors(fielding, '#1f4e8c'),
  };
}

export function lastName(name: string | null | undefined): string {
  if (!name) return '';
  const parts = name.trim().split(/\s+/);
  return parts[parts.length - 1] ?? '';
}

/** Text with a dark outline, readable over grass, dirt or a marker. */
export function outlinedText(ctx: Ctx2D, text: string, x: number, y: number, fill: string = COLORS.text): void {
  ctx.lineJoin = 'round';
  ctx.lineWidth = 3;
  ctx.strokeStyle = 'rgba(0, 0, 0, 0.75)';
  // strokeText is not on every canvas the clips run on; four offset fills do the job.
  ctx.fillStyle = 'rgba(0, 0, 0, 0.75)';
  for (const [dx, dy] of [[-1, 0], [1, 0], [0, -1], [0, 1]] as const) ctx.fillText(text, x + dx, y + dy);
  ctx.fillStyle = fill;
  ctx.fillText(text, x, y);
}

export function titleCase(text: string | null | undefined): string {
  return (text ?? '').replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}
