/**
 * Images the renderer draws: player faces and logos. The caller loads them
 * (the browser and the server load images differently) and hands them over;
 * the renderer only draws. Anything missing is skipped: a marker without a
 * face shows the jersey number, a missing logo leaves its space empty.
 */
import type { Ctx2D, ImageLike } from './canvas.js';
import type { MatchupView, Team } from './types.js';

export interface Assets {
  /** Square head-and-shoulders tiles by person id (players and the umpire). */
  faces: Map<number, ImageLike>;
  logos: { home: ImageLike | null; away: ImageLike | null; league: ImageLike | null };
}

export const NO_ASSETS: Assets = { faces: new Map(), logos: { home: null, away: null, league: null } };

export function teamLogo(view: MatchupView, assets: Assets, team: Team): ImageLike | null {
  return team.id === view.teams.home.id ? assets.logos.home : assets.logos.away;
}

/** Draw an image inside a box, keeping its proportions, centred. */
export function drawFitted(ctx: Ctx2D, image: ImageLike | null | undefined, x: number, y: number, w: number, h: number): void {
  if (!image || !image.width || !image.height) return;
  const k = Math.min(w / image.width, h / image.height);
  const dw = image.width * k;
  const dh = image.height * k;
  ctx.drawImage(image, x + (w - dw) / 2, y + (h - dh) / 2, dw, dh);
}

/** A box's width for an image shown at height `h`. */
export function fittedWidth(image: ImageLike | null | undefined, h: number): number {
  return image && image.height ? (image.width / image.height) * h : 0;
}
