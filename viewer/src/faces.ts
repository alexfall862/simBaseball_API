/**
 * Player faces: the API's face data (services/face_generator.py, the
 * interface's FaceDataResponse) turned into a facesjs face, coloured by the
 * team. The mapping is the interface's own `getPlayerFace`, so a replay draws
 * the face the site draws.
 */
import type { FaceConfig } from 'facesjs';

export interface FaceData {
  Accessories: string;
  Body: string;
  Ear: string;
  Eye: string;
  EyeLine: string;
  Eyebrow: string;
  FacialHair: string;
  Glasses: string;
  Hair: string;
  HairBG: string;
  HairFlip: boolean;
  Head: string;
  Jersey: string;
  MiscLine: string;
  Mouth: string;
  MouthFlip: boolean;
  Nose: string;
  NoseFlip: boolean;
  SmileLine: string;
  BodySize: number;
  EarSize: number;
  EyeAngle: number;
  EyeBrowAngle: number;
  FaceSize: number;
  FacialHairShave: string;
  NoseSize: number;
  SmileLineSize: number;
  SkinColor: string;
  HairColor: string;
}

export type FaceTeamColors = readonly [string | null | undefined, string | null | undefined, (string | null | undefined)?];

/** Source crop in the faces.js 400x600 box: the hair's top to the shoulders, so the jersey shows. */
export const FACE_CROP = { x: -60, y: 40, size: 520 } as const;

export function faceConfig(d: FaceData, team?: FaceTeamColors): FaceConfig {
  const teamColors: [string, string, string] = team ? [team[0] || '#000000', team[1] || '#FFFFFF', team[2] || '#000000'] : ['#000000', '#FFFFFF', '#000000'];
  const shave = d.FacialHairShave && d.FacialHairShave.startsWith('rgba') ? d.FacialHairShave : 'rgba(0,0,0,0)';
  return {
    accessories: { id: d.Accessories },
    body: { id: d.Body, color: d.SkinColor, size: d.BodySize },
    ear: { id: d.Ear, size: d.EarSize },
    eye: { id: d.Eye, angle: d.EyeAngle },
    eyeLine: { id: d.EyeLine },
    eyebrow: { id: d.Eyebrow, angle: d.EyeBrowAngle },
    facialHair: { id: d.FacialHair },
    fatness: d.FaceSize,
    glasses: { id: d.Glasses },
    hair: { id: d.Hair, color: d.HairColor, flip: d.HairFlip },
    hairBg: { id: d.HairBG },
    head: { id: d.Head, shave },
    jersey: { id: d.Jersey },
    miscLine: { id: d.MiscLine },
    mouth: { id: d.Mouth, flip: d.MouthFlip },
    nose: { id: d.Nose, flip: d.NoseFlip, size: d.NoseSize },
    smileLine: { id: d.SmileLine, size: d.SmileLineSize },
    teamColors,
  } as FaceConfig;
}
