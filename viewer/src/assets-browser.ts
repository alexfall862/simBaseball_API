/** Loading faces and logos in a browser. */
import { NO_ASSETS, type Assets } from './assets.js';
import type { ImageLike } from './canvas.js';
import { display } from 'facesjs';
import { FACE_CROP, faceConfig, type FaceData, type FaceTeamColors } from './faces.js';
import { FONT_FILES } from './theme.js';
import type { MatchupView } from './types.js';

/**
 * Register the graphics fonts from `fontsBaseUrl` (the folder holding the
 * .ttf files). Await once per page, before the first frame: text drawn before
 * the fonts arrive uses a fallback with different widths.
 */
export async function loadFonts(fontsBaseUrl: string): Promise<void> {
  const base = fontsBaseUrl.replace(/\/$/, '');
  await Promise.all(
    Object.entries(FONT_FILES).map(async ([weight, f]) => {
      const face = new FontFace(f.family, `url(${base}/${f.file})`, { weight });
      await face.load();
      (document.fonts as unknown as { add(face: FontFace): void }).add(face);
    }),
  );
}

const images = new Map<string, Promise<HTMLImageElement | null>>();

/** An image by URL, fetched once per page (a game plays the same logos seventy times). */
function cachedImage(src: string): Promise<HTMLImageElement | null> {
  let hit = images.get(src);
  if (!hit) {
    hit = image(src);
    images.set(src, hit);
  }
  return hit;
}

/**
 * The face SVG in a browser: facesjs `display` into an element in the page
 * (the way the interface draws faces), serialised. facesjs measures parts as
 * it places them, which needs the element laid out, so it is drawn in the
 * page, off screen, then removed.
 */
function browserFaceSvg(face: FaceData, colors: FaceTeamColors): string {
  const host = document.createElement('div');
  host.style.cssText = 'position:absolute;left:-10000px;top:0;width:400px;height:600px;visibility:hidden;pointer-events:none';
  document.body.appendChild(host);
  try {
    display(host, faceConfig(face, colors));
    const el = host.querySelector('svg');
    if (!el) throw new Error('facesjs drew no svg');
    if (!el.getAttribute('xmlns')) el.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
    // facesjs sizes its root at 100%, which has no size inside an <img>: pin its 400 x 600 box.
    return new XMLSerializer().serializeToString(el).replace(/^<svg([^>]*?) width="100%" height="100%"/, '<svg$1 width="400" height="600"');
  } finally {
    host.remove();
  }
}

function image(src: string): Promise<HTMLImageElement | null> {
  return new Promise((resolve) => {
    // No crossOrigin: a logo host without CORS headers would refuse to load,
    // and the renderer never reads pixels back.
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => resolve(null);
    img.src = src;
  });
}

const tiles = new Map<string, ImageLike>();

async function faceTile(key: string, face: FaceData, colors: FaceTeamColors, size: number): Promise<ImageLike | null> {
  const hit = tiles.get(key);
  if (hit) return hit;
  let svg: string;
  try {
    svg = browserFaceSvg(face, colors);
  } catch {
    return null; // the marker falls back to the jersey number
  }
  const img = await image(`data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`);
  if (!img) return null;
  const tile = document.createElement('canvas');
  tile.width = tile.height = size;
  const k = size / FACE_CROP.size;
  tile.getContext('2d')!.drawImage(img, -FACE_CROP.x * k, -FACE_CROP.y * k, 400 * k, 600 * k);
  tiles.set(key, tile);
  return tile;
}

/**
 * Everything a matchup view draws: each person's face and the three logos.
 * Await this before the first frame. Nothing here throws: an image that
 * fails to load is left out.
 */
export async function loadAssets(view: MatchupView): Promise<Assets> {
  const assets: Assets = { faces: new Map(), logos: { ...NO_ASSETS.logos } };
  const teams = new Map([[view.teams.home.id, view.teams.home], [view.teams.away.id, view.teams.away]]);
  const jobs: Promise<void>[] = [];
  const addFace = (id: number, face: unknown, colors: readonly (string | null)[]): void => {
    if (!face) return;
    const key = `${id}|${colors.join(',')}`;
    jobs.push(faceTile(key, face as FaceData, colors as unknown as FaceTeamColors, 160).then((tile) => {
      if (tile) assets.faces.set(id, tile);
    }));
  };
  for (const p of view.people) addFace(p.id, p.face, teams.get(p.team_id)?.colors ?? ['#333333', '#ffffff', '#333333']);
  if (view.umpire) addFace(view.umpire.id, view.umpire.face, ['#1f2937', '#9ca3af', '#111827']);
  const logo = (url: string | null | undefined, slot: 'home' | 'away' | 'league'): void => {
    if (url) jobs.push(cachedImage(url).then((img) => { assets.logos[slot] = img; }));
  };
  logo(view.teams.home.logo_url, 'home');
  logo(view.teams.away.logo_url, 'away');
  logo(view.league?.logo_url, 'league');
  await Promise.all(jobs);
  return assets;
}
