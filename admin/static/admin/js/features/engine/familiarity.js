// features/engine/familiarity.js — positional familiarity: intensity dial, level table,
// transfer matrix, resolution log (weekly practice, camp drills, decay) and the one-time backfill.

import { api, adm } from '../../core/api.js';
import { html, raw, esc, setHtml, delegate, q } from '../../core/html.js';
import { simpleTable, kvTable } from '../../ui/table.js';
import { confirm } from '../../ui/modal.js';
import { toast } from '../../ui/toast.js';
import { busyButton } from '../../ui/task-runner.js';

const LEVEL_NAMES = { 1: 'High school', 2: 'Intl. amateur', 3: 'College', 4: 'Level 4', 5: 'A', 6: 'High-A', 7: 'AA', 8: 'AAA', 9: 'MLB' };
const POS_LABEL = { c: 'C', fb: '1B', sb: '2B', tb: '3B', ss: 'SS', lf: 'LF', cf: 'CF', rf: 'RF', p: 'P' };
const POS_ORDER = ['c', 'fb', 'sb', 'tb', 'ss', 'lf', 'cf', 'rf', 'p'];
const pct = (v) => `${Math.round(Number(v || 0) * 100)}%`;
const numInput = (name, value, { min = 0, max = 100, step = 1, width = 80 } = {}) =>
  `<input type="number" data-k="${esc(name)}" value="${esc(value ?? '')}" min="${min}" max="${max}" step="${step}" style="width:${width}px" />`;

export async function mount(el, ctx) {
  setHtml(el, html`<div id="fam-root"><div class="card"><p class="text-muted">Loading…</p></div></div>`);
  const root = q(el, '#fam-root');

  async function load() {
    const [cfg, status] = await Promise.all([
      api.get(adm('/familiarity/config'), { signal: ctx.signal }),
      api.get(adm('/familiarity/status'), { signal: ctx.signal }),
    ]);
    render(cfg, status);
  }

  function render(cfg, st) {
    if (!cfg.installed) {
      setHtml(root, html`<div class="card"><div class="alert alert-warning"><strong>Not installed.</strong> Apply <code>migrations/season2_position_familiarity.sql</code>, then reload this tab.</div></div>`);
      return;
    }
    const missing = st.practice_weeks_missing || [];
    const levelRows = cfg.levels.map(l => `
      <tr data-level="${l.level}">
        <td>${l.level}</td><td>${esc(LEVEL_NAMES[l.level] || '')}</td>
        <td>${numInput('ready_line', l.ready_line)}</td>
        <td>${numInput('cap', l.cap)}</td>
        <td>${numInput('season_games', l.season_games, { max: 400 })}</td>
        <td>${numInput('intensity_override', l.intensity_override == null ? '' : Math.round(l.intensity_override * 100), { step: 5 })}</td>
      </tr>`).join('');
    const tDefault = cfg.transfer_default || cfg.transfer;
    const overrides = cfg.transfer_overrides || [];
    const tCell = (from, to) => {
      if (from === to) return '<td class="text-muted">—</td>';
      const v = Math.round(Number((cfg.transfer[from] || {})[to] || 0) * 100);
      const d = Math.round(Number((tDefault[from] || {})[to] || 0) * 100);
      return `<td><input type="number" class="fam-t" data-from="${from}" data-to="${to}" data-default="${d}"
        value="${v}" min="0" max="100" step="5" title="Default ${d}%" style="width:62px${v !== d ? ';border-color:var(--warning);background:var(--warning-soft)' : ''}" /></td>`;
    };
    const transferRows = POS_ORDER.map(from =>
      `<tr><th>${POS_LABEL[from]}</th>${POS_ORDER.map(to => tCell(from, to)).join('')}</tr>`).join('');
    const run = (r) => r ? `${esc(r.ran_at)}${r.summary ? ` — <span class="text-muted small">${esc(JSON.stringify(r.summary))}</span>` : ''}` : '<span class="text-muted">not run</span>';

    setHtml(root, html`
      <div class="card">
        <div class="card-head"><div><h3>Penalty intensity</h3>
          <p class="card-sub text-muted">How much of the full unfamiliarity penalty applies. 0% records and displays familiarity but penalises nobody. Planned ramp: 25% per season up to 100%. A change takes effect on the next simulated week.</p></div></div>
        <div class="row" style="align-items:center;gap:16px">
          <input type="range" id="fam-intensity" min="0" max="100" step="5" value="${Math.round(cfg.intensity * 100)}" style="flex:1;max-width:420px" />
          <strong id="fam-intensity-label" style="min-width:56px">${pct(cfg.intensity)}</strong>
          <button class="btn btn-primary" id="fam-save-intensity">Save intensity</button>
        </div>
        ${raw(st.backfill ? '' : '<div class="alert alert-warning mt-2"><strong>Backfill has not run.</strong> Players without familiarity are treated as neutral, so raising intensity before the backfill has little effect.</div>')}
      </div>

      <div class="grid-2">
        <div class="card">
          <div class="card-head"><div><h3>Resolution log</h3>
            <p class="card-sub text-muted">Steps that must run and when they last did, for league year id ${st.league_year_id ?? '—'}${st.year ? ` (${st.year})` : ''}.</p></div></div>
          ${raw(missing.length ? `<div class="alert alert-danger"><strong>${missing.length} practice week(s) not resolved:</strong> ${esc(missing.join(', '))}. Use "Resolve missing weeks".</div>` : '')}
          ${raw(kvTable([
            ['One-time backfill', run(st.backfill)],
            ['Weekly practice (advance week)', `${(st.practice_weeks_run || []).length} week(s) resolved${(st.practice_weeks_run || []).length ? `, latest week ${Math.max(...st.practice_weeks_run)}` : ''}`],
            ['Camp position drills (training camp)', run(st.camp_drill)],
            [`Decay for ${st.year ?? 'this year'} (end season)`, run(st.decay)],
            [`Decay for ${st.year ? st.year - 1 : 'last year'}`, run(st.previous_decay)],
            ['Players with familiarity', `${st.players_with_rows ?? 0} (${st.rows ?? 0} rows)`],
          ], { html: true }))}
          <div class="button-group mt-2">
            <button class="btn btn-secondary" id="fam-backfill">${st.backfill ? 'Run backfill catch-up' : 'Run backfill'}</button>
            <button class="btn btn-secondary" id="fam-catchup" ${missing.length ? '' : 'disabled'}>Resolve missing weeks</button>
            <button class="btn btn-ghost" id="fam-refresh">Refresh</button>
          </div>
        </div>
        <div class="card">
          <h3>Familiarity by position</h3>
          ${raw(simpleTable(['Position', 'Players', 'Mean score'], (st.by_position || []).map(r => [POS_LABEL[r.position_code] || r.position_code, r.players, r.mean])))}
        </div>
      </div>

      <div class="card">
        <div class="card-head"><div><h3>Levels</h3>
          <p class="card-sub text-muted">Ready line: the score at which a player carries no penalty at that level. Cap: the highest score play at that level can produce. Season games: full-time games in which a regular closes 90% of the gap to the cap. Intensity override (%): leave empty to use the global dial.</p></div></div>
        <div class="table-container"><table class="data-table" id="fam-levels">
          <thead><tr><th>Level</th><th></th><th>Ready line</th><th>Cap</th><th>Season games</th><th>Intensity override %</th></tr></thead>
          <tbody>${raw(levelRows)}</tbody></table></div>
        <div class="row mt-2" style="gap:16px;flex-wrap:wrap;align-items:flex-end">
          <label>Practice share<br>${raw(numInput('practice_share', cfg.practice_share, { max: 2, step: 0.05 }))}</label>
          <label>Camp drill points<br>${raw(numInput('camp_points', cfg.camp_points))}</label>
          <label>Attribute steps per season<br>${raw(numInput('practice_attr_steps', cfg.practice_attr_steps, { max: 4, step: 0.25 }))}</label>
          <label>Auto-lineup weight<br>${raw(numInput('lineup_weight', cfg.lineup_weight, { max: 1, step: 0.05 }))}</label>
          <button class="btn btn-primary" id="fam-save-levels">Save levels and tunables</button>
        </div>
      </div>

      <div class="card">
        <div class="card-head"><div><h3>Transfer between positions</h3>
          <p class="card-sub text-muted">Row: where the experience is. Column: % of it that counts there. A player's familiarity at a position is the higher of his own score there and the best transferred score, and learning a new position starts from that value. Changing a cell does not rewrite stored scores: it changes penalties and the starting point for learning from the next simulated week. Highlighted cells differ from the default (hover for it); clear a cell to put the default back.</p></div></div>
        <div class="table-container"><table class="data-table" id="fam-transfer">
          <thead><tr><th>From \\ To</th>${raw(POS_ORDER.map(p => `<th>${POS_LABEL[p]}</th>`).join(''))}</tr></thead>
          <tbody>${raw(transferRows)}</tbody></table></div>
        <div class="row mt-2" style="gap:16px;align-items:center">
          <button class="btn btn-primary" id="fam-save-transfer">Save transfer</button>
          <button class="btn btn-secondary" id="fam-reset-transfer" ${overrides.length ? '' : 'disabled'}>Reset all to defaults</button>
          <span class="text-muted small">${overrides.length ? `${overrides.length} cell(s) changed from the default` : 'All cells at their defaults'}</span>
        </div>
      </div>

      <div class="card">
        <h3>Severity and decay</h3>
        ${raw(simpleTable(['Position', 'Severity'], POS_ORDER.map(p => [POS_LABEL[p], pct(cfg.severity[p])])))}
        <p class="text-muted small mt-2">Decay at end-season by seasons idle: ${esc(Object.entries(cfg.decay.pct_by_idle_seasons).map(([k, v]) => `${k}: ${pct(v)}`).join(', '))}, 6+: ${pct(cfg.decay.pct_max)}, plus ${cfg.decay.flat} flat point. One idle season costs nothing.</p>
      </div>`);

    const slider = q(root, '#fam-intensity');
    slider.addEventListener('input', () => { q(root, '#fam-intensity-label').textContent = `${slider.value}%`; }, { signal: ctx.signal });

    busyButton(q(root, '#fam-save-intensity'), async () => {
      const value = Number(slider.value) / 100;
      const ok = await confirm({ title: `Set intensity to ${slider.value}%?`, message: 'Applies to every level without an override, from the next simulated week.' });
      if (!ok) return;
      await api.put(adm('/familiarity/config'), { intensity: value }, { signal: ctx.signal });
      toast.success(`Intensity set to ${slider.value}%`);
      await load();
    });

    busyButton(q(root, '#fam-save-levels'), async () => {
      const levels = [...root.querySelectorAll('#fam-levels tbody tr')].map(tr => {
        const v = (k) => tr.querySelector(`[data-k="${k}"]`).value;
        const ov = v('intensity_override');
        return { level: Number(tr.dataset.level), ready_line: Number(v('ready_line')), cap: Number(v('cap')),
                 season_games: Number(v('season_games')), intensity_override: ov === '' ? null : Number(ov) / 100 };
      });
      const t = (k) => Number(root.querySelector(`label [data-k="${k}"]`).value);
      await api.put(adm('/familiarity/config'), {
        levels, practice_share: t('practice_share'), camp_points: t('camp_points'),
        practice_attr_steps: t('practice_attr_steps'), lineup_weight: t('lineup_weight'),
      }, { signal: ctx.signal });
      toast.success('Levels and tunables saved');
      await load();
    });

    busyButton(q(root, '#fam-save-transfer'), async () => {
      const transfer = {};
      let changed = 0;
      for (const inp of root.querySelectorAll('#fam-transfer .fam-t')) {
        const { from, to } = inp.dataset;
        const cur = Math.round(Number((cfg.transfer[from] || {})[to] || 0) * 100);
        const txt = inp.value.trim();
        if (txt === '') {
          if (cur !== Number(inp.dataset.default)) { (transfer[from] ||= {})[to] = null; changed++; }
          continue;
        }
        const n = Number(txt);
        if (!Number.isFinite(n) || n < 0 || n > 100) {
          toast.error(`${POS_LABEL[from]} → ${POS_LABEL[to]} must be 0 to 100`);
          inp.focus();
          return;
        }
        if (Math.round(n) !== cur) { (transfer[from] ||= {})[to] = n / 100; changed++; }
      }
      if (!changed) { toast.info('No transfer changes to save'); return; }
      const ok = await confirm({ title: `Save ${changed} transfer change(s)?`, message: 'Takes effect from the next simulated week. Stored scores are not rewritten.' });
      if (!ok) return;
      await api.put(adm('/familiarity/config'), { transfer }, { signal: ctx.signal });
      toast.success(`Saved ${changed} transfer change(s)`);
      await load();
    });

    busyButton(q(root, '#fam-reset-transfer'), async () => {
      const ok = await confirm({ title: 'Reset the transfer matrix?', message: `Puts all ${overrides.length} changed cell(s) back to their defaults, from the next simulated week.` });
      if (!ok) return;
      await api.put(adm('/familiarity/config'), { transfer_reset: true }, { signal: ctx.signal });
      toast.success('Transfer matrix reset to defaults');
      await load();
    });

    busyButton(q(root, '#fam-backfill'), async () => {
      const ok = await confirm({
        title: st.backfill ? 'Run backfill catch-up?' : 'Run the one-time backfill?',
        message: st.backfill
          ? 'Seeds only players who have no familiarity yet. Existing scores are not changed.'
          : 'Seeds every player from recorded fielding time, listed position or synthetic amateur experience.',
      });
      if (!ok) return;
      const r = await api.post(adm('/familiarity/backfill'), { force: !!st.backfill }, { signal: ctx.signal });
      toast.success(`Backfill wrote ${r.rows_written ?? 0} row(s)`);
      await load();
    });

    busyButton(q(root, '#fam-catchup'), async () => {
      for (const week of missing) {
        await api.post(adm('/familiarity/practice-week'), { league_year_id: st.league_year_id, week }, { signal: ctx.signal });
      }
      toast.success(`Resolved ${missing.length} week(s)`);
      await load();
    });
  }

  delegate(el, 'click', '#fam-refresh', () => { load().catch(() => {}); }, ctx.signal);
  await load();
}
