// features/reports/_shared.js — filters, labels and small renderers shared by the
// Progression Report and Roster Explorer tabs (data: /admin/progression-report/*).
// Constants and pure helpers only; per-mount state lives in each tab.

import { api, adm } from '../../core/api.js';
import { esc, on, q } from '../../core/html.js';
import { ALL_LEVELS, levelName, positionLabel } from '../../core/constants.js';
import { fmtNum } from '../../core/format.js';
import { badge } from '../../ui/badge.js';
import { openModal } from '../../ui/modal.js';
import { multiSelect } from '../../ui/multiselect.js';

export const REPORT_LEVELS = Object.freeze([...ALL_LEVELS, 2, 1]);
export const POS_CODES = Object.freeze(['sp', 'rp', 'c', 'fb', 'sb', 'tb', 'ss', 'lf', 'cf', 'rf', 'dh']);
export const GRADES = Object.freeze(['N', 'F', 'D-', 'D', 'D+', 'C-', 'C', 'C+', 'B-', 'B', 'B+', 'A-', 'A', 'A+']);

const ATTR_LABELS = Object.freeze({
  contact: 'Contact', power: 'Power', discipline: 'Discipline', eye: 'Eye',
  basereaction: 'Base reaction', baserunning: 'Baserunning', speed: 'Speed',
  fieldcatch: 'Field catch', fieldreact: 'Field react', fieldspot: 'Field spot',
  throwpower: 'Throw power', throwacc: 'Throw accuracy', pthrowpower: 'Pitch velocity',
  catchframe: 'Framing', catchsequence: 'Catcher sequencing',
  pendurance: 'Endurance', pgencontrol: 'General control', pickoff: 'Pickoff', psequencing: 'Pitch sequencing',
});
const PITCH_SUB = Object.freeze({ pacc: 'accuracy', pcntrl: 'control', pbrk: 'break', consist: 'consistency' });

export function attrLabel(a) {
  if (!a) return '';
  if (ATTR_LABELS[a]) return ATTR_LABELS[a];
  const m = /^pitch(\d)_(\w+)$/.exec(a);
  if (m) return `Pitch ${m[1]} ${PITCH_SUB[m[2]] || m[2]}`;
  return a;
}

export function fmtDelta(v, digits = 1) {
  if (v == null || Number.isNaN(Number(v))) return '<span class="text-muted">--</span>';
  const n = Number(v);
  const cls = n > 0 ? 'text-success' : n < 0 ? 'text-danger' : 'text-muted';
  return `<span class="${cls}">${n > 0 ? '+' : ''}${esc(n.toFixed(digits))}</span>`;
}

export function tagBadges(tags, rules) {
  return (tags || []).map(t => {
    const r = (rules || {})[t] || {};
    return badge(r.label || t, r.kind === 'good' ? 'success' : r.kind === 'bad' ? 'failed' : 'secondary', { title: r.rule || '' });
  }).join(' ');
}

export function levelLabel(l) {
  return l == null ? '—' : levelName(l);
}

export function orgCell(abbrev, level) {
  if (!abbrev && level == null) return '<span class="text-muted">none</span>';
  return `${esc(abbrev || '?')} <span class="text-muted small">${esc(levelLabel(level))}</span>`;
}

/** Player columns for dataTable, used by movers tables and the explorer. */
export function playerColumns(rules, { basis = 'season', extra = [], compact = false } = {}) {
  const orgK = basis === 'current' ? 'cur_org' : 'season_org';
  const lvlK = basis === 'current' ? 'cur_level' : 'season_level';
  const cols = [
    { key: 'name', title: 'Player', sortable: true, html: true,
      render: r => `<a href="#" data-action="player" data-id="${esc(r.player_id)}">${esc(r.name)}</a>${r.retired ? ` ${badge('retired', 'secondary', { title: r.retired })}` : ''}` },
    { key: 'age', title: 'Age', sortable: true, align: 'right' },
    { key: 'pos', title: 'Pos', sortable: true, render: r => (r.pos ? positionLabel(r.pos) : (r.ptype === 'Pitcher' ? 'P' : '')) },
    { key: orgK, title: basis === 'current' ? 'Current org' : 'Season org', sortable: true, html: true, render: r => orgCell(r[orgK], r[lvlK]) },
    { key: 'pot', title: 'Pot', sortable: true, sortValue: r => GRADES.indexOf(r.pot) },
    { key: 'raw_pre', title: 'Raw before', sortable: true, align: 'right', render: r => fmtNum(r.raw_pre, 1), hidden: compact },
    { key: 'raw_post', title: 'Raw after', sortable: true, align: 'right', render: r => fmtNum(r.raw_post, 1) },
    { key: 'delta', title: 'Δ raw', sortable: true, align: 'right', html: true, render: r => fmtDelta(r.delta) },
    { key: 'z', title: 'z', sortable: true, align: 'right', html: true, render: r => fmtDelta(r.z, 2),
      title_attr: r => (r.cohort_mean != null ? `Cohort (age ${r.age}, ${levelLabel(r.season_level)}) mean Δ ${r.cohort_mean}` : '') },
    { key: 'dovr_post', title: 'OVR', sortable: true, align: 'right', html: true,
      render: r => `${esc(r.dovr_post ?? '--')} ${r.dovr_delta ? `<span class="small">${fmtDelta(r.dovr_delta, 0)}</span>` : ''}` },
    { key: 'top_gain', title: 'Best attribute', sortable: true, html: true, hidden: compact,
      render: r => (r.top_gain_attr ? `${esc(attrLabel(r.top_gain_attr))} ${fmtDelta(r.top_gain)}` : '') },
    { key: 'top_loss', title: 'Worst attribute', sortable: true, html: true, hidden: compact,
      render: r => (r.top_loss_attr ? `${esc(attrLabel(r.top_loss_attr))} ${fmtDelta(r.top_loss)}` : '') },
    { key: 'tags', title: 'Notable', html: true, sortable: false, render: r => tagBadges(r.tags, rules) },
    ...extra,
  ];
  return cols;
}

/** Snapshot years with both stages, newest first: [{id, year, pre, post}] */
export async function loadSnapshotYears(signal) {
  const d = await api.get(adm('/analytics/progression-years'), { signal, quiet: true });
  const by = {};
  for (const y of d.years || []) {
    const e = by[y.league_year_id] || (by[y.league_year_id] = { id: Number(y.league_year_id), year: Number(y.league_year), stages: {} });
    e.stages[y.stage] = Number(y.players);
  }
  return Object.values(by)
    .filter(e => e.stages.pre_progression && e.stages.post_progression)
    .sort((a, b) => b.year - a.year);
}

// ── Filter bar ────────────────────────────────────────────────────────────
// Field names match the API's query params, so read() can be passed straight
// through and written to the URL hash. Set filters are multi-selects (a comma
// list; nothing ticked = no filter); a player matches a set filter when he has
// any of its values, and different filters combine with AND. The org filter is
// two pickers, pro orgs and college programs (plus the two amateur pools);
// their selections are sent together as org_id.

const FILTER_KEYS = Object.freeze(['basis', 'level', 'org_kind', 'org_id', 'ptype', 'pos', 'pot', 'tag',
  'age_min', 'age_max', 'q', 'delta_min', 'delta_max', 'z_min', 'raw_min', 'dovr_min', 'retired']);
const INPUT_KEYS = Object.freeze(['basis', 'age_min', 'age_max', 'q', 'delta_min', 'delta_max', 'z_min',
  'raw_min', 'dovr_min', 'retired']);

export const ORG_KIND_LABELS = Object.freeze({
  pro: 'Pro org', college: 'College program', amateur: 'Amateur pool (HS / intl)', none: 'No org',
});

/** Filters as URL params: every filter key present, blank when unset, so a
 *  cleared filter also leaves the hash (setParams merges). */
export function filterUrlParams(f) {
  return { ...Object.fromEntries(FILTER_KEYS.map(k => [k, ''])), ...f };
}

export function filterBarMarkup({ full = false } = {}) {
  const opt = (v, l) => `<option value="${esc(v)}">${esc(l)}</option>`;
  const num = (name, label, step = '1', w = '90px') =>
    `<div class="form-group"><label>${esc(label)}</label><input type="number" name="${name}" step="${step}" style="width:${w}" /></div>`;
  const ms = (key, label) => `<div class="form-group"><label>${esc(label)}</label><div data-ms-key="${key}"></div></div>`;
  return `
    <div class="row rep-filters">
      <div class="form-group"><label>Team basis</label><select name="basis" title="Season org: who held the player in the season just played. Current org: who holds him now (moves with FA, the draft, trades).">${opt('season', 'Season org')}${opt('current', 'Current org')}</select></div>
      ${ms('org_kind', 'Org type')}${ms('pro_org', 'Pro orgs')}${ms('college_org', 'College programs')}
      ${ms('level', 'Level')}${ms('ptype', 'Type')}${ms('pos', 'Position')}${ms('pot', 'Potential')}
      ${num('age_min', 'Age from', '1', '70px')}${num('age_max', 'Age to', '1', '70px')}
      ${full ? `
      ${ms('tag', 'Notable')}
      <div class="form-group"><label>Name or ID</label><input type="text" name="q" style="width:150px" /></div>
      ${num('delta_min', 'Δ raw ≥', '0.5')}${num('delta_max', 'Δ raw ≤', '0.5')}${num('z_min', 'z ≥', '0.1')}
      ${num('raw_min', 'Raw after ≥', '1')}${num('dovr_min', 'OVR ≥', '5')}
      <div class="form-group"><label>Retired</label><select name="retired">${opt('', 'Include')}${opt('0', 'Exclude')}${opt('1', 'Only retired')}</select></div>` : ''}
      <div class="form-group"><label>&nbsp;</label><div class="row">
        <button class="btn btn-primary" data-action="apply" type="button">Apply</button>
        <button class="btn btn-ghost" data-action="reset" type="button">Reset</button></div></div>
    </div>`;
}

const splitList = (v) => (v == null || v === '' ? [] : String(v).split(',').map(x => x.trim()).filter(Boolean));

/**
 * Wire a filter bar rendered by filterBarMarkup inside `root`.
 * Returns { read(), write(params), loadOrgs(lyid), setTags(rules), field(name) }.
 */
export function bindFilterBar(root, { signal, onApply }) {
  const field = (k) => q(root, `[name="${k}"]`);
  const mount = (key, opts) => {
    const box = q(root, `[data-ms-key="${key}"]`);
    return box ? multiSelect(box, { signal, ...opts }) : null;
  };
  const MS = {
    org_kind: mount('org_kind', { placeholder: 'All types', title: 'Reads the team basis',
      options: Object.entries(ORG_KIND_LABELS).map(([v, l]) => ({ value: v, label: l })) }),
    pro_org: mount('pro_org', { placeholder: 'All pro orgs', searchable: true, options: [] }),
    college_org: mount('college_org', { placeholder: 'All programs', searchable: true, options: [] }),
    level: mount('level', { placeholder: 'All levels', options: REPORT_LEVELS.map(l => ({
      value: l, label: `${l} - ${levelName(l)}`, group: l >= 4 ? 'Professional' : 'Amateur' })) }),
    ptype: mount('ptype', { placeholder: 'All', options: [{ value: 'Pitcher', label: 'Pitchers' }, { value: 'Position', label: 'Position players' }] }),
    pos: mount('pos', { placeholder: 'All', options: POS_CODES.map(p => ({ value: p, label: positionLabel(p),
      group: p === 'sp' || p === 'rp' ? 'Pitchers' : 'Position players' })) }),
    pot: mount('pot', { placeholder: 'Any', options: [...GRADES].reverse().map(g => ({ value: g, label: g })) }),
    tag: mount('tag', { placeholder: 'Any', options: [] }),
  };
  // Org ids set before the org lists load (URL, slice click): kept here and
  // handed to the right picker by loadOrgs.
  let pendingOrgIds = [];
  let orgKindById = new Map();

  const read = () => {
    const out = {};
    for (const k of INPUT_KEYS) {
      const f = field(k);
      if (f && f.value !== '') out[k] = f.value;
    }
    if (out.basis === 'season') delete out.basis;
    for (const k of ['org_kind', 'level', 'ptype', 'pos', 'pot', 'tag']) {
      const v = MS[k] ? MS[k].get() : [];
      if (v.length) out[k] = v.join(',');
    }
    const orgs = [...(MS.pro_org ? MS.pro_org.get() : []), ...(MS.college_org ? MS.college_org.get() : []),
      ...pendingOrgIds];
    if (orgs.length) out.org_id = [...new Set(orgs)].join(',');
    return out;
  };
  const write = (p) => {
    p = p || {};
    for (const k of INPUT_KEYS) {
      const f = field(k);
      if (f) f.value = k === 'basis' ? (p.basis || 'season') : (p[k] != null ? String(p[k]) : '');
    }
    for (const k of ['org_kind', 'level', 'ptype', 'pos', 'pot', 'tag']) {
      if (MS[k]) MS[k].set(splitList(p[k]));
    }
    const ids = splitList(p.org_id);
    MS.pro_org && MS.pro_org.set(ids.filter(i => orgKindById.get(i) === 'pro'));
    MS.college_org && MS.college_org.set(ids.filter(i => orgKindById.has(i) && orgKindById.get(i) !== 'pro'));
    pendingOrgIds = ids.filter(i => !orgKindById.has(i));
  };
  async function loadOrgs(lyid) {
    if (!lyid || (!MS.pro_org && !MS.college_org)) return;
    const keep = [...(MS.pro_org ? MS.pro_org.get() : []), ...(MS.college_org ? MS.college_org.get() : []), ...pendingOrgIds];
    const basis = field('basis') ? field('basis').value : 'season';
    try {
      const d = await api.get(adm('/progression-report/orgs'), { signal, quiet: true, params: { league_year_id: lyid, basis } });
      const orgs = d.orgs || [];
      orgKindById = new Map(orgs.map(o => [String(o.id), o.kind]));
      MS.pro_org.setOptions(orgs.filter(o => o.kind === 'pro').map(o => ({ value: o.id, label: o.abbrev })));
      MS.college_org.setOptions([
        ...orgs.filter(o => o.kind === 'college').map(o => ({ value: o.id, label: o.abbrev, group: 'College programs' })),
        ...orgs.filter(o => o.kind === 'amateur').map(o => ({ value: o.id, label: o.abbrev, group: 'Amateur pools' })),
      ]);
      MS.pro_org.set(keep.filter(i => orgKindById.get(i) === 'pro'));
      MS.college_org.set(keep.filter(i => orgKindById.has(i) && orgKindById.get(i) !== 'pro'));
      // An org with nobody on this basis stays in the filter (it matches nobody).
      pendingOrgIds = keep.filter(i => !orgKindById.has(i));
    } catch (_) { /* leave as-is */ }
  }
  function setTags(rules) {
    if (!MS.tag || !rules) return;
    MS.tag.setOptions(Object.entries(rules).map(([k, r]) => ({ value: k, label: r.label, group: r.kind === 'good' ? 'Good' : 'Bad' }))
      .sort((a, b) => a.group.localeCompare(b.group) * -1));
  }
  /** Org label for a scope line ("NYY, LAD" / "3 orgs"). */
  function orgLabel() {
    const parts = [MS.pro_org, MS.college_org].filter(m => m && m.get().length).map(m => m.label());
    return parts.join(' + ');
  }
  on(root, 'click', (e) => {
    const b = e.target.closest('[data-action="apply"], [data-action="reset"]');
    if (!b || !root.contains(b)) return;
    if (b.dataset.action === 'reset') write({});
    onApply(read());
  }, signal);
  on(root, 'keydown', (e) => {
    if (e.key === 'Enter' && e.target.closest('.rep-filters input:not(.ms-search)')) onApply(read());
  }, signal);
  return { read, write, loadOrgs, setTags, field, orgLabel, ms: MS };
}

// ── Player detail modal ───────────────────────────────────────────────────

export async function openPlayerModal(lyid, playerId, { rules, signal } = {}) {
  let d;
  try {
    d = await api.get(adm(`/progression-report/player/${playerId}`), { signal, params: { league_year_id: lyid } });
  } catch (_) { return; }
  const p = d.player;
  const attrs = (d.attributes || []).slice().sort((a, b) => (b.relevant - a.relevant) || (b.delta - a.delta));
  const rows = attrs.map(a => `<tr${a.relevant ? '' : ' class="text-muted"'}><td>${esc(attrLabel(a.attr))}${a.relevant ? '' : ' <span class="small">(not used for his type)</span>'}</td><td class="text-right">${fmtDelta(a.delta)}</td></tr>`).join('');
  const m = openModal({
    title: `${p.name} — ${p.ptype || ''}, age ${p.age}`,
    size: 'lg',
    body: `
      <div class="grid-auto">
        <div class="stat-card"><div class="stat-label">Raw OVR</div><div class="stat-value">${esc(fmtNum(p.raw_post, 1))}</div><div class="stat-sub">${fmtDelta(p.delta)} from ${esc(fmtNum(p.raw_pre, 1))}</div></div>
        <div class="stat-card"><div class="stat-label">vs. his cohort</div><div class="stat-value">${p.z == null ? '--' : fmtDelta(p.z, 2)}</div><div class="stat-sub">age ${esc(p.age)}, ${esc(levelLabel(p.season_level))}: mean Δ ${esc(p.cohort_mean ?? '--')}</div></div>
        <div class="stat-card"><div class="stat-label">OVR (percentile)</div><div class="stat-value">${esc(p.dovr_post ?? '--')}</div><div class="stat-sub">was ${esc(p.dovr_pre ?? '--')}</div></div>
        <div class="stat-card"><div class="stat-label">Placement</div><div class="stat-value small">${orgCell(p.season_org, p.season_level)}</div><div class="stat-sub">now ${orgCell(p.cur_org, p.cur_level)}${p.retired ? ` · retired (${esc(p.retired)})` : ''}</div></div>
      </div>
      <div class="mb-1">${tagBadges(p.tags, rules)} <span class="text-muted small">Mean potential ${esc(p.pot || '?')} · ${esc(p.n_up)} attributes up, ${esc(p.n_down)} down</span></div>
      <div class="table-container"><table class="data-table compact"><thead><tr><th>Attribute</th><th class="text-right">Δ this offseason</th></tr></thead><tbody>${rows}</tbody></table></div>
      <p class="mt-2 small"><a href="#/data/players?id=${esc(p.player_id)}">Open in Data → Players</a> · <a href="#/engine/diagnostics?pane=player&player_id=${esc(p.player_id)}">Multi-season trajectory</a></p>`,
    actions: [{ label: 'Close' }],
  });
  // Links inside navigate away; close the modal with them.
  m.body.addEventListener('click', (e) => { if (e.target.closest('a[href^="#/"]')) m.close(); });
}

export function snapshotNote(meta) {
  if (!meta) return '';
  const st = (meta.stages || []).map(s => `${String(s.stage).replace('_progression', '')} ${fmtNum(s.players)} (${s.taken_at})`).join(' · ');
  return `${fmtNum(meta.players)} players in both snapshots · ${st}`;
}
