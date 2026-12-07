// features/discord/routing.js — the Discord bot: status, settings, and where each message posts.
//   GET  /admin/discord                    status + settings + messages (route, last post)
//   GET  /admin/discord/servers            the bot's servers, channels and active threads
//   PUT  /admin/discord/settings           mode and thresholds
//   PUT  /admin/discord/routes/<key>       {enabled, channel_id, channel_name}
//   POST /admin/discord/routes/<key>/test  send a test message
//   POST /admin/jobs/run                   {job_type: 'discord_post', params: {message, force}}

import { api, adm } from '../../core/api.js';
import { html, raw, esc, setHtml, on, delegate, q, qa } from '../../core/html.js';
import { relTime, fmtDate } from '../../core/format.js';
import { field, formGrid, readForm } from '../../ui/form.js';
import { badge, statusBadge, kpi, alertBox } from '../../ui/badge.js';
import { runTracked } from '../../ui/task-runner.js';
import { confirm } from '../../ui/modal.js';
import { toast } from '../../ui/toast.js';

const MODE_KIND = { live: 'success', dry_run: 'warning', off: 'secondary' };
const MODE_HELP = {
  off: 'Nothing is selected, rendered or posted.',
  dry_run: 'Everything is selected and rendered, and written to the log instead of Discord. Nothing is recorded as posted.',
  live: 'Posts go to Discord.',
};

function channelOptions(servers, current, currentName) {
  const seen = new Set();
  let out = '<option value="">— no channel —</option>';
  for (const s of servers) {
    out += `<optgroup label="${esc(s.name)}">` + s.channels.map(c => {
      seen.add(c.id);
      const label = `${c.kind === 'thread' ? '' : '#'}${c.name}${c.group ? `  (${c.group})` : ''}`;
      return `<option value="${esc(c.id)}" data-guild="${esc(s.id)}" data-name="${esc(`${c.kind === 'thread' ? '' : '#'}${c.name}`)}"${c.id === current ? ' selected' : ''}>${esc(label)}</option>`;
    }).join('') + '</optgroup>';
  }
  if (current && !seen.has(current)) {
    out += `<option value="${esc(current)}" data-name="${esc(currentName || '')}" selected>${esc(currentName || current)} (not visible to the bot)</option>`;
  }
  return out;
}

export async function mount(el, ctx) {
  setHtml(el, html`
    <div id="dc-status"></div>
    <div class="card">
      <div class="card-head">
        <div><h3>Settings</h3><p class="card-sub text-muted">The bot token, application id, site address and clip service are environment variables. Everything else is set here.</p></div>
        <div class="card-actions"><button class="btn btn-primary btn-sm" data-action="save-settings">Save settings</button></div>
      </div>
      <div id="dc-settings"></div>
    </div>
    <div class="card">
      <div class="card-head">
        <div><h3>What posts where</h3><p class="card-sub text-muted" id="dc-bot">Loading the bot's channels…</p></div>
        <div class="card-actions row">
          <select id="dc-bulk-league"><option value="MLB">All MLB messages</option><option value="College">All College messages</option></select>
          <select id="dc-bulk-channel"></select>
          <button class="btn btn-secondary btn-sm" data-action="bulk">Apply</button>
          <button class="btn btn-primary btn-sm" data-action="post-due" title="Runs the discord_post job for every message">Post what is due</button>
        </div>
      </div>
      <div id="dc-progress"></div>
      <div id="dc-routes" class="table-container"></div>
      <p class="text-muted small mt-1">To post automatically, schedule the <strong>Discord: post what is due</strong> job under Jobs (every 10 minutes is fine: each post goes out once).</p>
    </div>`);

  let overview = null;
  let servers = [];
  let serversError = null;

  function renderStatus() {
    const o = overview;
    const m = o.mode;
    const warnings = [];
    if (!o.token_set) warnings.push('DISCORD_BOT_TOKEN is not set: nothing can be posted, and channels cannot be listed.');
    if (!o.clip_service.ok) warnings.push(`Clip service: ${o.clip_service.error || 'not answering'}. Clips and cards cannot be drawn.`);
    if (!o.site_url_set) warnings.push('PUBLIC_SITE_URL is not set: clip posts will carry no links back to the replay.');
    const unrouted = o.messages.filter(x => x.enabled && !x.channel_id).length;
    if (m.effective === 'live' && unrouted) warnings.push(`${unrouted} message(s) are on but have no channel, so they will not post.`);
    setHtml(q(el, '#dc-status'), raw(`
      <div class="grid-4">
        ${kpi({ label: 'Mode', value: m.effective.replace('_', ' '), kind: m.effective === 'live' ? 'success' : m.effective === 'dry_run' ? 'warning' : '', sub: m.admin ? 'set here' : 'from DISCORD_MODE' })}
        ${kpi({ label: 'Bot token', value: o.token_set ? 'Set' : 'Missing', kind: o.token_set ? 'success' : 'danger', sub: 'DISCORD_BOT_TOKEN' })}
        ${kpi({ label: 'Clip service', value: o.clip_service.ok ? 'Ready' : 'Down', kind: o.clip_service.ok ? 'success' : 'danger', sub: o.clip_service.ok ? `renderer v${o.clip_service.render_version ?? '?'}` : 'see below' })}
        ${kpi({ label: 'Routed', value: `${o.messages.filter(x => x.enabled && x.channel_id).length} / ${o.messages.length}`, sub: 'messages with a channel' })}
      </div>
      ${warnings.map(w => alertBox('warning', w)).join('')}
      ${o.invite_url ? `<p class="small text-muted mb-2">Add the bot to a server: <a href="${esc(o.invite_url)}" target="_blank" rel="noopener">invite link</a> (View Channel, Send Messages, Send Messages in Threads, Embed Links, Attach Files).</p>` : ''}`));
  }

  function renderSettings() {
    const s = overview.settings;
    const env = overview.mode.environment;
    setHtml(q(el, '#dc-settings'), raw(formGrid([
      field.select('mode', 'Mode', [
        { value: '', label: `Follow DISCORD_MODE (${env.replace('_', ' ')})` },
        { value: 'off', label: 'Off' }, { value: 'dry_run', label: 'Dry run' }, { value: 'live', label: 'Live' },
      ], { value: s.mode || '', help: MODE_HELP[overview.mode.effective] }),
      field.number('signing_min_value', 'Signing card from ($ total value)', { value: s.signing_min_value, min: 0, step: 1000000, help: 'Smaller signings go on the round-up card.' }),
      field.number('commit_min_stars', 'Commitment card from (stars)', { value: s.commit_min_stars, min: 1, max: 5, help: 'Other recruits go on the commitments-this-week card.' }),
      field.number('home_run_limit', 'Home runs per clip', { value: s.home_run_limit, min: 1, max: 15 }),
      field.number('reel_limit', 'Plays per weekly reel', { value: s.reel_limit, min: 1, max: 15 }),
      field.number('reel_per_game', 'Reel plays from one game', { value: s.reel_per_game, min: 1, max: 5 }),
    ], { cols: 3 })));
  }

  function lastPost(mg) {
    const p = mg.last_post;
    if (!p) return '<span class="text-muted small">never</span>';
    const when = `Week ${p.season_week}${(p.season_subweek || '').toUpperCase()}`;
    return `${statusBadge(p.status === 'posted' ? 'success' : p.status)} <span class="small" title="${esc(fmtDate(p.updated_at))}">${esc(when)} · ${esc(relTime(p.updated_at))}</span>${p.status === 'failed' && p.detail ? `<div class="text-danger small">${esc(String(p.detail).slice(0, 140))}</div>` : ''}`;
  }

  function renderRoutes() {
    const rows = overview.messages.map(mg => `
      <tr data-key="${esc(mg.key)}">
        <td class="nowrap">${badge(mg.league, mg.league === 'MLB' ? 'info' : 'warning')}</td>
        <td><strong>${esc(mg.label)}</strong><div class="text-muted small">${esc(mg.description)}</div><div class="text-muted small">${esc(mg.when)}</div></td>
        <td><label class="checkbox-label"><input type="checkbox" data-role="enabled"${mg.enabled ? ' checked' : ''} /> <span>On</span></label></td>
        <td>${servers.length
          ? `<select data-role="channel">${channelOptions(servers, mg.channel_id, mg.channel_name)}</select>`
          : `<input type="text" data-role="channel" value="${esc(mg.channel_id || '')}" placeholder="channel id" />`}</td>
        <td>${lastPost(mg)}</td>
        <td><div class="row nowrap">
          <button class="btn btn-xs btn-primary" data-action="save">Save</button>
          <button class="btn btn-xs btn-secondary" data-action="test" title="Send a test message to this channel now">Test</button>
          <button class="btn btn-xs btn-secondary" data-action="post" title="Post this message now, for the latest finished week or subweek">Post now</button>
        </div></td>
      </tr>`).join('');
    setHtml(q(el, '#dc-routes'), raw(`<table class="data-table"><thead><tr><th>League</th><th>Message</th><th>On</th><th>Channel or thread</th><th>Last post</th><th></th></tr></thead><tbody>${rows}</tbody></table>`));
    setHtml(q(el, '#dc-bulk-channel'), raw(channelOptions(servers, null, null)));
    q(el, '#dc-bot').textContent = serversError
      ? `Could not list channels (${serversError}). Type a channel id instead.`
      : servers.length
        ? `Posting as ${overview.bot ? overview.bot.name : 'the bot'}, in ${servers.map(s => s.name).join(', ')}. Threads listed are the active ones.`
        : 'The bot is not in any server yet. Use the invite link above, then reload this page to pick channels by name.';
  }

  async function load() {
    const d = await api.get(adm('/discord'), { signal: ctx.signal });
    overview = { ...d, bot: overview && overview.bot };
    renderStatus(); renderSettings(); renderRoutes();
  }

  async function loadServers() {
    try {
      const d = await api.get(adm('/discord/servers'), { signal: ctx.signal, quiet: true });
      servers = d.servers || [];
      serversError = null;
      if (overview) overview.bot = d.bot;
    } catch (e) {
      if (e.name === 'AbortError') return;
      servers = [];
      serversError = (e.body && e.body.message) || e.message;
    }
    if (overview) renderRoutes();
  }

  function rowValues(tr) {
    const input = q(tr, '[data-role="channel"]');
    const opt = input.tagName === 'SELECT' ? input.selectedOptions[0] : null;
    return {
      enabled: q(tr, '[data-role="enabled"]').checked,
      channel_id: input.value.trim() || null,
      channel_name: opt && opt.value ? opt.dataset.name || null : null,
      guild_id: opt && opt.value ? opt.dataset.guild || null : null,
    };
  }

  async function saveRow(tr, { quiet = false } = {}) {
    const d = await api.put(adm(`/discord/routes/${tr.dataset.key}`), rowValues(tr), { signal: ctx.signal });
    if (d.warning) toast.warn(d.warning); else if (!quiet) toast.success('Saved');
  }

  async function runPost(params, label) {
    await runTracked({
      el: q(el, '#dc-progress'), label, signal: ctx.signal,
      start: () => api.post(adm('/jobs/run'), { job_type: 'discord_post', params }),
    }).catch(() => {});
    await load();
  }

  delegate(el, 'click', '[data-action]', async (e, btn) => {
    const action = btn.dataset.action;
    const tr = btn.closest('tr[data-key]');
    if (action === 'save-settings') {
      const d = await api.put(adm('/discord/settings'), readForm(q(el, '#dc-settings')), { signal: ctx.signal });
      overview = { ...d, bot: overview.bot };
      renderStatus(); renderSettings(); renderRoutes();
      return toast.success('Settings saved');
    }
    if (action === 'save') { await saveRow(tr); return load(); }
    if (action === 'test') {
      await saveRow(tr, { quiet: true });
      await api.post(adm(`/discord/routes/${tr.dataset.key}/test`), {}, { signal: ctx.signal });
      return toast.success('Test message sent');
    }
    if (action === 'post') {
      await saveRow(tr, { quiet: true });
      const mode = overview.mode.effective;
      if (mode === 'off') return toast.warn('The mode is Off: nothing would be posted.');
      const again = !!(overview.messages.find(x => x.key === tr.dataset.key) || {}).last_post;
      if (mode === 'live' && !await confirm({ title: 'Post to Discord now?', message: `This posts "${q(tr, 'strong').textContent}" for the latest finished week or subweek${again ? ', even if it has already gone out' : ''}.` })) return;
      return runPost({ message: tr.dataset.key, force: true }, `Posting ${tr.dataset.key}…`);
    }
    if (action === 'post-due') {
      if (overview.mode.effective === 'off') return toast.warn('The mode is Off: nothing would be posted.');
      return runPost({}, 'Posting what is due…');
    }
    if (action === 'bulk') {
      const league = q(el, '#dc-bulk-league').value;
      const channel = q(el, '#dc-bulk-channel').value;
      if (!channel) return toast.warn('Pick a channel to apply.');
      const rows = qa(el, 'tr[data-key]').filter(r => (overview.messages.find(x => x.key === r.dataset.key) || {}).league === league);
      for (const r of rows) {
        q(r, '[data-role="channel"]').value = channel;
        await saveRow(r, { quiet: true });
      }
      toast.success(`${rows.length} ${league} messages now post there`);
      return load();
    }
  }, ctx.signal);

  on(el, 'change', (e) => {
    if (e.target && e.target.name === 'mode') {
      const help = e.target.closest('.form-group').querySelector('small');
      const value = e.target.value || overview.mode.environment;
      if (help) help.textContent = MODE_HELP[value] || '';
    }
  }, ctx.signal);

  await load();
  await loadServers();
}
