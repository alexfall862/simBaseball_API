// features/reports/explorer.js — roster explorer over the end-season snapshot pair.
// Every player with before/after ratings, filterable by level, org (season or
// current), type, position, age, potential, notable tag, name and value ranges;
// sortable; CSV export of the whole slice (all 39 attribute deltas included).
// Data: /admin/progression-report/players.

import { api, adm } from '../../core/api.js';
import { html, raw, setHtml, on, delegate, q, esc } from '../../core/html.js';
import { fmtNum } from '../../core/format.js';
import { dataTable } from '../../ui/table.js';
import { alertBox } from '../../ui/badge.js';
import { fillSelect } from '../../ui/selectors.js';
import {
  filterBarMarkup, bindFilterBar, loadSnapshotYears, playerColumns, openPlayerModal,
  snapshotNote, filterUrlParams,
} from './_shared.js';

const LIMIT = 2000;

const SORTS = [
  ['delta', 'Δ raw'], ['z', 'z vs. cohort'], ['raw_post', 'Raw after'], ['dovr_post', 'OVR'],
  ['dovr_delta', 'OVR change'], ['top_gain', 'Best attribute gain'], ['top_loss', 'Worst attribute drop'],
  ['age', 'Age'], ['pot', 'Potential'], ['name', 'Name'],
];

// Saved slices: one click sets the filters and the sort.
const PRESETS = [
  { label: 'MLB breakouts', p: { level: '9', tag: 'breakout,attr_spike' }, sort: 'z', dir: 'desc' },
  { label: 'Pro farm risers (A–AAA)', p: { org_kind: 'pro', level: '8,7,6,5' }, sort: 'z', dir: 'desc' },
  { label: 'Top prospects (≤22, pot B+)', p: { age_max: '22', pot: 'A+,A,A-,B+' }, sort: 'raw_post', dir: 'desc' },
  { label: 'Stalled prospects', p: { tag: 'prospect_stall' }, sort: 'z', dir: 'asc' },
  { label: 'Veterans in decline (33+)', p: { age_min: '33', level: '9' }, sort: 'delta', dir: 'asc' },
  { label: 'Late bloomers', p: { tag: 'late_bloomer' }, sort: 'delta', dir: 'desc' },
  { label: 'College risers', p: { org_kind: 'college' }, sort: 'delta', dir: 'desc' },
  { label: 'College breakouts', p: { org_kind: 'college', tag: 'breakout,attr_spike,dovr_jump' }, sort: 'z', dir: 'desc' },
  { label: 'HS class', p: { level: '2' }, sort: 'raw_post', dir: 'desc' },
  { label: 'All bad news', p: { tag: 'collapse,attr_crater,prospect_stall,steep_decline,dovr_drop' }, sort: 'z', dir: 'asc' },
  { label: 'Unsigned now', p: { basis: 'current', org_kind: 'none', retired: '0' }, sort: 'raw_post', dir: 'desc' },
];

export async function mount(el, ctx) {
  setHtml(el, html`
    <div class="card">
      <div class="card-head">
        <div><h3>Roster explorer</h3>
          <p class="card-sub text-muted">Every player in the season's before/after rating snapshots, with his season org, current org and the change from progression. Click a name for his attribute-by-attribute changes. Export gives the whole slice with all attribute deltas.</p></div>
      </div>
      <div class="row">
        <div class="form-group"><label for="rx-ly">Season</label><select id="rx-ly"></select></div>
        <div class="form-group"><label for="rx-sort">Sort by</label><select id="rx-sort"></select></div>
        <div class="form-group"><label for="rx-dir">Order</label><select id="rx-dir"><option value="desc">High → low</option><option value="asc">Low → high</option></select></div>
        <div class="form-group"><label>&nbsp;</label><a class="btn btn-secondary" id="rx-csv" href="#">Export CSV</a></div>
      </div>
      <div id="rx-filters">${raw(filterBarMarkup({ full: true }))}</div>
      <div class="row mt-1" id="rx-presets"></div>
      <div id="rx-status" class="small text-muted mt-1"></div>
    </div>
    <div class="card"><div id="rx-table"></div></div>`);

  const status = q(el, '#rx-status');
  const sortSel = q(el, '#rx-sort');
  const dirSel = q(el, '#rx-dir');
  const csv = q(el, '#rx-csv');
  fillSelect(sortSel, SORTS.map(([v, l]) => ({ value: v, label: l })), { value: ctx.params.sort || 'delta' });
  dirSel.value = ctx.params.dir === 'asc' ? 'asc' : 'desc';
  setHtml(q(el, '#rx-presets'), raw(`<span class="text-muted small">Quick slices:</span> ${PRESETS.map((p, i) =>
    `<button class="btn btn-xs btn-ghost" data-action="preset" data-i="${i}" type="button">${esc(p.label)}</button>`).join(' ')}`));

  let rules = {};
  let lyid = null;
  const filters = bindFilterBar(q(el, '#rx-filters'), { signal: ctx.signal, onApply: () => load() });
  filters.write(ctx.params);

  const table = dataTable(q(el, '#rx-table'), {
    rows: [], rowKey: 'player_id', pageSize: 100, compact: true, emptyText: 'No players match.',
    columns: playerColumns({}, {}),
  });

  let years = [];
  try { years = await loadSnapshotYears(ctx.signal); } catch (e) {
    if (e.name === 'AbortError') return;
    setHtml(status, raw(alertBox('danger', `Could not load snapshot inventory: ${e.message}`)));
  }
  const lySel = q(el, '#rx-ly');
  if (!years.length) {
    fillSelect(lySel, [], { placeholder: 'No snapshots yet' });
    setHtml(status, raw(alertBox('info', 'No progression snapshots yet. End Season writes them; the explorer reads them.')));
    table.setRows([]);
    return;
  }
  fillSelect(lySel, years.map(y => ({ value: y.id, label: `${y.year} (${fmtNum(y.stages.post_progression)} players)` })),
    { value: ctx.params.ly && years.some(y => String(y.id) === String(ctx.params.ly)) ? ctx.params.ly : years[0].id });

  function query() {
    return { league_year_id: lyid, ...filters.read(), sort: sortSel.value, dir: dirSel.value };
  }

  async function load() {
    lyid = Number(lySel.value);
    const f = filters.read();
    ctx.setParams({ ly: lyid, sort: sortSel.value, dir: dirSel.value, ...filterUrlParams(f) });
    csv.href = `${adm('/progression-report/players')}?${new URLSearchParams({ ...query(), format: 'csv' })}`;
    table.setLoading();
    setHtml(status, 'Loading…');
    try {
      const d = await api.get(adm('/progression-report/players'), { signal: ctx.signal, params: { ...query(), limit: LIMIT } });
      rules = d.tag_rules || {};
      filters.setTags(rules);
      table.setColumns(playerColumns(rules, { basis: f.basis || 'season' }));
      table.setSort(null);
      table.setPage(1);
      table.setRows(d.rows || []);
      const more = d.matched > d.rows.length
        ? ` · showing the first ${fmtNum(d.rows.length)} by ${sortSel.options[sortSel.selectedIndex].text}; narrow the filters or export the CSV for all`
        : '';
      setHtml(status, `${fmtNum(d.matched)} players matched${esc(more)} · ${esc(snapshotNote(d))}`);
    } catch (e) {
      if (e.name === 'AbortError') return;
      table.setError(e.message);
      setHtml(status, '');
    }
  }

  // ── Wiring ──────────────────────────────────────────────────────────────
  on(lySel, 'change', async () => { await filters.loadOrgs(Number(lySel.value)); load(); }, ctx.signal);
  on(filters.field('basis'), 'change', () => filters.loadOrgs(Number(lySel.value)), ctx.signal);
  on(sortSel, 'change', load, ctx.signal);
  on(dirSel, 'change', load, ctx.signal);
  delegate(el, 'click', '[data-action="player"]', (e, a) => {
    e.preventDefault();
    openPlayerModal(lyid, Number(a.dataset.id), { rules, signal: ctx.signal });
  }, ctx.signal);
  delegate(el, 'click', '[data-action="preset"]', (e, b) => {
    const p = PRESETS[Number(b.dataset.i)];
    filters.write(p.p);
    sortSel.value = p.sort;
    dirSel.value = p.dir;
    filters.loadOrgs(Number(lySel.value)).then(load);
  }, ctx.signal);

  await filters.loadOrgs(Number(lySel.value));
  await load();
}
