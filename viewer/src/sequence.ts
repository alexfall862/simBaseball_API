/**
 * What a whole game or a highlight reel plays, in order. Pure: it turns the
 * API's manifest (or highlights) into a list of matchups to play and the card
 * shown before each.
 */
import { lastName } from './theme.js';
import type { ManifestEntry, Team } from './types.js';

/**
 * full        every matchup, every pitch
 * condensed   every matchup, only the pitch or play that decided it
 * highlights  the highlight reel, only the pitch or play that decided each
 */
export type GameMode = 'full' | 'condensed' | 'highlights';

export interface Card {
  title: string;
  subtitle: string;
}

export interface SequenceItem {
  /** Matchup number, for /games/<id>/replay/<n>/view. */
  n: number;
  /** Play only the matchup's final beat (the earlier pitches still show on the zone). */
  lastBeatOnly: boolean;
  /** The card before the matchup. Null uses the matchup's own "Batter vs Pitcher". */
  card: Card | null;
  cardMs: number;
  entry: ManifestEntry;
}

export interface Teams {
  home: Team;
  away: Team;
}

function ordinal(n: number): string {
  const tens = n % 100;
  if (tens >= 11 && tens <= 13) return `${n}th`;
  return `${n}${['th', 'st', 'nd', 'rd'][n % 10] ?? 'th'}`;
}

export function halfLabel(entry: ManifestEntry): string {
  return `${entry.half === 'top' ? 'Top' : 'Bottom'} of the ${ordinal(entry.inning)}`;
}

export function scoreLine(teams: Teams, score: { home: number; away: number }): string {
  return `${teams.away.abbrev ?? 'Away'} ${score.away}  ·  ${teams.home.abbrev ?? 'Home'} ${score.home}`;
}

const OUTS = ['No outs', '1 out', '2 outs'];

/** The matchups to play, in order, for a mode. `entries` is the manifest's matchups, or the reel's highlights. */
export function gameSequence(entries: readonly ManifestEntry[], teams: Teams, mode: GameMode): SequenceItem[] {
  const items: SequenceItem[] = [];
  let previous: ManifestEntry | null = null;
  for (const entry of entries) {
    const newHalf = !previous || previous.inning !== entry.inning || previous.half !== entry.half;
    let card: Card | null = null;
    let cardMs = 450;
    if (mode === 'highlights') {
      // Every highlight says where the game stood.
      const vs = `${lastName(entry.batter?.name) || 'Batter'} vs ${lastName(entry.pitcher?.name) || 'Pitcher'}`;
      card = { title: vs, subtitle: `${halfLabel(entry)}  ·  ${OUTS[entry.outs_before] ?? ''}  ·  ${scoreLine(teams, entry.score_before)}` };
      cardMs = 1300;
    } else if (newHalf) {
      // A new half-inning: the inning and the score.
      card = { title: halfLabel(entry), subtitle: scoreLine(teams, entry.score_before) };
      cardMs = 1300;
    }
    items.push({ n: entry.n, lastBeatOnly: mode !== 'full', card, cardMs, entry });
    previous = entry;
  }
  return items;
}

/** The card that closes a game or a reel. */
export function finalCard(teams: Teams, final: { home: number | null; away: number | null }): Card {
  return { title: 'Final', subtitle: scoreLine(teams, { home: final.home ?? 0, away: final.away ?? 0 }) };
}
