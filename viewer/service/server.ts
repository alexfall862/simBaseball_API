/**
 * The clip service: renders MP4 clips for the API to post.
 *
 *   GET  /health
 *   POST /clips        -> video/mp4
 *   POST /cards        -> image/png   { kind, data }: a still card (cards.ts)
 *
 * It fetches each matchup's view from the API (API_BASE_URL) and draws it
 * with the same renderer the interface uses. It has no database and never
 * talks to Discord: the API decides what to post and does the posting.
 *
 * Environment:
 *   PORT                 default 4100
 *   API_BASE_URL         the API's address as this service reaches it, e.g. http://api:8080
 *   CLIP_SERVICE_TOKEN   shared secret; callers send "Authorization: Bearer <token>"
 *   CLIP_MAX_SECONDS     longest clip it will render (default 150)
 *   FFMPEG_PATH          optional: an ffmpeg binary to use instead of the bundled one
 *
 * POST /clips body:
 *   { items: [ { game_id, n, last_beat_only?, card?: {title, subtitle}, card_ms?, field_tail_ms?,
 *                view?: <a view, to render without fetching> } ],
 *     final?: {title, subtitle}, max_seconds?, crf? }
 */
import { createServer, type IncomingMessage, type ServerResponse } from 'node:http';
import { timingSafeEqual } from 'node:crypto';
import { RENDER_VERSION } from '../src/theme.js';
import { VIEW_VERSION_SUPPORTED, type MatchupView } from '../src/types.js';
import { CARD_KINDS, drawCard } from './cards.js';
import { renderClip, type ClipItem } from './render.js';

const PORT = Number(process.env['PORT'] ?? 4100);
const API = (process.env['API_BASE_URL'] ?? '').replace(/\/$/, '');
const TOKEN = process.env['CLIP_SERVICE_TOKEN'] ?? '';
const MAX_SECONDS = Number(process.env['CLIP_MAX_SECONDS'] ?? 150);
const MAX_ITEMS = 40;

interface ItemRequest {
  game_id?: number;
  n?: number;
  last_beat_only?: boolean;
  card?: { title: string; subtitle: string } | null;
  card_ms?: number;
  field_tail_ms?: number | null;
  view?: MatchupView;
}

class HttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

function authorised(req: IncomingMessage): boolean {
  if (!TOKEN) return false; // no token configured: refuse everything but /health
  const given = Buffer.from((req.headers.authorization ?? '').replace(/^Bearer\s+/i, ''));
  const want = Buffer.from(TOKEN);
  return given.length === want.length && timingSafeEqual(given, want);
}

async function readJson(req: IncomingMessage): Promise<unknown> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    size += (chunk as Buffer).length;
    if (size > 8 * 1024 * 1024) throw new HttpError(413, 'request too large');
    chunks.push(chunk as Buffer);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
  } catch {
    throw new HttpError(400, 'body is not JSON');
  }
}

async function fetchView(gameId: number, n: number): Promise<MatchupView> {
  if (!API) throw new HttpError(500, 'API_BASE_URL is not set');
  const res = await fetch(`${API}/api/v1/games/${gameId}/replay/${n}/view`);
  if (res.status === 404) throw new HttpError(404, `game ${gameId} matchup ${n} has no replay`);
  if (!res.ok) throw new HttpError(502, `the API answered ${res.status} for game ${gameId} matchup ${n}`);
  return (await res.json()) as MatchupView;
}

async function clips(req: IncomingMessage, res: ServerResponse): Promise<void> {
  const body = (await readJson(req)) as { items?: ItemRequest[]; final?: { title: string; subtitle: string } | null; max_seconds?: number; crf?: number };
  const wanted = Array.isArray(body.items) ? body.items : [];
  if (wanted.length === 0) throw new HttpError(400, 'items is empty');
  if (wanted.length > MAX_ITEMS) throw new HttpError(400, `at most ${MAX_ITEMS} items`);
  const items: ClipItem[] = [];
  for (const w of wanted) {
    const view = w.view ?? (Number.isInteger(w.game_id) && Number.isInteger(w.n) ? await fetchView(w.game_id!, w.n!) : null);
    if (!view) throw new HttpError(400, 'each item needs game_id and n, or a view');
    if (view.view_version > VIEW_VERSION_SUPPORTED) throw new HttpError(409, `view version ${view.view_version} is newer than this renderer supports (${VIEW_VERSION_SUPPORTED}): deploy the clip service again`);
    items.push({ view, lastBeatOnly: !!w.last_beat_only, card: w.card ?? null, cardMs: w.card_ms, fieldTailMs: w.field_tail_ms ?? null });
  }
  const started = Date.now();
  const clip = await renderClip(items, {
    final: body.final ?? null,
    maxSeconds: Math.min(body.max_seconds ?? MAX_SECONDS, MAX_SECONDS),
    ...(body.crf != null ? { crf: Math.max(18, Math.min(34, body.crf)) } : {}),
  });
  console.log(`clip: ${clip.items}/${items.length} items, ${clip.seconds.toFixed(1)} s, ${(clip.mp4.length / 1024).toFixed(0)} KB, ${((Date.now() - started) / 1000).toFixed(1)} s to render`);
  res.writeHead(200, {
    'content-type': 'video/mp4',
    'content-length': clip.mp4.length,
    'x-clip-seconds': clip.seconds.toFixed(2),
    'x-clip-items': String(clip.items),
    'x-render-version': String(RENDER_VERSION),
  });
  res.end(clip.mp4);
}

async function cards(req: IncomingMessage, res: ServerResponse): Promise<void> {
  const body = (await readJson(req)) as { kind?: string; data?: unknown };
  if (!body.kind || !CARD_KINDS.includes(body.kind)) throw new HttpError(400, `kind must be one of: ${CARD_KINDS.join(', ')}`);
  if (!body.data || typeof body.data !== 'object') throw new HttpError(400, 'data is missing');
  let png: Buffer;
  try {
    png = await drawCard(body.kind, body.data);
  } catch (e) {
    throw new HttpError(422, `could not draw the ${body.kind} card: ${e instanceof Error ? e.message : String(e)}`);
  }
  console.log(`card: ${body.kind}, ${(png.length / 1024).toFixed(0)} KB`);
  res.writeHead(200, { 'content-type': 'image/png', 'content-length': png.length });
  res.end(png);
}

// One render at a time: rendering is CPU-bound, and the API posts a handful of clips a week.
let queue: Promise<void> = Promise.resolve();

const server = createServer((req, res) => {
  const path = new URL(req.url ?? '/', 'http://x').pathname;
  if (req.method === 'GET' && path === '/health') {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ status: 'ok', render_version: RENDER_VERSION, view_version: VIEW_VERSION_SUPPORTED, api: API || null, token_set: !!TOKEN }));
    return;
  }
  if (req.method === 'POST' && (path === '/clips' || path === '/cards')) {
    if (!authorised(req)) {
      res.writeHead(401, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: 'unauthorised' }));
      return;
    }
    queue = queue.then(() => (path === '/cards' ? cards(req, res) : clips(req, res))).catch((e: unknown) => {
      const status = e instanceof HttpError ? e.status : 500;
      if (status === 500) console.error(e);
      if (!res.headersSent) res.writeHead(status, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: e instanceof Error ? e.message : String(e) }));
    });
    return;
  }
  res.writeHead(404, { 'content-type': 'application/json' });
  res.end(JSON.stringify({ error: 'not found' }));
});

server.listen(PORT, () => console.log(`clip service on :${PORT} (renderer v${RENDER_VERSION}, API ${API || 'not set'}, token ${TOKEN ? 'set' : 'NOT SET'})`));
