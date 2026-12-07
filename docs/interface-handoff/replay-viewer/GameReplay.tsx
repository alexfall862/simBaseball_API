/**
 * simBaseball game replay: a drop-in React component for simsn-interface-v2.
 *
 * It draws nothing itself. Every pixel comes from simbb-field-view.js, the
 * backend's own drawing code, fed the backend's own data for the game. Copy it
 * as is; style only the controls. Setup is in README.md (in this folder).
 */
import { useCallback, useEffect, useRef, useState } from 'react';
// Paths as README.md places them; adjust only if you put the files elsewhere.
import { baseballUrl } from '../../_constants/urls';
import type { Highlights, Manifest, MatchupView } from '../../_vendor/simbb-field-view/simbb-field-view.js';

type Lib = typeof import('../../_vendor/simbb-field-view/simbb-field-view.js');
type GamePlayer = ReturnType<Lib['playGame']>;
type SequenceItem = ReturnType<Lib['gameSequence']>[number];
export type ReplayMode = 'highlights' | 'condensed' | 'full';

/** Where the three font files are served from (public/simbb/fonts/ -> /simbb/fonts). */
const FONTS_URL = '/simbb/fonts';
/** baseballUrl ends in /api/v1/ . */
const API = baseballUrl.replace(/\/$/, '');

let libReady: Promise<Lib> | null = null;
/** The drawing code with its fonts registered: fetched once per visit, and only when a replay is opened. */
const loadLib = () =>
  (libReady ??= import('../../_vendor/simbb-field-view/simbb-field-view.js').then(async (lib) => {
    await lib.loadFonts(FONTS_URL);
    return lib;
  }));

class NotRetained extends Error {}

async function getJson<T>(path: string): Promise<T> {
  // Public routes: send no Authorization header.
  const res = await fetch(`${API}${path}`);
  const body = await res.json().catch(() => ({}));
  if (res.status === 404 && body?.error === 'not_retained') throw new NotRetained();
  if (!res.ok) throw new Error(body?.message ?? `HTTP ${res.status}`);
  return body as T;
}

type Status = { kind: 'loading' } | { kind: 'ready' } | { kind: 'missing' } | { kind: 'error'; message: string };

const MODES: Array<[ReplayMode, string]> = [
  ['highlights', 'Highlights'],
  ['condensed', 'Condensed'],
  ['full', 'Full game'],
];

export interface GameReplayProps {
  gameId: number;
  /** What to play first. Default: the highlight reel. */
  mode?: ReplayMode;
  /** Start at this matchup number (from the manifest). Switches to the full game. */
  matchup?: number;
  /** Start at the matchup holding this engine action id: pass a v2 play-by-play at-bat's `seq`. Switches to the full game. */
  actionId?: number;
  autoPlay?: boolean;
}

export function GameReplay(props: GameReplayProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const gameRef = useRef<GamePlayer | null>(null);
  const startsAtOne = props.matchup != null || props.actionId != null;
  const [mode, setMode] = useState<ReplayMode>(startsAtOne ? 'full' : props.mode ?? 'highlights');
  const [status, setStatus] = useState<Status>({ kind: 'loading' });
  const [items, setItems] = useState<SequenceItem[]>([]);
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [progress, setProgress] = useState(0);
  const [speed, setSpeed] = useState(1);

  useEffect(() => {
    let cancelled = false;
    setStatus({ kind: 'loading' });
    setItems([]);
    (async () => {
      const lib = await loadLib();
      const manifest = await getJson<Manifest>(`/games/${props.gameId}/replay-manifest`);
      const entries = mode === 'highlights'
        ? (await getJson<Highlights>(`/games/${props.gameId}/replay-highlights`)).highlights
        : manifest.matchups;
      if (cancelled || !canvasRef.current) return;
      const sequence = lib.gameSequence(entries, manifest.teams, mode);
      const wanted = props.matchup ?? (props.actionId != null
        ? manifest.matchups.find((m) => m.first_action_id <= props.actionId! && props.actionId! <= m.last_action_id)?.n
        : undefined);
      const startAt = wanted != null ? Math.max(0, sequence.findIndex((i) => i.n === wanted)) : 0;
      gameRef.current?.destroy();
      gameRef.current = lib.playGame(canvasRef.current, {
        items: sequence,
        loadView: (n) => getJson<MatchupView>(`/games/${props.gameId}/replay/${n}/view`),
        final: lib.finalCard(manifest.teams, manifest.final),
        startAt,
        onItem: (i, _item, view) => {
          setIndex(i);
          if (view.view_version > lib.VIEW_VERSION_SUPPORTED) console.warn(`simbb-field-view.js supports view version ${lib.VIEW_VERSION_SUPPORTED} but the API sent ${view.view_version}: update the bundle (README.md).`);
        },
        onTime: (t, total) => setProgress(total ? t / total : 0),
        onEnd: () => setPlaying(false),
        onError: (e) => setStatus({ kind: 'error', message: e instanceof Error ? e.message : String(e) }),
      });
      setItems(sequence);
      setStatus({ kind: 'ready' });
      if (props.autoPlay ?? true) {
        gameRef.current.play();
        setPlaying(true);
      }
    })().catch((e: unknown) => {
      if (cancelled) return;
      setStatus(e instanceof NotRetained ? { kind: 'missing' } : { kind: 'error', message: e instanceof Error ? e.message : String(e) });
    });
    return () => {
      cancelled = true;
      gameRef.current?.destroy();
      gameRef.current = null;
    };
  }, [props.gameId, props.matchup, props.actionId, props.autoPlay, mode]);

  const toggle = useCallback(() => {
    const g = gameRef.current;
    if (!g) return;
    if (g.playing) g.pause();
    else g.play();
    setPlaying(g.playing);
  }, []);

  const scrub = (value: number) => {
    const p = gameRef.current?.current;
    if (p) p.seek(value * p.durationMs);
  };

  const changeSpeed = (value: number) => {
    setSpeed(value);
    gameRef.current?.setSpeed(value);
  };

  const current = items[index];
  return (
    <div className="simbb-game-replay">
      {/* The drawing size is fixed at 960 x 540 by the bundle; CSS scales it. Never resize the drawing buffer or draw over it. */}
      <canvas ref={canvasRef} width={960} height={540} style={{ width: '100%', height: 'auto', aspectRatio: '16 / 9', display: 'block', background: '#0d1626' }} />
      {status.kind === 'loading' && <p>Loading replay…</p>}
      {status.kind === 'missing' && <p>This game has no replay. Replays are kept for the current season; the box score and results remain.</p>}
      {status.kind === 'error' && <p>Replay could not be shown: {status.message}</p>}
      {status.kind === 'ready' && (
        <>
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', marginTop: 8, flexWrap: 'wrap' }}>
            <button type="button" onClick={() => gameRef.current?.previous()} aria-label="Previous matchup">⏮</button>
            <button type="button" onClick={toggle}>{playing ? 'Pause' : 'Play'}</button>
            <button type="button" onClick={() => gameRef.current?.next()} aria-label="Next matchup">⏭</button>
            <input type="range" min={0} max={1} step={0.001} value={progress} onChange={(e) => scrub(Number(e.target.value))} style={{ flex: 1, minWidth: 160 }} aria-label="Position in this matchup" />
            <select value={speed} onChange={(e) => changeSpeed(Number(e.target.value))} aria-label="Playback speed">
              <option value={0.5}>0.5×</option>
              <option value={1}>1×</option>
              <option value={2}>2×</option>
            </select>
            {MODES.map(([value, label]) => (
              <button key={value} type="button" onClick={() => setMode(value)} aria-pressed={mode === value} style={{ fontWeight: mode === value ? 700 : 400 }}>{label}</button>
            ))}
          </div>
          {current && <p style={{ margin: '8px 0 0' }}>{index + 1} of {items.length} · {current.entry.half === 'top' ? 'Top' : 'Bottom'} {current.entry.inning} · {current.entry.description}</p>}
        </>
      )}
    </div>
  );
}
