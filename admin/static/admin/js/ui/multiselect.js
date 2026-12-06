// ui/multiselect.js — dropdown with a checkbox per option. Nothing ticked = no
// filter (the placeholder shows, e.g. "All levels").
//
//   const ms = multiSelect(containerEl, {
//     options: [{ value: 9, label: 'MLB', group: 'Pro' }, ...],
//     placeholder: 'All levels', searchable: true, signal,
//     onChange(values) {},
//   });
//   ms.get()        -> ['9', '8']   (strings, in option order)
//   ms.set(['9'])   ms.clear()     ms.setOptions(options)   ms.label()
//
// Values that are set before their options exist (e.g. from the URL while the
// org list is still loading) are kept and appear once setOptions supplies them.

import { esc, on } from '../core/html.js';

export function multiSelect(el, { options = [], placeholder = 'Any', searchable = false, signal, onChange, title = '' } = {}) {
  let opts = normalize(options);
  const selected = new Set();
  let filterText = '';

  el.classList.add('ms');
  el.innerHTML = `
    <button type="button" class="ms-btn"${title ? ` title="${esc(title)}"` : ''} aria-haspopup="listbox" aria-expanded="false"></button>
    <div class="ms-panel" hidden>
      ${searchable ? '<input type="search" class="ms-search" placeholder="Filter…" aria-label="Filter options" />' : ''}
      <div class="ms-actions">
        <button type="button" class="btn btn-xs btn-ghost" data-ms="all">Select shown</button>
        <button type="button" class="btn btn-xs btn-ghost" data-ms="none">Clear</button>
      </div>
      <div class="ms-list" role="listbox" aria-multiselectable="true"></div>
    </div>`;
  const btn = el.querySelector('.ms-btn');
  const panel = el.querySelector('.ms-panel');
  const list = el.querySelector('.ms-list');
  const search = el.querySelector('.ms-search');

  function normalize(o) {
    return (o || []).map(x => (typeof x === 'object' ? { value: String(x.value), label: String(x.label ?? x.value), group: x.group || '' }
      : { value: String(x), label: String(x), group: '' }));
  }

  function visible() {
    const t = filterText.trim().toLowerCase();
    return t ? opts.filter(o => o.label.toLowerCase().includes(t) || o.group.toLowerCase().includes(t)) : opts;
  }

  function labelText() {
    const vals = get();
    if (!vals.length) return placeholder;
    const labels = vals.map(v => (opts.find(o => o.value === v) || { label: v }).label);
    return labels.length <= 2 ? labels.join(', ') : `${labels.length} selected`;
  }

  function renderButton() {
    btn.textContent = labelText();
    btn.classList.toggle('ms-active', selected.size > 0);
  }

  function renderList() {
    let lastGroup = null;
    const rows = [];
    for (const o of visible()) {
      if (o.group && o.group !== lastGroup) {
        rows.push(`<div class="ms-group">${esc(o.group)}</div>`);
        lastGroup = o.group;
      }
      rows.push(`<label class="ms-opt"><input type="checkbox" value="${esc(o.value)}"${selected.has(o.value) ? ' checked' : ''} /> ${esc(o.label)}</label>`);
    }
    list.innerHTML = rows.join('') || '<div class="text-muted small">No options.</div>';
  }

  function emit() {
    renderButton();
    if (onChange) onChange(get());
  }

  function open(v) {
    panel.hidden = !v;
    btn.setAttribute('aria-expanded', String(v));
    if (v) {
      renderList();
      if (search) { search.value = filterText; setTimeout(() => search.focus(), 0); }
    }
  }

  on(btn, 'click', () => open(panel.hidden), signal);
  on(list, 'change', (e) => {
    const cb = e.target.closest('input[type="checkbox"]');
    if (!cb) return;
    if (cb.checked) selected.add(cb.value); else selected.delete(cb.value);
    emit();
  }, signal);
  on(panel, 'click', (e) => {
    const a = e.target.closest('[data-ms]');
    if (!a) return;
    if (a.dataset.ms === 'all') visible().forEach(o => selected.add(o.value));
    else selected.clear();
    renderList();
    emit();
  }, signal);
  if (search) on(search, 'input', () => { filterText = search.value; renderList(); }, signal);
  on(document, 'mousedown', (e) => { if (!panel.hidden && !el.contains(e.target)) open(false); }, signal);
  on(el, 'keydown', (e) => { if (e.key === 'Escape' && !panel.hidden) { open(false); btn.focus(); } }, signal);

  function get() {
    const order = new Map(opts.map((o, i) => [o.value, i]));
    return [...selected].sort((a, b) => (order.get(a) ?? 1e9) - (order.get(b) ?? 1e9));
  }

  renderButton();
  return {
    el,
    get,
    label: labelText,
    set(values) {
      selected.clear();
      for (const v of values || []) if (v !== '' && v != null) selected.add(String(v));
      renderButton();
      if (!panel.hidden) renderList();
    },
    clear() { selected.clear(); renderButton(); if (!panel.hidden) renderList(); },
    setOptions(options, { dropMissing = false } = {}) {
      opts = normalize(options);
      if (dropMissing) for (const v of [...selected]) if (!opts.some(o => o.value === v)) selected.delete(v);
      renderButton();
      if (!panel.hidden) renderList();
    },
  };
}
