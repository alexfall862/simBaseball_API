// features/reports/progression.js — offseason progression report.
// Ecosystem KPIs, the Δ distribution, attribute profile, slices (by level, org,
// age, position, potential, notable tag), top movers and single-attribute moves.
// Everything honours the filter bar, so picking an org turns it into a team report.
// Data: /admin/progression-report/summary and /movers (end-season snapshot pair).

import { api, adm } from '../../core/api.js';
import { html, raw, setHtml, on, delegate, q, esc } from '../../core/html.js';
import { fmtNum, fmtPct } from '../../core/format.js';
import { dataTable } from '../../ui/table.js';
import { alertBox, emptyState, kpi, badge } from '../../ui/badge.js';
import { mountChart, color } from '../../ui/chart.js';
import { fillSelect } from '../../ui/selectors.js';
import {
  filterBarMarkup, bindFilterBar, loadSnapshotYears, playerColumns, openPlayerModal,
  fmtDelta, attrLabel, snapshotNote, levelLabel, filterUrlParams,
} from './_shared.js';

// Matches the API's org kind order (group keys for org_kind are indexes).
const ORG_KIND_ORDER = ['pro', 'college', 'amateur', 'none'];

const GROUPS = [
  ['level', 'Level'], ['org_kind', 'Org type'], ['org', 'Org'], ['age_band', 'Age band'], ['age', 'Age'],
  ['ptype', 'Player type'], ['pos', 'Position'], ['pot', 'Mean potential'], ['tag', 'Notable tag'],
];

export async function mount(el, ctx) {
  setHtml(el, html`
    <div class="card">
      <div class="card-head">
        <div><h3>Progression report</h3>
          <p class="card-sub text-muted">What the end-season progression did, from the before/after rating snapshots.
          <strong>Raw</strong> is the absolute weighted attribute average and carries the trend; <strong>z</strong> compares a player's change with players of the same age and level;
          <strong>OVR</strong> (20–80) is a percentile within level and position, so it moves when peers move too. Pick an org to turn every section into a team report.</p></div>
      </div>
      <div class="row">
        <div class="form-group"><label for="pr-ly">Season</label><select id="pr-ly"></select></div>
      </div>
      <div id="pr-filters">${raw(filterBarMarkup())}</div>
      <div id="pr-status" class="small text-muted"></div>
    </div>

    <div id="pr-kpis" class="grid-auto"></div>
    <div class="card" id="pr-tags-card"><h4>Notable developments</h4><p class="text-muted small">Click a tag to list those players in the Roster Explorer.</p><div id="pr-tags"></div></div>

    <div class="grid-2">
      <div class="card"><h4>Distribution of raw change</h4><div class="chart-wrap" style="height:260px"><canvas id="pr-hist"></canvas></div></div>
      <div class="card"><h4>Attribute profile (mean change)</h4><p class="text-muted small mb-1">Each player counts only on the attributes that matter for his type.</p><div class="chart-wrap" style="height:260px"><canvas id="pr-attr"></canvas></div></div>
    </div>

    <div class="card">
      <div class="row between">
        <h4 class="mb-0">Slices</h4>
        <div class="row">
          <div class="form-group"><label for="pr-group">Slice by</label><select id="pr-group"></select></div>
          <div class="form-group"><label for="pr-metric">Chart</label><select id="pr-metric">
            <option value="mean_delta">Mean Δ raw</option><option value="mean_z">Mean z</option>
            <option value="share_up">Share improved</option><option value="mean_raw_post">Mean raw after</option>
            <option value="n">Players</option></select></div>
        </div>
      </div>
      <div class="chart-wrap" style="height:260px"><canvas id="pr-group-chart"></canvas></div>
      <p class="text-muted small mt-1">Click a row to open that slice in the Roster Explorer.</p>
      <div id="pr-group-table"></div>
    </div>

    <div class="card">
      <div class="row between">
        <h4 class="mb-0">Top movers</h4>
        <div class="row">
          <div class="form-group"><label for="pr-by">Rank by</label><select id="pr-by">
            <option value="delta">Δ raw (absolute)</option><option value="z">z (vs. same age and level)</option><option value="dovr_delta">OVR change</option></select></div>
          <div class="form-group"><label for="pr-n">Show</label><select id="pr-n"><option>10</option><option selected>25</option><option>50</option><option>100</option></select></div>
        </div>
      </div>
      <div class="grid-2">
        <div><h5 class="mb-1 text-success">Gainers</h5><div id="pr-gainers"></div></div>
        <div><h5 class="mb-1 text-danger">Decliners</h5><div id="pr-losers"></div></div>
      </div>
      <div class="grid-2 mt-2">
        <div><h5 class="mb-1">Biggest single-attribute gains</h5><div id="pr-attr-gains"></div></div>
        <div><h5 class="mb-1">Biggest single-attribute drops</h5><div id="pr-attr-losses"></div></div>
      </div>
    </div>`);

  const status = q(el, '#pr-status');
  const groupSel = q(el, '#pr-group');
  const metricSel = q(el, '#pr-metric');
  const bySel = q(el, '#pr-by');
  const nSel = q(el, '#pr-n');
  fillSelect(groupSel, GROUPS.map(([v, l]) => ({ value: v, label: l })), { value: ctx.params.group_by || 'level' });
  if (ctx.params.by) bySel.value = ctx.params.by;
  if (ctx.params.metric) metricSel.value = ctx.params.metric;

  // Per-mount state.
  let lyid = null;
  let summary = null;
  let moversData = null;
  let rules = {};
  const charts = {};
  const swapChart = (key, canvas, config) => {
    if (charts[key]) charts[key].destroy();
    charts[key] = mountChart(canvas, config, ctx.signal);
  };

  const filters = bindFilterBar(q(el, '#pr-filters'), { signal: ctx.signal, onApply: () => loadAll() });
  filters.write(ctx.params);

  // Seasons with a complete snapshot pair.
  let years = [];
  try { years = await loadSnapshotYears(ctx.signal); } catch (e) {
    if (e.name === 'AbortError') return;
    setHtml(status, raw(alertBox('danger', `Could not load snapshot inventory: ${e.message}`)));
  }
  const lySel = q(el, '#pr-ly');
  if (!years.length) {
    fillSelect(lySel, [], { placeholder: 'No snapshots yet' });
    setHtml(status, raw(alertBox('info', 'No progression snapshots yet. End Season writes a before and after snapshot of every player; this report reads them.')));
    return;
  }
  fillSelect(lySel, years.map(y => ({ value: y.id, label: `${y.year} (${fmtNum(y.stages.post_progression)} players)` })),
    { value: ctx.params.ly && years.some(y => String(y.id) === String(ctx.params.ly)) ? ctx.params.ly : years[0].id });
  on(lySel, 'change', () => { filters.loadOrgs(Number(lySel.value)); loadAll(); }, ctx.signal);
  on(filters.field('basis'), 'change', () => filters.loadOrgs(Number(lySel.value)), ctx.signal);

  function baseParams() {
    return { league_year_id: lyid, ...filters.read() };
  }

  async function loadAll() {
    lyid = Number(lySel.value);
    const f = filters.read();
    ctx.setParams({ ly: lyid, group_by: groupSel.value, by: bySel.value, metric: metricSel.value, ...filterUrlParams(f) });
    setHtml(status, 'Loading… (the first load of a season builds the dataset, a few seconds)');
    try {
      const [s, m] = await Promise.all([
        api.get(adm('/progression-report/summary'), { signal: ctx.signal, params: { ...baseParams(), group_by: groupSel.value } }),
        api.get(adm('/progression-report/movers'), { signal: ctx.signal, params: { ...baseParams(), by: bySel.value, n: nSel.value } }),
      ]);
      summary = s; moversData = m; rules = s.tag_rules || {};
      const scope = describeScope(f);
      setHtml(status, `${esc(scope)} · ${fmtNum(s.matched)} players matched · ${esc(snapshotNote(s))}`);
      renderKpis(); renderTags(); renderHist(); renderAttr(); renderGroups(); renderMovers();
    } catch (e) {
      if (e.name === 'AbortError') return;
      setHtml(status, raw(alertBox('danger', e.message)));
    }
  }

  async function loadMovers() {
    ctx.setParams({ by: bySel.value });
    try {
      moversData = await api.get(adm('/progression-report/movers'), { signal: ctx.signal, params: { ...baseParams(), by: bySel.value, n: nSel.value } });
      renderMovers();
    } catch (e) { if (e.name !== 'AbortError') setHtml(q(el, '#pr-gainers'), raw(alertBox('danger', e.message))); }
  }

  async function loadGroups() {
    ctx.setParams({ group_by: groupSel.value });
    try {
      summary = await api.get(adm('/progression-report/summary'), { signal: ctx.signal, params: { ...baseParams(), group_by: groupSel.value } });
      renderGroups();
    } catch (e) { if (e.name !== 'AbortError') setHtml(q(el, '#pr-group-table'), raw(alertBox('danger', e.message))); }
  }

  function describeScope(f) {
    const parts = [];
    const ms = filters.ms;
    if (f.org_kind) parts.push(ms.org_kind.label());
    if (f.org_id) parts.push(filters.orgLabel() || `${f.org_id.split(',').length} orgs`);
    if (f.level) parts.push(ms.level.label());
    if (f.ptype) parts.push(ms.ptype.label());
    if (f.pos) parts.push(ms.pos.label());
    if (f.age_min || f.age_max) parts.push(`age ${f.age_min || '…'}–${f.age_max || '…'}`);
    if (f.pot) parts.push(`potential ${ms.pot.label()}`);
    return parts.length ? parts.join(' · ') : 'Whole league';
  }

  // ── Renderers ───────────────────────────────────────────────────────────
  function renderKpis() {
    const o = summary.overall || {};
    const tagN = (k) => (o.tags && o.tags[k]) || 0;
    setHtml(q(el, '#pr-kpis'), raw([
      kpi({ label: 'Players', value: fmtNum(o.n), sub: `mean age ${fmtNum(o.mean_age, 1)}` }),
      kpi({ label: 'Mean Δ raw', value: o.mean_delta == null ? '--' : `${o.mean_delta > 0 ? '+' : ''}${fmtNum(o.mean_delta, 2)}`,
        sub: `median ${fmtNum(o.median_delta, 2)} · p10 ${fmtNum(o.p10_delta, 1)} / p90 ${fmtNum(o.p90_delta, 1)}`,
        kind: o.mean_delta > 0 ? 'success' : o.mean_delta < 0 ? 'danger' : '' }),
      kpi({ label: 'Improved', value: fmtPct(o.share_up, 0), sub: `mean raw after ${fmtNum(o.mean_raw_post, 1)}` }),
      kpi({ label: 'Mean z', value: fmtNum(o.mean_z, 2), sub: 'vs. league cohorts (0 = typical)', kind: o.mean_z > 0.1 ? 'success' : o.mean_z < -0.1 ? 'danger' : '' }),
      kpi({ label: 'Breakouts', value: fmtNum(tagN('breakout')), sub: `${fmtNum(tagN('attr_spike'))} attribute spikes`, kind: 'success' }),
      kpi({ label: 'Collapses', value: fmtNum(tagN('collapse')), sub: `${fmtNum(tagN('prospect_stall'))} prospects stalled`, kind: 'danger' }),
    ].join('')));
  }

  function renderTags() {
    const counts = (summary.overall && summary.overall.tags) || {};
    const chips = Object.entries(rules).map(([k, r]) => {
      const n = counts[k] || 0;
      return `<button class="btn btn-sm ${r.kind === 'good' ? 'btn-success' : 'btn-danger'}" data-action="tag" data-tag="${esc(k)}" title="${esc(r.rule)}" ${n ? '' : 'disabled'}>${esc(r.label)} <strong>${esc(fmtNum(n))}</strong></button>`;
    }).join(' ');
    setHtml(q(el, '#pr-tags'), raw(`<div class="row">${chips}</div>`));
  }

  function renderHist() {
    const h = summary.histogram || [];
    swapChart('hist', q(el, '#pr-hist'), {
      type: 'bar',
      data: { labels: h.map(b => `${b.lo}`), datasets: [{ label: 'Players', data: h.map(b => b.n),
        backgroundColor: h.map(b => (b.lo >= 0 ? color(1, 0.75) : color(3, 0.75))) }] },
      options: { animation: { duration: 0 }, plugins: { legend: { display: false } },
        scales: { x: { title: { display: true, text: 'Δ raw (bin start)' } }, y: { title: { display: true, text: 'Players' } } } },
    });
  }

  function renderAttr() {
    const a = (summary.attributes || []).filter(x => x.n >= 5);
    swapChart('attr', q(el, '#pr-attr'), {
      type: 'bar',
      data: { labels: a.map(x => attrLabel(x.attr)), datasets: [{ label: 'Mean Δ', data: a.map(x => x.mean),
        backgroundColor: a.map(x => (x.mean >= 0 ? color(1, 0.75) : color(3, 0.75))) }] },
      options: { indexAxis: 'y', animation: { duration: 0 }, plugins: { legend: { display: false },
        tooltip: { callbacks: { afterLabel: (c) => { const x = a[c.dataIndex]; return `n ${x.n} · p10 ${x.p10} / p90 ${x.p90} · ${Math.round(x.share_up * 100)}% up`; } } } },
        scales: { y: { ticks: { autoSkip: false, font: { size: 10 } } } } },
    });
  }

  function renderGroups() {
    const groups = summary.groups || [];
    const metric = metricSel.value;
    swapChart('group', q(el, '#pr-group-chart'), {
      type: 'bar',
      data: { labels: groups.map(g => g.label), datasets: [{ label: metricSel.options[metricSel.selectedIndex].text,
        data: groups.map(g => g[metric]),
        backgroundColor: groups.map(g => ((g[metric] ?? 0) >= 0 || metric === 'n' ? color(0, 0.75) : color(3, 0.75))) }] },
      options: { animation: { duration: 0 }, plugins: { legend: { display: false } } },
    });
    const best = (b) => (b ? `<a href="#" data-action="player" data-id="${esc(b.player_id)}">${esc(b.name)}</a> ${fmtDelta(b.delta)}` : '');
    const t = dataTable(q(el, '#pr-group-table'), {
      rows: groups, rowKey: 'key', compact: true, sortKey: null,
      columns: [
        { key: 'label', title: GROUPS.find(g => g[0] === groupSel.value)?.[1] || 'Group', sortable: true, sortValue: g => g.key },
        { key: 'n', title: 'Players', sortable: true, align: 'right', render: g => fmtNum(g.n) },
        { key: 'mean_age', title: 'Age', sortable: true, align: 'right', render: g => fmtNum(g.mean_age, 1) },
        { key: 'mean_raw_post', title: 'Raw after', sortable: true, align: 'right', render: g => fmtNum(g.mean_raw_post, 1) },
        { key: 'mean_delta', title: 'Mean Δ', sortable: true, align: 'right', html: true, render: g => fmtDelta(g.mean_delta, 2) },
        { key: 'median_delta', title: 'Median', sortable: true, align: 'right', html: true, render: g => fmtDelta(g.median_delta, 2) },
        { key: 'p10_delta', title: 'p10 / p90', sortable: false, align: 'right', render: g => `${fmtNum(g.p10_delta, 1)} / ${fmtNum(g.p90_delta, 1)}` },
        { key: 'share_up', title: 'Improved', sortable: true, align: 'right', render: g => fmtPct(g.share_up, 0) },
        { key: 'mean_z', title: 'Mean z', sortable: true, align: 'right', html: true, render: g => fmtDelta(g.mean_z, 2) },
        { key: 'good_tags', title: 'Good / bad notes', sortable: true, align: 'right', html: true,
          render: g => `${badge(String(g.good_tags), 'success')} ${badge(String(g.bad_tags), 'failed')}` },
        { key: '_best', title: 'Best', html: true, render: g => best(g.best) },
        { key: '_worst', title: 'Worst', html: true, render: g => best(g.worst) },
      ],
      onRowClick: (g) => openSlice(groupSel.value, g),
    });
    return t;
  }

  function renderMovers() {
    const m = moversData || {};
    const cols = playerColumns(rules, { basis: filters.read().basis || 'season', compact: true });
    dataTable(q(el, '#pr-gainers'), { rows: m.gainers || [], columns: cols, compact: true, emptyText: 'Nobody in this slice.' });
    dataTable(q(el, '#pr-losers'), { rows: m.losers || [], columns: cols, compact: true, emptyText: 'Nobody in this slice.' });
    const attrCols = [
      { key: 'name', title: 'Player', html: true, render: r => `<a href="#" data-action="player" data-id="${esc(r.player_id)}">${esc(r.name)}</a>` },
      { key: 'age', title: 'Age', align: 'right' },
      { key: 'season_org', title: 'Org', html: true, render: r => `${esc(r.season_org || '—')} <span class="text-muted small">${esc(levelLabel(r.season_level))}</span>` },
      { key: 'attr', title: 'Attribute', render: r => attrLabel(r.attr) },
      { key: 'attr_delta', title: 'Δ', align: 'right', html: true, render: r => fmtDelta(r.attr_delta) },
      { key: 'delta', title: 'Δ raw', align: 'right', html: true, render: r => fmtDelta(r.delta) },
    ];
    dataTable(q(el, '#pr-attr-gains'), { rows: m.attr_gains || [], columns: attrCols, compact: true, emptyText: 'None.' });
    dataTable(q(el, '#pr-attr-losses'), { rows: m.attr_losses || [], columns: attrCols, compact: true, emptyText: 'None.' });
  }

  // Slice row → explorer, with the group's own filter added to the current ones.
  function openSlice(groupBy, g) {
    const p = { ly: lyid, ...filters.read() };
    if (groupBy === 'level' && g.key !== -1) p.level = g.key;
    else if (groupBy === 'org' && g.key !== -1) p.org_id = g.key;
    else if (groupBy === 'org_kind') p.org_kind = ORG_KIND_ORDER[g.key] || '';
    else if (groupBy === 'age') { p.age_min = g.key; p.age_max = g.key; }
    else if (groupBy === 'age_band') {
      const m = /^(\d+)-(\d+)$/.exec(g.label);
      if (m) { p.age_min = m[1]; p.age_max = m[2]; }
      else if (g.label.startsWith('≤')) p.age_max = g.label.slice(1);
      else if (g.label.endsWith('+')) p.age_min = g.label.slice(0, -1);
    } else if (groupBy === 'ptype') p.ptype = g.key;
    else if (groupBy === 'pos' && g.key !== '?') p.pos = g.key;
    else if (groupBy === 'pot' && g.label !== '?') p.pot = g.label;
    else if (groupBy === 'tag' && g.key) p.tag = g.key;
    ctx.navigate('reports', 'explorer', p);
  }

  // ── Wiring ──────────────────────────────────────────────────────────────
  on(groupSel, 'change', loadGroups, ctx.signal);
  on(metricSel, 'change', () => { ctx.setParams({ metric: metricSel.value }); if (summary) renderGroups(); }, ctx.signal);
  on(bySel, 'change', loadMovers, ctx.signal);
  on(nSel, 'change', loadMovers, ctx.signal);
  delegate(el, 'click', '[data-action="player"]', (e, a) => {
    e.preventDefault();
    openPlayerModal(lyid, Number(a.dataset.id), { rules, signal: ctx.signal });
  }, ctx.signal);
  delegate(el, 'click', '[data-action="tag"]', (e, b) => {
    ctx.navigate('reports', 'explorer', { ly: lyid, ...filters.read(), tag: b.dataset.tag });
  }, ctx.signal);

  await filters.loadOrgs(Number(lySel.value));
  await loadAll();
}
