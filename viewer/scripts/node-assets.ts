/**
 * Server-side assets for rendering: face tiles and logos as canvases/images.
 * Logos are fetched once from their URL and cached in reference/assets/.
 */
import { createCanvas, GlobalFonts, loadImage, type Canvas, type Image } from '@napi-rs/canvas';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { Assets } from '../src/assets.js';
import { FACE_CROP, type FaceData, type FaceTeamColors } from '../src/faces.js';
import { faceSvg } from '../src/faces-node.js';
import { FONT_FILES } from '../src/theme.js';
import type { MatchupView } from '../src/types.js';

const cacheDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'reference', 'assets');
const fontsDir = join(dirname(fileURLToPath(import.meta.url)), '..', 'fonts');

/** Register the graphics fonts with the server canvas. Safe to call more than once. */
export function registerFonts(): void {
  for (const f of Object.values(FONT_FILES)) {
    if (!GlobalFonts.has(f.family)) GlobalFonts.registerFromPath(join(fontsDir, f.file), f.family);
  }
}
registerFonts();
const tiles = new Map<string, Canvas>();

/** A square raster of a player's head and shoulders, ready to clip into a circle. */
export async function faceTile(face: FaceData, team: FaceTeamColors, size: number): Promise<Canvas> {
  const key = `${JSON.stringify(face)}|${team.join(',')}|${size}`;
  const hit = tiles.get(key);
  if (hit) return hit;
  const img = await loadImage(Buffer.from(faceSvg(face, team)));
  const tile = createCanvas(size, size);
  const k = size / FACE_CROP.size;
  tile.getContext('2d').drawImage(img, -FACE_CROP.x * k, -FACE_CROP.y * k, 400 * k, 600 * k);
  tiles.set(key, tile);
  return tile;
}

/** Faces and logos for a view, for rendering on the server. */
export async function loadNodeAssets(view: MatchupView): Promise<Assets> {
  const assets: Assets = { faces: new Map(), logos: { home: null, away: null, league: null } };
  const teams = new Map([[view.teams.home.id, view.teams.home], [view.teams.away.id, view.teams.away]]);
  for (const p of view.people) {
    if (p.face) assets.faces.set(p.id, await faceTile(p.face as FaceData, teams.get(p.team_id)?.colors ?? ['#333333', '#ffffff', '#333333'], 160));
  }
  if (view.umpire?.face) assets.faces.set(view.umpire.id, await faceTile(view.umpire.face as FaceData, ['#1f2937', '#9ca3af', '#111827'], 160));
  assets.logos.home = await logo(view.teams.home.logo_url);
  assets.logos.away = await logo(view.teams.away.logo_url);
  assets.logos.league = await logo(view.league?.logo_url);
  return assets;
}

export async function logo(url: string | null | undefined): Promise<Image | null> {
  if (!url) return null;
  mkdirSync(cacheDir, { recursive: true });
  const file = join(cacheDir, `${createHash('sha1').update(url).digest('hex').slice(0, 16)}.img`);
  try {
    if (!existsSync(file)) {
      const res = await fetch(url);
      if (!res.ok) return null;
      writeFileSync(file, Buffer.from(await res.arrayBuffer()));
    }
    return await loadImage(readFileSync(file));
  } catch {
    return null;
  }
}
