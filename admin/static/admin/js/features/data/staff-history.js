// features/data/staff-history.js — who ran each organization, season by season.
// Terms are recorded each week from the seats on `organizations` (from 2027 on).
// A past season is filled once from the seats as they stand now (backfill), and
// any term can be corrected here when we know who held a seat.
// Backend: admin/__init__.py (/admin/staff-history*), services/staff_history.py.

import { api, adm } from '../../core/api.js';
import { html, raw, esc, setHtml, on, delegate, q } from '../../core/html.js';
import { dataTable } from '../../ui/table.js';
import { openModal, confirm } from '../../ui/modal.js';
import { badge } from '../../ui/badge.js';
import { toast } from '../../ui/toast.js';

const SOURCE_TONE = { recorded: 'secondary', backfill: 'warning', admin: 'info' };

export async function mount(el, ctx) {
  setHtml(el, html`
    <div class="card">
      <div class="card-head">
        <div><h3>Staff history</h3><p class="card-sub text-muted">Who held each seat, season by season. Weekly recording keeps the current season up to date. A <em>backfill</em> term was copied from the seats as they stood when the backfill ran: correct it here when you know who really held the seat. Any change you make is marked <em>admin</em>.</p></div>
        <div class="button-group">
          <button class="btn btn-sm btn-ghost" data-action="refresh">Refresh</button>
          <button class="btn btn-sm btn-secondary" data-action="record">Record seats now</button>
          <button class="btn btn-sm btn-secondary" data-action="backfill">Backfill a season…</button>
          <button class="btn btn-sm btn-primary" data-action="add">Add a term</button>
        </div>
      </div>
      <div class="form-row">
        <div class="form-group"><label for="sh-season">Season</label><select id="sh-season"></select></div>
        <div class="form-group"><label for="sh-org">Organization</label><select id="sh-org"></select></div>
        <div class="form-group"><label for="sh-filter">Filter</label><input type="search" id="sh-filter" placeholder="username" /></div>
      </div>
      <div id="sh-status" class="text-muted small"></div>
      <div id="sh-table" class="mt-1"></div>
    </div>`);

  let data = { installed: true, roles: {}, seasons: [], orgs: [], terms: [] };
  let season = ctx.params.season || '';
  let org = ctx.params.org || '';

  const orgOf = (id) => data.orgs.find(o => o.id === Number(id));
  const roleLabel = (role) => data.roles[role] || role;
  const weeks = (t) => {
    if (t.first_week == null && t.last_week == null) return 'whole season';
    if (t.first_week === t.last_week) return `week ${t.first_week}`;
    return `weeks ${t.first_week ?? 'start'}–${t.last_week ?? 'end'}`;
  };

  const table = dataTable(q(el, '#sh-table'), {
    rowKey: 'id', sortKey: 'league_year', emptyText: 'No staff terms match.',
    columns: [
      { key: 'league_year', title: 'Season', sortable: true, render: t => t.league_year ?? `id ${t.league_year_id}` },
      { key: 'org_abbrev', title: 'Org', sortable: true },
      { key: 'role', title: 'Seat', sortable: true, render: t => roleLabel(t.role) },
      { key: 'username', title: 'User', sortable: true },
      { key: 'first_week', title: 'Weeks', sortable: true, nowrap: true, render: weeks },
      { key: 'source', title: 'Source', sortable: true, html: true, render: t => badge(t.source, SOURCE_TONE[t.source] || 'secondary') },
      { key: 'note', title: 'Note', render: t => t.note || '' },
      {
        key: '_act', title: '', html: true, nowrap: true,
        render: t => `<div class="button-group">
          <button class="btn btn-xs btn-ghost" data-action="edit" data-id="${t.id}">Edit</button>
          <button class="btn btn-xs btn-ghost" data-action="delete" data-id="${t.id}">Delete</button></div>`,
      },
    ],
  });

  function fillFilters() {
    q(el, '#sh-season').innerHTML = '<option value="">All seasons</option>'
      + data.seasons.map(s => `<option value="${s.id}"${String(s.id) === season ? ' selected' : ''}>${esc(s.year)}</option>`).join('');
    q(el, '#sh-org').innerHTML = '<option value="">All organizations</option>'
      + data.orgs.map(o => `<option value="${o.id}"${String(o.id) === org ? ' selected' : ''}>${esc(`${o.league === 'college' ? 'College' : 'MLB'} · ${o.abbrev}`)}</option>`).join('');
  }

  function render() {
    const f = q(el, '#sh-filter').value.trim().toLowerCase();
    const rows = data.terms.filter(t => !f || String(t.username).toLowerCase().includes(f));
    table.setRows(rows);
    q(el, '#sh-status').textContent = data.installed
      ? `${rows.length} of ${data.terms.length} terms shown`
      : 'The staff history table is not installed: run migrations/season2_staff_history.sql first.';
  }

  async function load() {
    table.setLoading();
    const params = new URLSearchParams();
    if (season) params.set('league_year_id', season);
    if (org) params.set('org_id', org);
    try {
      data = await api.get(adm(`/staff-history${params.toString() ? `?${params}` : ''}`), { signal: ctx.signal });
      fillFilters();
      render();
    } catch (e) {
      if (e.name !== 'AbortError') { table.setError(e.message); q(el, '#sh-status').textContent = e.message; }
    }
  }

  /** The add/edit form. A term's season and org are fixed once made. */
  function openTerm(term) {
    const editing = Boolean(term);
    const seasonOpts = data.seasons.map(s => `<option value="${s.id}"${String(s.id) === (season || String(data.seasons[0]?.id ?? '')) ? ' selected' : ''}>${esc(s.year)}</option>`).join('');
    const orgOpts = data.orgs.map(o => `<option value="${o.id}"${String(o.id) === org ? ' selected' : ''}>${esc(`${o.league === 'college' ? 'College' : 'MLB'} · ${o.abbrev}`)}</option>`).join('');
    const h = openModal({
      title: editing ? `Edit ${term.org_abbrev} ${roleLabel(term.role)}, ${term.league_year ?? ''}` : 'Add a staff term',
      body: html`
        ${editing ? '' : raw(`
          <label class="form-group"><span>Season</span><select id="st-season">${seasonOpts}</select></label>
          <label class="form-group"><span>Organization</span><select id="st-org">${orgOpts}</select></label>`)}
        <label class="form-group"><span>Seat</span><select id="st-role"></select></label>
        <label class="form-group"><span>Username</span><input type="text" id="st-user" autocomplete="off" value="${editing ? term.username : ''}" /></label>
        <div class="form-row">
          <label class="form-group"><span>First week</span><input type="number" id="st-first" min="0" max="80" value="${editing && term.first_week != null ? String(term.first_week) : ''}" /></label>
          <label class="form-group"><span>Last week</span><input type="number" id="st-last" min="0" max="80" value="${editing && term.last_week != null ? String(term.last_week) : ''}" /></label>
        </div>
        <p class="text-muted small">Leave both weeks empty for the whole season.</p>
        <label class="form-group"><span>Note</span><input type="text" id="st-note" maxlength="200" value="${editing && term.note ? term.note : ''}" placeholder="optional: how we know" /></label>`,
      actions: [],
    });
    const roleSel = h.body.querySelector('#st-role');
    const orgSel = h.body.querySelector('#st-org');
    const fillRoles = () => {
      const target = editing ? orgOf(term.org_id) : orgOf(orgSel.value);
      const roles = target ? target.roles : Object.keys(data.roles);
      roleSel.innerHTML = roles.map(r => `<option value="${esc(r)}"${editing && r === term.role ? ' selected' : ''}>${esc(roleLabel(r))}</option>`).join('');
    };
    if (orgSel) on(orgSel, 'change', fillRoles, ctx.signal);
    fillRoles();

    const value = (id) => h.body.querySelector(id).value.trim();
    h.setActions([
      { label: 'Cancel', cls: 'btn-secondary', onClick: (hh) => hh.close() },
      {
        label: editing ? 'Save' : 'Add', cls: 'btn-primary', onClick: async (hh) => {
          const body = {
            role: roleSel.value, username: value('#st-user'),
            first_week: value('#st-first'), last_week: value('#st-last'), note: value('#st-note'),
          };
          if (!body.username) { toast.warn('Enter a username'); return; }
          if (editing) {
            await api.put(adm(`/staff-history/${term.id}`), body, { signal: ctx.signal });
            toast.success('Term saved');
          } else {
            await api.post(adm('/staff-history'), {
              ...body, league_year_id: Number(value('#st-season')), org_id: Number(orgSel.value),
            }, { signal: ctx.signal });
            toast.success('Term added');
          }
          hh.close();
          await load();
        },
      },
    ]);
  }

  async function remove(term) {
    const ok = await confirm({
      title: 'Delete term', danger: true, confirmLabel: 'Delete',
      message: `Delete ${term.username} as ${roleLabel(term.role)} of ${term.org_abbrev} (${term.league_year ?? ''}, ${weeks(term)})?`,
    });
    if (!ok) return;
    await api.del(adm(`/staff-history/${term.id}`), { signal: ctx.signal });
    toast.success('Term deleted');
    await load();
  }

  async function recordNow() {
    const res = await api.post(adm('/staff-history/record'), {}, { signal: ctx.signal });
    if (!res.ran) { toast.warn(`Nothing recorded: ${res.reason}`); return; }
    toast.success(`Recorded: ${res.opened} new terms, ${res.extended} extended`);
    await load();
  }

  /** Dry run first, list what would be added, then run on confirmation. */
  function openBackfill() {
    const opts = data.seasons.map(s => `<option value="${s.id}">${esc(s.year)}</option>`).join('');
    const h = openModal({
      title: 'Backfill a season',
      size: 'lg',
      body: html`
        <p class="text-muted small">Copies the seats as they stand now into the season chosen, one whole-season term per filled seat. Seats that already have a term that season are left alone, so running it again adds nothing new. Correct any term afterwards where you know who really held it.</p>
        <label class="form-group"><span>Season</span><select id="bf-season">${raw(opts)}</select></label>
        <div id="bf-preview" class="mt-1"></div>`,
      actions: [],
    });
    const seasonSel = h.body.querySelector('#bf-season');
    const preview = h.body.querySelector('#bf-preview');
    const oldest = data.seasons[data.seasons.length - 1];
    if (oldest) seasonSel.value = String(oldest.id);
    let ready = false;

    const check = async () => {
      ready = false;
      preview.textContent = 'Checking…';
      try {
        const res = await api.post(adm('/staff-history/backfill'), {
          league_year_id: Number(seasonSel.value), dry_run: true,
        }, { signal: ctx.signal });
        ready = res.added.length > 0;
        preview.innerHTML = res.added.length
          ? `<p>${res.added.length} terms would be added:</p><ul class="small">${res.added.map(a =>
            `<li>${esc(orgOf(a.org_id)?.abbrev ?? `org ${a.org_id}`)} · ${esc(roleLabel(a.role))} · ${esc(a.username)}</li>`).join('')}</ul>`
          : '<p class="text-muted">Nothing to add: every filled seat already has a term that season.</p>';
      } catch (e) {
        if (e.name !== 'AbortError') preview.textContent = e.message;
      }
    };
    on(seasonSel, 'change', check, ctx.signal);
    void check();

    h.setActions([
      { label: 'Cancel', cls: 'btn-secondary', onClick: (hh) => hh.close() },
      {
        label: 'Backfill', cls: 'btn-primary', onClick: async (hh) => {
          if (!ready) { toast.warn('Nothing to add for that season'); return; }
          const res = await api.post(adm('/staff-history/backfill'), {
            league_year_id: Number(seasonSel.value), dry_run: false,
          }, { signal: ctx.signal });
          toast.success(`Backfilled ${res.added.length} terms`);
          hh.close();
          season = seasonSel.value;
          ctx.setParams({ season, org });
          await load();
        },
      },
    ]);
  }

  on(q(el, '#sh-season'), 'change', () => { season = q(el, '#sh-season').value; ctx.setParams({ season, org }); void load(); }, ctx.signal);
  on(q(el, '#sh-org'), 'change', () => { org = q(el, '#sh-org').value; ctx.setParams({ season, org }); void load(); }, ctx.signal);
  on(q(el, '#sh-filter'), 'input', render, ctx.signal);
  delegate(el, 'click', '[data-action]', async (e, btn) => {
    const a = btn.dataset.action;
    const term = data.terms.find(t => t.id === Number(btn.dataset.id));
    try {
      if (a === 'refresh') await load();
      else if (a === 'record') await recordNow();
      else if (a === 'backfill') openBackfill();
      else if (a === 'add') openTerm(null);
      else if (a === 'edit' && term) openTerm(term);
      else if (a === 'delete' && term) await remove(term);
    } catch (err) { if (err && err.name === 'AbortError') return; }
  }, ctx.signal);

  await load();
}
