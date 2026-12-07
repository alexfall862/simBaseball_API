// features/jobs/calendar.js — the projected league calendar: every scheduled,
// planned and recently finished action in wall-clock time, as the public
// schedule page will show it (or the full admin view with private
// categories and phase-skipped fires). Data: /admin/calendar
// (services/league_events.py). Public feeds: /api/v1/calendar, /api/v1/calendar.ics.

import { api, adm } from '../../core/api.js';
import { bus } from '../../core/bus.js';
import { raw, setHtml, on, q, esc } from '../../core/html.js';
import { badge } from '../../ui/badge.js';
import { multiSelect } from '../../ui/multiselect.js';

const STATUS_KIND = { done: 'success', running: 'running', scheduled: 'info', planned: 'pending', delayed: 'warning', skipped: 'secondary' };

export async function mount(el, ctx) {
  const origin = window.location.origin;
  setHtml(el, raw(`
    <div class="card">
      <div class="card-head">
        <div><h3>League calendar</h3>
          <p class="card-sub text-muted">Every enabled scheduled job, planned date and recent run, replayed in order against the league's current state: the daily sim's fires become "Week 14 games", a planned "start free agency" makes the FA rounds after it count. Users get the public view from <code>/api/v1/calendar</code> or subscribe to <a href="${origin}/api/v1/calendar.ics" target="_blank" rel="noopener">${esc(origin)}/api/v1/calendar.ics</a>. Change what shows in each job's <a href="#/jobs/scheduled">League calendar settings</a>.</p></div>
      </div>
      <div class="row">
        <div class="form-group"><label for="cal-days">Window</label><select id="cal-days">
          <option value="14">Next 2 weeks</option><option value="30">Next 30 days</option><option value="60" selected>Next 60 days</option><option value="120">Next 120 days</option><option value="365">Next year</option></select></div>
        <div class="form-group"><label for="cal-back">History</label><select id="cal-back">
          <option value="0">None</option><option value="3">3 days</option><option value="7" selected>7 days</option><option value="30">30 days</option></select></div>
        <div class="form-group"><label for="cal-view">View</label><select id="cal-view">
          <option value="public">What users see</option><option value="admin">Everything (admin)</option></select></div>
        <div class="form-group"><label>Categories</label><div data-ms="cats"></div></div>
        <div class="form-group"><label class="checkbox-label"><input type="checkbox" id="cal-skipped" /> <span>Show skipped fires</span></label></div>
        <div class="form-group"><label>&nbsp;</label><button class="btn btn-ghost" id="cal-refresh" type="button">Refresh</button></div>
      </div>
      <div id="cal-status" class="small text-muted"></div>
    </div>
    <div class="card"><div id="cal-list"></div></div>`));

  const days = q(el, '#cal-days');
  const back = q(el, '#cal-back');
  const view = q(el, '#cal-view');
  const skipped = q(el, '#cal-skipped');
  if (ctx.params.view === 'admin') view.value = 'admin';
  const cats = multiSelect(q(el, '[data-ms="cats"]'), { placeholder: 'All categories', signal: ctx.signal, onChange: () => load() });

  let categoriesSet = false;
  let labels = {};

  async function load() {
    const now = Date.now();
    const from = new Date(now - Number(back.value) * 86400e3).toISOString();
    const to = new Date(now + Number(days.value) * 86400e3).toISOString();
    const params = { from, to, public: view.value === 'public' ? '1' : '0', skipped: skipped.checked ? '1' : '0' };
    const c = cats.get();
    if (c.length) params.categories = c.join(',');
    setHtml(q(el, '#cal-status'), 'Loading…');
    try {
      const d = await api.get(adm('/calendar'), { signal: ctx.signal, params });
      labels = Object.fromEntries(Object.entries(d.categories || {}).map(([k, v]) => [k, v.label]));
      if (!categoriesSet) {
        cats.setOptions(Object.entries(d.categories || {}).map(([k, v]) => ({ value: k, label: v.label, group: v.public ? 'Public' : 'Admin only' })));
        categoriesSet = true;
      }
      render(d);
    } catch (e) {
      if (e.name === 'AbortError') return;
      setHtml(q(el, '#cal-status'), raw(`<span class="text-danger">${esc(e.message)}</span>`));
    }
  }

  function render(d) {
    const evs = d.events || [];
    const n = evs.length;
    const tentative = evs.filter(e => e.tentative).length;
    setHtml(q(el, '#cal-status'), `${n} event${n === 1 ? '' : 's'}${tentative ? ` · ${tentative} with a projected label` : ''} · league ${d.now.league_year ?? '?'}, ${d.now.phase || '?'}, week ${d.now.week ?? '?'} · times in your browser's zone (league zone ${d.league_timezone})`);
    if (!n) {
      setHtml(q(el, '#cal-list'), raw('<p class="text-muted">Nothing on the calendar in this window. Enable a scheduled job, or add a planned date (schedule "Planned date") or a milestone.</p>'));
      return;
    }
    const byDay = new Map();
    for (const e of evs) {
      const dt = new Date(e.start);
      const key = dt.toLocaleDateString(undefined, { weekday: 'short', year: 'numeric', month: 'short', day: 'numeric' });
      if (!byDay.has(key)) byDay.set(key, []);
      byDay.get(key).push(e);
    }
    const today = new Date().toLocaleDateString(undefined, { weekday: 'short', year: 'numeric', month: 'short', day: 'numeric' });
    const html = [...byDay].map(([day, list]) => `
      <div class="mb-2">
        <h4 class="mb-1">${esc(day)}${day === today ? ' ' + badge('today', 'info') : ''}</h4>
        <table class="data-table compact"><tbody>
          ${list.map(e => `<tr>
            <td style="width:90px" class="mono">${esc(new Date(e.start).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' }))}</td>
            <td><strong>${esc(e.title)}</strong>${e.tentative ? ' <span class="text-muted small" title="The time is the schedule; the label depends on how the season plays out">(projected)</span>' : ''}
              ${e.note ? `<div class="text-muted small">${esc(e.note)}</div>` : ''}
              ${e.status === 'skipped' && e.detail && e.detail.reason ? `<div class="text-muted small">${esc(e.detail.reason)}</div>` : ''}</td>
            <td style="width:170px">${badge(labels[e.category] || e.category, 'secondary')}</td>
            <td style="width:100px">${badge(e.status, STATUS_KIND[e.status] || 'secondary')}</td>
            <td style="width:70px">${e.public ? '' : badge('private', 'secondary')}</td>
            <td style="width:70px">${e.job_id ? `<a class="small" href="#/jobs/runs?job_id=${e.job_id}">job ${e.job_id}</a>` : ''}</td>
          </tr>`).join('')}
        </tbody></table>
      </div>`).join('');
    setHtml(q(el, '#cal-list'), raw(html));
  }

  for (const c of [days, back, view, skipped]) on(c, 'change', () => { if (c === view) ctx.setParams({ view: view.value }); load(); }, ctx.signal);
  on(q(el, '#cal-refresh'), 'click', load, ctx.signal);
  bus.on('jobs:changed', load, ctx.signal);
  await load();
}
