// core/live.js — shared live-state refreshers (timestamp + admin summary).
//
// Kept out of main.js so feature modules never import main.js: main.js is
// loaded as main.js?v=<sha>, and a plain '../../main.js' import would be a
// second module instance that boots the whole app again.

import { api, v1, adm } from './api.js';
import { store } from './store.js';

export async function refreshTimestamp() {
  try {
    const ts = await api.get(v1('/games/timestamp'), { quiet: true });
    store.set({ ts });
    return ts;
  } catch (e) {
    return null;
  }
}

export async function refreshSummary() {
  try {
    const s = await api.get(adm('/summary'), { quiet: true });
    store.set({ summary: s });
    if (s.timestamp) store.set({ ts: s.timestamp });
    return s;
  } catch (e) {
    return null;
  }
}
