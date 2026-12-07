// features/discord/posts.js — the Discord post log: what went out, what was skipped, what failed.
//   GET /admin/discord/posts?limit=&kind=&status=
// Dry runs are not recorded here; they are written to the application log (Jobs → Logs).

import { api, adm } from '../../core/api.js';
import { html, raw, setHtml, on, delegate, q } from '../../core/html.js';
import { relTime, fmtDate } from '../../core/format.js';
import { dataTable } from '../../ui/table.js';
import { badge, statusBadge } from '../../ui/badge.js';

const KINDS = ['home_runs', 'weekly_reel', 'leaders', 'slumps', 'hot_cold', 'standings', 'signings', 'commits', 'classes'];

export async function mount(el, ctx) {
  setHtml(el, html`
    <div class="card">
      <div class="card-head">
        <div><h3>Post log</h3><p class="card-sub text-muted">Live posts only. A message marked posted or skipped is not sent again unless forced.</p></div>
        <div class="row">
          <select id="pl-kind"><option value="">Any message</option>${raw(KINDS.map(k => `<option value="${k}">${k.replace('_', ' ')}</option>`).join(''))}</select>
          <select id="pl-status"><option value="">Any status</option><option>posted</option><option>skipped</option><option>failed</option></select>
          <button class="btn btn-sm btn-ghost" data-action="refresh">Refresh</button>
        </div>
      </div>
      <div id="pl-table"></div>
    </div>`);

  const table = dataTable(q(el, '#pl-table'), {
    rowKey: 'id', emptyText: 'Nothing has been posted yet.', pageSize: 50,
    rowClass: r => (r.status === 'failed' ? 'row-danger' : ''),
    columns: [
      { key: 'updated_at', title: 'When', render: r => relTime(r.updated_at), title_attr: r => fmtDate(r.updated_at) },
      { key: 'league_level', title: 'League', html: true, render: r => badge(r.league_level === 9 ? 'MLB' : 'College', r.league_level === 9 ? 'info' : 'warning') },
      { key: 'kind', title: 'Message', render: r => r.kind.replace('_', ' ') },
      { key: 'season_week', title: 'For', render: r => `S${r.season} W${r.season_week}${(r.season_subweek || '').toUpperCase()}${r.ref ? ` · ${r.ref}` : ''}` },
      { key: 'status', title: 'Status', html: true, render: r => statusBadge(r.status === 'posted' ? 'success' : r.status) },
      { key: 'detail', title: 'Detail', cellClass: 'small' },
      { key: 'message_id', title: 'Discord message', cellClass: 'mono small' },
    ],
  });

  async function load() {
    table.setLoading();
    try {
      const d = await api.get(adm('/discord/posts'), { signal: ctx.signal, quiet: true, params: { limit: 200, kind: q(el, '#pl-kind').value, status: q(el, '#pl-status').value } });
      table.setRows(d.posts || []);
    } catch (e) { if (e.name !== 'AbortError') table.setError(e.message); }
  }

  on(q(el, '#pl-kind'), 'change', load, ctx.signal);
  on(q(el, '#pl-status'), 'change', load, ctx.signal);
  delegate(el, 'click', '[data-action="refresh"]', load, ctx.signal);
  await load();
}
