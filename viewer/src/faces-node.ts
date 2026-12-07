/**
 * The face as SVG on the server. facesjs's faceToSvgString swaps out
 * `document` and only runs in Node; a browser uses `display` instead
 * (assets-browser.ts). Both draw the same config, so the face is the same.
 */
import { faceToSvgString } from 'facesjs';
import { faceConfig, type FaceData, type FaceTeamColors } from './faces.js';

/** The face as SVG (400x600 box), exactly as facesjs `display` draws it. */
export function faceSvg(d: FaceData, team?: FaceTeamColors): string {
  return faceToSvgString(faceConfig(d, team));
}
