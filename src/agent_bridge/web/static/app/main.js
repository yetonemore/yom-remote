// YOM shared UI v0 (DESIGN-YOM-UI §6 P1): chat list, chat, live replies,
// attachments, appearance. Talks only to the headless API, so the same
// files work direct on a bridge and, later, through YOMG.

import { createApi, directRoute, requestId, setApiHooks, yomgMachines, yomg, ApiError } from './api.js';
import * as look from './yom-themes/kit/appearance.js';
import { renderMarkdown } from './md.js';
import { createStopArm, fillWorkingBubble } from './working-bubble.js';
import * as telemetry from './telemetry.js';

const root = document.documentElement;
const $ = (id) => document.getElementById(id);
// The pinned bundle sits next to this file, so its URL follows the mount:
// direct on a bridge, /m/<id>/… through YOMG, a check harness anywhere else.
const BUNDLE = new URL('./yom-themes/', import.meta.url).href;
// What this tool renders (design §3). A slot value missing here falls back to
// that slot's default and is logged in dev mode. nav / sheet / composer / icons
// are markup in index.html and this file; the rest is the kit's catalogue.css.
const SUPPORTS = {
  nav: ['top-bar', 'bottom-tabs', 'side-rail'],
  header: ['solid', 'translucent', 'large-title', 'minimal'],
  list: ['rows', 'inset-grouped', 'cards', 'dense-table'],
  bubble: ['classic', 'tail', 'flat', 'terminal'],
  button: ['filled', 'tonal', 'outline', 'pill'],
  sheet: ['center', 'bottom', 'side'],
  composer: ['bar', 'floating', 'terminal'],
  status: ['dot', 'ring', 'label'],
  chip: ['soft', 'outline', 'solid'],
  icons: ['glyph', 'outline', 'filled', 'theme'],
};
// Direct on a bridge: same-origin /api/v1. Through YOMG (data-yomg="1"):
// a machine switcher and one base per machine, /m/{id}/api/v1 (YOMG-012).
const YOMG = root.dataset.yomg === '1';
let machineKey = root.dataset.machineId || location.host;
const POLL_MS = 2500;
applyPrefs();

if ('serviceWorker' in navigator && !YOMG) {
  const regWorker = () => {
    navigator.serviceWorker.register('/app/sw.js', { scope: '/app/' }).catch((err) => {
      console.warn('App service worker registration failed:', err);
    });
  };
  if (document.readyState === 'complete') {
    regWorker();
  } else {
    window.addEventListener('load', regWorker);
  }
}

const state = {
  machines: [], // YOMG mode: [{id, name, connected, last_seen, surfaces}]
  machineId: '',
  offline: false, // YOMG says the selected machine is not connected
  machine: null,
  meta: null,
  archived: false,
  convs: [],
  listed: false, // true only after a list request succeeds
  conv: null,
  messages: [], // messages for active chat
  lastId: 0,
  firstId: 0,
  running: false,
  caps: {},
  files: [],
  // Send whose outcome is unknown: {mgen, convId, text, filesKey, crid}.
  // Kept across chat switches; a matching resend reuses crid (review #2).
  pending: null,
  mgen: 0, // bumped on every machine switch (review #1)
  stream: null,
  pollTimer: 0,
  openSeq: 0,
  query: '',
  searchAbort: null,
  searchTimer: 0,
  yomgMeta: null, // YOMG mode: last fetched /yomg/v1/meta payload
  services: [], // YOMG mode: the Gateway's meta.services, last fetched
};

// Features the machine's API advertises in /api/v1/meta (older bridges
// lack some; the UI hides what the machine can't do).
function can(capability) {
  const caps = (state.meta && state.meta.capabilities) || [];
  return caps.includes(capability);
}

// C2: current capability manifest for the active chat/turn (mirrors classic currentCaps).
function currentCaps() {
  const el = document.querySelector('#turn-poll .turn-instrument');
  if (el && el.dataset && el.dataset.caps) {
    try {
      const parsed = JSON.parse(el.dataset.caps);
      if (parsed && typeof parsed === 'object' && Object.keys(parsed).length > 0) return parsed;
    } catch { /* ignore */ }
  }
  if (el && el.getAttribute('data-caps')) {
    try {
      const parsed = JSON.parse(el.getAttribute('data-caps'));
      if (parsed && typeof parsed === 'object' && Object.keys(parsed).length > 0) return parsed;
    } catch { /* ignore */ }
  }
  return state.caps || {};
}

// ---------- stale-result guard (review #1) ----------
// Every async call captures the machine generation, the open-chat sequence
// and the api instance it was started with. A result for a machine or chat
// that is no longer on screen is dropped without touching the DOM.

function snap() {
  return { mgen: state.mgen, seq: state.openSeq, api, convId: state.conv && state.conv.id };
}

function machineStale(t) { return t.mgen !== state.mgen; }

function chatStale(t) { return t.mgen !== state.mgen || t.seq !== state.openSeq; }

// ---------- small helpers ----------

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

// The one place the look is applied: the four controls and the theme together.
// applyAppearance caches what it resolved, which is what boot.js paints before
// the next first frame, and it sets --font-root, which yom-guard clamps — so
// nothing else may write the root font size.
async function applyLook() {
  const resolved = await look.applyAppearance(look.effective(machineKey));
  refreshIcons();
  return resolved;
}

// The icons slot: glyph (the default) shows the real text glyph; outline and
// filled show the kit sprite; theme shows the package's own icons.svg. Every
// <use> therefore has to be repointed whenever the theme or the slot changes.
function refreshIcons() {
  let sprite = `${BUNDLE}kit/icons.svg`;
  if (root.dataset.vIcons === 'theme') {
    const info = look.themeInfo(root.dataset.uiTheme);
    if (info && info.files && info.files['icons.svg'] && info.path) {
      sprite = `${BUNDLE}themes/${info.path.split('/').slice(1).join('/')}/icons.svg`;
    }
  }
  for (const use of document.querySelectorAll('.ico use')) {
    use.setAttribute('href', `${sprite}#${use.dataset.icon}`);
  }
}

function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', 'ico');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.dataset.icon = name;
  svg.append(use);
  return svg;
}

function currentMachineName() {
  if (state.machine && state.machine.name) return state.machine.name;
  if (YOMG && state.machineId) {
    const m = state.machines.find((x) => x.id === state.machineId);
    if (m && m.name) return m.name;
  }
  return '';
}

function activeNotice() {
  const open = (id) => { const d = $(id); return d && d.open; };
  if (open('dlg-snippet-edit')) return 'snippet-edit-notice';
  if (open('dlg-snippets')) return 'snippets-notice';
  if (open('dlg-files')) return 'files-notice';
  if (open('dlg-actions')) return 'actions-notice';
  if (open('dlg-jobs')) return 'jobs-notice';
  if ($('app').dataset.view === 'chat') return 'chat-notice';
  return 'list-notice';
}

const apiHooks = {
  machineName: currentMachineName,
  onRetry(info) { notice(activeNotice(), info.text, { quiet: info.quiet }); },
};
setApiHooks(apiHooks);
let api = createApi(root.dataset.apiBase || '/api/v1', apiHooks);

// AB-D41: Stop lives in the classic working bubble, not the composer.
const stopArm = createStopArm({
  stop: (fence) => {
    if (!state.conv) return Promise.resolve(null);
    return api.stop(state.conv.id, fence);
  },
});

function notice(id, text, opt) {
  const n = $(id);
  n.classList.toggle('notice-quiet', !!(opt && opt.quiet && text));
  n.replaceChildren();
  if (!text) { n.hidden = true; return; }
  n.hidden = false;
  n.append(document.createTextNode(text));
  if (opt && opt.retry) {
    const b = el('button', 'btn', 'Retry');
    b.type = 'button';
    b.addEventListener('click', opt.retry);
    n.append(b);
  }
  // The raw code is not in the page until Details is opened.
  if (opt && opt.detail) {
    const d = el('details', 'notice-detail');
    const s = el('summary', '', 'Details');
    const p = el('p', '');
    d.append(s, p);
    d.addEventListener('toggle', () => { if (d.open) p.textContent = opt.detail; });
    n.append(d);
  }
}

function setRoute(online) {
  const r = $('route');
  r.textContent = online ? (root.dataset.route || directRoute(location.hostname)) : 'Offline';
  r.dataset.state = online ? 'ok' : 'off';
  // Can't start chats on a machine we can't reach (review #7).
  $('btn-new').disabled = !online || state.offline;
}

function retryFrom(where) {
  if (where === 'chat-notice' && state.pending && state.conv) {
    $('composer').requestSubmit();
    return;
  }
  if ($('dlg-files').open) { showDir(files.dir); return; }
  if ($('dlg-actions').open) { loadActions(); return; }
  if ($('dlg-jobs').open) { loadJobs(); return; }
  if ($('dlg-snippets').open) { openSnippets(snip.kind); return; }
  if (state.conv && $('app').dataset.view === 'chat') { openChat(state.conv.id); return; }
  loadMachine();
  loadList();
}

function fail(where, err) {
  if (err && err.name === 'AbortError') return;
  if (!(err instanceof ApiError)) {
    notice(where, 'Something went wrong.');
    return;
  }
  if (err.status === 0) setRoute(false);
  if (err.code === 'machine_offline' || err.code === 'uplink_web_off') {
    state.offline = true;
    $('btn-new').disabled = true;
  }
  notice(where, err.message, {
    detail: err.detail,
    quiet: err.quiet,
    retry: err.retry ? () => retryFrom(where) : null,
  });
}

function when(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const now = new Date();
  if (d.toDateString() === now.toDateString()) {
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
  return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
}

function agentLabel(agentId) {
  const s = (state.machine && state.machine.surfaces || []).find((x) => x.id === agentId);
  return s ? s.label : agentId;
}

function draftKey(convId) { return `yom-draft:${machineKey}:${convId}`; }

// ---------- preferences & layout ----------

function applyPrefs() {
  try {
    const b = localStorage.getItem('bridge-btw');
    document.documentElement.dataset.btw =
      (b === '0' || b === 'false' || b === 'off') ? 'off' : 'on';
    const tb = localStorage.getItem('bridge-toolbar');
    if (tb === 'top' || tb === 'bottom' || tb === 'left' || tb === 'right') {
      document.documentElement.dataset.toolbar = tb;
    } else {
      document.documentElement.dataset.toolbar = 'top';
    }
    const hand = localStorage.getItem('bridge-hand');
    document.documentElement.dataset.hand = (hand === 'left') ? 'left' : 'right';
  } catch {
    document.documentElement.dataset.toolbar = 'top';
    document.documentElement.dataset.hand = 'right';
    document.documentElement.dataset.btw = 'on';
  }
  telemetry.applyPrefs();
}

function isBtwOn() {
  return (document.documentElement.dataset.btw || 'on') !== 'off';
}

function setBtw(on) {
  document.documentElement.dataset.btw = on ? 'on' : 'off';
  try { localStorage.setItem('bridge-btw', on ? '1' : '0'); } catch { /* ignore */ }
}

function setToolbar(pos) {
  if (pos !== 'top' && pos !== 'bottom' && pos !== 'left' && pos !== 'right') pos = 'top';
  document.documentElement.dataset.toolbar = pos;
  try { localStorage.setItem('bridge-toolbar', pos); } catch { /* ignore */ }
}

function setHand(side) {
  side = (side === 'left') ? 'left' : 'right';
  document.documentElement.dataset.hand = side;
  try { localStorage.setItem('bridge-hand', side); } catch { /* ignore */ }
}

const OTHER_BRIDGES_KEY = 'bridge-other-hosts';
function loadOtherHosts() {
  try {
    const raw = localStorage.getItem(OTHER_BRIDGES_KEY);
    const list = raw ? JSON.parse(raw) : [];
    return Array.isArray(list) ? list : [];
  } catch { return []; }
}

function saveOtherHosts(list) {
  try {
    localStorage.setItem(OTHER_BRIDGES_KEY, JSON.stringify(list.slice(0, 20)));
  } catch { /* ignore */ }
}

function safeHostUrl(raw) {
  let url = (raw || '').trim();
  if (!url) return null;
  if (!/^https?:\/\//i.test(url)) url = 'http://' + url;
  try {
    const u = new URL(url);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
    return u.href.replace(/\/$/, '');
  } catch { return null; }
}

function renderOtherHosts() {
  const ul = $('other-hosts-list');
  if (!ul) return;
  ul.replaceChildren();
  const list = loadOtherHosts();
  if (!list.length) {
    const li = el('li', 'hint', 'No other bridges saved on this device.');
    ul.append(li);
    return;
  }
  list.forEach((item, idx) => {
    const safeUrl = safeHostUrl(item && item.url);
    const li = el('li', 'other-bridge-row');
    const a = el('a', 'other-bridge-link', (item && item.label) || (item && item.url) || '');
    if (safeUrl) {
      a.href = safeUrl;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
    }
    const rm = el('button', 'btn btn-chip btn-remove-host', 'Remove');
    rm.type = 'button';
    rm.addEventListener('click', () => {
      const next = loadOtherHosts();
      next.splice(idx, 1);
      saveOtherHosts(next);
      renderOtherHosts();
    });
    li.append(a, rm);
    ul.append(li);
  });
}

function addOtherHost() {
  const labelEl = $('other-host-label');
  const urlEl = $('other-host-url');
  if (!urlEl) return;
  let url = (urlEl.value || '').trim();
  if (!url) return;
  if (!/^https?:\/\//i.test(url)) url = 'http://' + url;
  try {
    const u = new URL(url);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return;
    url = u.href.replace(/\/$/, '');
  } catch { return; }
  const list = loadOtherHosts();
  const label = (labelEl && labelEl.value || '').trim() || url;
  const existing = list.findIndex((x) => x.url === url);
  if (existing >= 0) list[existing] = { label, url };
  else list.push({ label, url });
  saveOtherHosts(list);
  if (labelEl) labelEl.value = '';
  urlEl.value = '';
  renderOtherHosts();
}

// ---------- views ----------

function showView(view) {
  $('app').dataset.view = view;
  if ($('pane-hq')) $('pane-hq').hidden = view !== 'hq';
  if ($('pane-hq-room')) $('pane-hq-room').hidden = view !== 'hq-room';
  if ($('pane-chat')) $('pane-chat').hidden = view === 'hq' || view === 'hq-room';
}

// Hash routes: direct "#c/{conv}"; YOMG "#m/{machine}" and "#m/{machine}/c/{conv}".
function listHref() {
  return YOMG ? `#m/${encodeURIComponent(state.machineId)}` : '';
}

function chatHref(convId) {
  return `${YOMG ? listHref() + '/' : '#'}c/${encodeURIComponent(convId)}`;
}

function goList() {
  if (location.hash.replace(/^#$/, '') === listHref()) closeChat();
  else location.hash = listHref();
}

function decodePart(part) {
  try { return decodeURIComponent(part); } catch { return null; }
}

async function routeFromHash() {
  const hash = location.hash;
  let rest = hash;
  if (YOMG) {
    const m = rest.match(/^#m\/([^/]+)(?:\/(.*))?$/);
    const id = m ? decodePart(m[1]) : '';
    if (id === null) { notice('list-notice', 'That link is broken.'); return; }
    if (id && id !== state.machineId) {
      await selectMachine(id);
      // Another navigation happened while switching: it owns the screen.
      if (location.hash !== hash) return;
    }
    // Unknown or offline machine: stay on the list with its notice (review #7).
    if (id && (id !== state.machineId || state.offline)) { closeChat(); return; }
    rest = m && m[2] ? `#${m[2]}` : '';
  }
  if (rest === '#hq/room' || rest.startsWith('#hq/room')) {
    openHqRoom();
    return;
  }
  if (rest === '#hq' || rest.startsWith('#hq')) {
    openHq();
    return;
  }
  const c = rest.match(/^#c\/(.+)$/);
  const convId = c ? decodePart(c[1]) : null;
  if (c && convId === null) { notice('list-notice', 'That link is broken.'); closeChat(); return; }
  if (c) openChat(convId);
  else closeChat();
}

// ---------- chat list ----------

async function loadList() {
  if (YOMG && !state.machineId) return;
  if (state.query) { runSearch(); return; }
  const t = snap();
  try {
    const { conversations } = await t.api.conversations(state.archived);
    if (machineStale(t)) return;
    setRoute(true);
    notice('list-notice', '');
    state.listed = true;
    state.convs = conversations.slice().sort((a, b) =>
      (b.pinned - a.pinned) || String(b.updated_at).localeCompare(String(a.updated_at)));
    renderList();
  } catch (err) {
    if (!machineStale(t)) fail('list-notice', err);
  }
}

function channelLabel(channel) {
  if (!channel || channel.toLowerCase() === 'web') return '';
  const lower = channel.toLowerCase();
  if (lower === 'telegram') return 'Telegram';
  if (lower === 'apk') return 'APK';
  if (lower === 'yomg') return 'YOMG';
  return channel.charAt(0).toUpperCase() + channel.slice(1);
}

function chatRow(c, snippet) {
  const li = el('li');
  const a = el('a', 'chat-row');
  a.href = chatHref(c.id);
  if (state.conv && state.conv.id === c.id) a.setAttribute('aria-current', 'page');
  const top = el('span', 'row-top');
  const titleSpan = el('span', 'row-title');
  if (c.pinned) {
    const pinBadge = el('span', 'pin-badge');
    pinBadge.title = 'Pinned';
    pinBadge.setAttribute('aria-label', 'Pinned');
    const glyph = el('span', 'pin-glyph');
    glyph.setAttribute('aria-hidden', 'true');
    pinBadge.append(glyph);
    titleSpan.append(pinBadge);
  }
  titleSpan.append(document.createTextNode(c.title || 'Untitled'));
  top.append(titleSpan);
  if (c.updated_at) top.append(el('span', 'row-time', when(c.updated_at)));
  const sub = el('span', 'row-sub');
  if (snippet !== undefined) {
    sub.append(el('span', 'row-snippet', snippet));
  } else {
    sub.append(el('span', 'row-agent', agentLabel(c.agent_id)));
    const ch = channelLabel(c.channel);
    if (ch) {
      sub.append(el('span', 'row-channel', ch));
    }
  }
  a.append(top, sub);
  li.append(a);
  return li;
}

// Search (G9): debounced, cancels the previous request, replaces the list
// while a query is typed.
function onSearchInput() {
  state.query = $('search').value.trim();
  clearTimeout(state.searchTimer);
  if (!state.query) {
    if (state.searchAbort) state.searchAbort.abort();
    loadList();
    return;
  }
  state.searchTimer = setTimeout(runSearch, 250);
}

async function runSearch() {
  const q = state.query;
  if (!q) return;
  if (state.searchAbort) state.searchAbort.abort();
  const ctl = new AbortController();
  state.searchAbort = ctl;
  const t = snap();
  try {
    const { results } = await t.api.search(q, ctl.signal);
    if (q !== state.query || machineStale(t)) return;
    notice('list-notice', '');
    const ul = $('chat-list');
    ul.replaceChildren();
    if (!results.length) ul.append(el('li', 'empty', `No chats match “${q}”.`));
    for (const r of results) ul.append(chatRow(r, r.snippet || ''));
  } catch (err) {
    if (!machineStale(t)) fail('list-notice', err);
  }
}

function renderList() {
  if (state.query) return;
  const ul = $('chat-list');
  ul.replaceChildren();
  if (state.offline) return;
  if (!state.convs.length) {
    // A failed load must not look like an empty machine.
    if (!state.listed) return;
    ul.append(el('li', 'empty', state.archived ? 'No archived chats.' : 'No chats yet.'));
    return;
  }
  for (const c of state.convs) ul.append(chatRow(c));
}

// ---------- chat ----------

// ---------- runtime (G8) and activity (G7) ----------

function shortModel(id) {
  // "claude-opus-5-5" → "opus-5-5"; "grok-4-fast" stays. Display only.
  return String(id || '').replace(/^claude-/, '').replace(/\[.*\]$/, '');
}

async function refreshRuntime(messages) {
  const conv = state.conv;
  if (!conv || !can('conversations.runtime')) return;
  const t = snap();
  let rt;
  try { rt = await t.api.runtime(conv.id); } catch { return; }
  if (chatStale(t)) return;
  $('chat-surface').textContent = agentLabel(conv.agent_id);
  const parts = [];
  if (rt.model) parts.push(shortModel(rt.model));
  const fill = rt.context_fill || {};
  if (fill.fill_pct !== null && fill.fill_pct !== undefined) parts.push(`${fill.fill_pct}% context`);
  else if (fill.over_capacity) parts.push('context n/a');
  $('chat-sub-rest').textContent = parts.length ? ' · ' + parts.join(' · ') : '';
  $('chat-sub').hidden = false;
  telemetry.update({ conv, rt, api: t.api, chatStale: () => chatStale(t), messages });
  const view = rt.turn && rt.turn.turn;
  const rtCaps = (view && view.capabilities) || rt.capabilities;
  if (rtCaps) state.caps = rtCaps;
  if (!state.running) return;
  paintWorking(view || {
    state_label: 'Starting',
    semantic_state: 'starting',
    generation: (rt.turn && rt.turn.generation) || 0,
    elapsed_s: rt.runtime ? rt.runtime.elapsed_s : null,
    quiet_s: rt.runtime ? rt.runtime.quiet_s : null,
    capabilities: state.caps || {},
    events: [],
  });
  updateSend();
}

async function toggleActivity(btn, box, msgId) {
  if (!box.hidden) { box.hidden = true; btn.setAttribute('aria-expanded', 'false'); return; }
  box.hidden = false;
  btn.setAttribute('aria-expanded', 'true');
  box.replaceChildren(el('li', 'empty', 'Loading…'));
  const t = snap();
  try {
    const events = await t.api.events(t.convId, msgId);
    if (chatStale(t)) return;
    box.replaceChildren();
    if (!events.length) box.append(el('li', 'empty', 'No activity recorded.'));
    for (const e of events) {
      const li = el('li');
      li.append(el('span', 'ev-time', when(e.ts)), el('span', 'ev-sum', e.summary || e.kind || ''));
      box.append(li);
    }
  } catch (err) {
    const plain = err instanceof ApiError && err.status === 404
      ? 'No activity recorded.'
      : (err instanceof ApiError ? err.message : 'Something went wrong.');
    box.replaceChildren(el('li', 'empty', plain));
  }
}

function copyFallback(text) {
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.top = '0';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    if (ok) return Promise.resolve();
  } catch { /* ignore */ }
  return Promise.reject(new Error('copy failed'));
}

export function copyText(t) {
  const text = t == null ? '' : String(t);
  if (navigator.clipboard && window.isSecureContext && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(() => copyFallback(text));
  }
  return copyFallback(text);
}

export function announceCopy(ok, btn) {
  const old = btn ? (btn.getAttribute('data-copy-label') || btn.textContent) : '';
  if (btn) btn.setAttribute('data-copy-label', old);
  if (ok) {
    if (btn) {
      btn.textContent = '✓';
      btn.removeAttribute('aria-invalid');
    }
  } else {
    if (btn) {
      btn.textContent = 'Copy failed';
      btn.setAttribute('aria-invalid', 'true');
    }
  }
  if (btn) {
    setTimeout(() => {
      btn.textContent = old;
      btn.removeAttribute('aria-invalid');
    }, 1600);
  }
}

export function copyBubble(btn) {
  const b = btn && btn.closest ? btn.closest('.bubble') : null;
  if (!b) return;
  const raw = b.dataset.rawContent;
  let text = raw;
  if (text === undefined || text === null) {
    const content = b.querySelector('.bubble-content');
    if (content) {
      const clone = content.cloneNode(true);
      clone.querySelectorAll('.code-block-bar, .btn-copy-block').forEach((el) => el.remove());
      text = clone.textContent || '';
    } else {
      text = b.textContent || '';
    }
  }
  const doCopy = (typeof window !== 'undefined' && window.copyText) || copyText;
  doCopy(text).then(() => {
    announceCopy(true, btn);
  }).catch(() => {
    announceCopy(false, btn);
  });
}

function syncEditPrompt() {
  document.querySelectorAll('#msg-list .btn-edit-prompt').forEach((b) => b.remove());
  if (state.running || !state.messages.length) return;
  let lastSys = null;
  let lastUser = null;
  for (let i = state.messages.length - 1; i >= 0; i--) {
    const m = state.messages[i];
    if (!lastSys && m.role === 'system') lastSys = m;
    if (!lastUser && m.role === 'user') lastUser = m;
    if (lastSys && lastUser) break;
  }
  if (!lastSys || !lastUser || lastSys.id <= lastUser.id) return;
  if (lastSys.content !== 'Turn stopped.') return;

  const users = document.querySelectorAll('#msg-list .bubble-user');
  const userBubble = users.length ? users[users.length - 1] : null;
  if (!userBubble || userBubble.querySelector('.btn-edit-prompt')) return;
  const meta = userBubble.querySelector('.bubble-meta') || userBubble;
  const editBtn = el('button', 'btn-copy btn-edit-prompt', '✎');
  editBtn.type = 'button';
  editBtn.title = 'Edit prompt';
  editBtn.setAttribute('aria-label', 'Edit prompt');
  const editText = lastUser.content;
  editBtn.addEventListener('click', () => {
    const ta = $('input');
    if (!ta) return;
    ta.value = editText;
    autosize();
    updateSend();
    ta.focus();
    if (state.conv) {
      try { localStorage.setItem(draftKey(state.conv.id), ta.value); } catch { /* ignore */ }
    }
  });
  meta.append(editBtn);
}

function bubble(m) {
  const role = m.role === 'user' ? 'user' : m.role === 'system' ? 'system' : 'agent';
  const b = el('div', `bubble bubble-${role}`);
  b.dataset.msgId = m.id;
  b.dataset.rawContent = m.content || '';
  const body = el('div', 'bubble-body bubble-content');
  if (role === 'system') body.textContent = m.content;
  else body.append(renderMarkdown(m.content));
  b.append(body);
  wrapChatLinks(b);
  const meta = el('div', 'bubble-meta');
  const t = when(m.created_at);
  if (t) meta.append(el('span', '', t));
  if (role !== 'system') {
    const copyBtn = el('button', 'btn-copy', '⧉');
    copyBtn.type = 'button';
    copyBtn.title = 'Copy message';
    copyBtn.setAttribute('aria-label', 'Copy message');
    copyBtn.addEventListener('click', () => copyBubble(copyBtn));
    meta.append(copyBtn);
  }
  if (role === 'agent' && can('messages.events')) {
    const btn = el('button', 'btn-link btn-activity', 'Activity');
    btn.type = 'button';
    btn.setAttribute('aria-expanded', 'false');
    const box = el('ul', 'activity');
    box.hidden = true;
    btn.addEventListener('click', () => toggleActivity(btn, box, m.id));
    meta.append(btn);
    b.append(meta, box);
  } else if (meta.childNodes.length) {
    b.append(meta);
  }
  return b;
}

function addMessages(msgs, { prepend = false } = {}) {
  const list = $('msg-list');
  const fresh = msgs.filter((m) => !list.querySelector(`[data-msg-id="${m.id}"]`));
  if (!fresh.length) return;
  const nodes = fresh.map(bubble);
  if (prepend) {
    list.prepend(...nodes);
    state.messages = [...fresh, ...state.messages];
  } else {
    list.append(...nodes);
    state.messages = [...state.messages, ...fresh];
  }
  for (const m of fresh) {
    state.lastId = Math.max(state.lastId, m.id);
    state.firstId = state.firstId ? Math.min(state.firstId, m.id) : m.id;
  }
  // The saved reply replaces the streamed preview; never show both (review #9).
  if (!prepend && fresh.some((m) => m.role !== 'user')) {
    state.liveText = '';
    $('live-body').replaceChildren();
  }
  syncEditPrompt();
}

function nearBottom() {
  const box = $('messages');
  return box.scrollHeight - box.scrollTop - box.clientHeight < 80;
}

function scrollBottom() {
  const box = $('messages');
  box.scrollTop = box.scrollHeight;
}

function syncLive() {
  $('live').hidden = !($('live-body').textContent || '').length;
}

function paintWorking(turn) {
  const poll = $('turn-poll');
  const t = turn || {};
  if ((!t.capabilities || !Object.keys(t.capabilities).length) && state.caps && Object.keys(state.caps).length) {
    t.capabilities = state.caps;
  }
  fillWorkingBubble(poll, t, 'ripple');
  stopArm.bind(poll);
  stopArm.rearm();
}

function setRunning(running) {
  const started = running && !state.running;
  state.running = running;
  // AB-D40: the composer has no Stop. Send stays where it is.
  $('btn-stop').hidden = true;
  $('turn-poll').hidden = !running;
  if (started) {
    stopArm.reset();
    paintWorking({
      state_label: 'Starting',
      semantic_state: 'starting',
      generation: 0,
      elapsed_s: 0,
      quiet_s: 0,
      capabilities: state.caps || {},
      events: [],
    });
  }
  syncLive();
  if (!running) {
    $('live-body').replaceChildren();
    stopArm.reset();
    $('turn-poll').replaceChildren();
  }
  updateSend();
  syncEditPrompt();
}

function closeStream() {
  if (state.stream) { state.stream.close(); state.stream = null; }
}

function stopPolling() {
  clearTimeout(state.pollTimer);
  state.pollTimer = 0;
}

function closeChat() {
  stopRoomLiveUpdates();
  closeStream();
  stopPolling();
  state.conv = null;
  state.messages = [];
  state.openSeq++;
  $('chat-title').textContent = 'Select a chat';
  $('chat-surface').textContent = '';
  $('chat-sub-rest').textContent = '';
  $('chat-sub').hidden = true;
  telemetry.clear();
  $('msg-list').replaceChildren();
  $('btn-earlier').hidden = true;
  $('btn-chat-menu').disabled = true;
  $('input').disabled = true;
  $('btn-send').disabled = true;
  setRunning(false);
  notice('chat-notice', '');
  showView('list');
  renderList();
}

async function openChat(id) {
  stopRoomLiveUpdates();
  ++state.openSeq;
  const t = snap();
  closeStream();
  stopPolling();
  telemetry.clear();
  $('chat-sub-rest').textContent = '';
  showView('chat');
  $('msg-list').replaceChildren();
  state.messages = [];
  state.lastId = 0;
  state.firstId = 0;
  state.files = [];
  renderFiles();
  setRunning(false);
  notice('chat-notice', '');
  $('chat-title').textContent = '…';
  try {
    const data = await t.api.conversation(id);
    if (chatStale(t)) return;
    setRoute(true);
    state.conv = data.conversation;
    state.caps = data.capabilities || {};
    $('chat-title').textContent = state.conv.title || 'Untitled';
    $('chat-surface').textContent = agentLabel(state.conv.agent_id);
    $('chat-sub-rest').textContent = '';
    $('chat-sub').hidden = false;
    $('btn-chat-menu').disabled = false;
    $('input').disabled = false;
    let draft = '';
    const yKey = draftKey(id);
    let yVal = null;
    try { yVal = localStorage.getItem(yKey); } catch { /* ignore */ }
    if (yVal !== null) {
      draft = yVal;
    } else {
      const cKey = `bridge-draft-${id}`;
      try {
        const cDraft = localStorage.getItem(cKey);
        if (cDraft) {
          draft = cDraft;
          try { localStorage.setItem(yKey, draft); } catch { /* ignore */ }
        }
      } catch { /* ignore */ }
    }
    $('input').value = draft;
    autosize();
    updateSend();
    addMessages(data.messages);
    $('btn-earlier').hidden = data.messages.length < pageSize();
    scrollBottom();
    renderList();
    if (data.running) follow();
    refreshRuntime(data.messages);
    // Phones hide the list pane: put focus somewhere real (review #10).
    if (matchMedia('(max-width: 899px)').matches) $('messages').focus({ preventScroll: true });
  } catch (err) {
    if (chatStale(t)) return;
    $('chat-title').textContent = 'Chat';
    fail('chat-notice', err);
  }
}

function pageSize() {
  return (state.meta && state.meta.limits && state.meta.limits.page_size) || 50;
}

async function loadEarlier() {
  if (!state.conv || !state.firstId) return;
  const box = $('messages');
  const before = box.scrollHeight - box.scrollTop;
  const t = snap();
  try {
    const page = await t.api.earlier(t.convId, state.firstId, pageSize());
    if (chatStale(t)) return;
    addMessages(page.messages, { prepend: true });
    $('btn-earlier').hidden = !page.has_more;
    box.scrollTop = box.scrollHeight - before;
  } catch (err) {
    if (!chatStale(t)) fail('chat-notice', err);
  }
}

// Live reply: SSE for partial text, polling for the saved messages. The
// poll is the source of truth; the stream only shows text sooner.
function follow() {
  const conv = state.conv;
  if (!conv) return;
  setRunning(true);
  if (!state.stream && 'EventSource' in window) {
    const es = new EventSource(api.streamUrl(conv.id));
    state.stream = es;
    state.liveText = '';
    es.addEventListener('chunk', (e) => {
      if (state.stream !== es) return;
      let part = '';
      try { part = JSON.parse(e.data); } catch { part = e.data; }
      if (!part) return;
      const stick = nearBottom();
      state.liveText += part;
      $('live-body').textContent = state.liveText;
      syncLive();
      if (stick) scrollBottom();
    });
    es.addEventListener('done', () => { if (state.stream === es) { closeStream(); poll(); } });
    es.onerror = () => closeStream();
  }
  schedulePoll();
}

function schedulePoll() {
  stopPolling();
  state.pollTimer = setTimeout(poll, POLL_MS);
}

async function poll() {
  const conv = state.conv;
  if (!conv) return;
  const t = snap();
  try {
    const data = await t.api.poll(conv.id, state.lastId);
    if (chatStale(t)) return;
    setRoute(true);
    const stick = nearBottom();
    addMessages(data.messages);
    if (data.messages.length && stick) scrollBottom();
    // Fell behind by more than a page: keep paging forward (review #3).
    if (data.has_more) { poll(); return; }
    if (data.running) {
      if (data.turn && data.turn.capabilities) state.caps = data.turn.capabilities;
      setRunning(true);
      if (data.turn) paintWorking(data.turn);
      refreshRuntime();
      schedulePoll();
    } else {
      if (data.capabilities) state.caps = data.capabilities;
      closeStream();
      setRunning(false);
      stopPolling();
      loadList();
      refreshRuntime();
    }
  } catch (err) {
    if (chatStale(t)) return;
    fail('chat-notice', err);
    schedulePoll();
  }
}

// ---------- composer ----------

function autosize() {
  const t = $('input');
  t.style.height = 'auto';
  t.style.height = Math.min(t.scrollHeight, window.innerHeight * 0.4) + 'px';
}

function updateSend() {
  const has = $('input').value.trim() || state.files.length;
  const running = !!state.running;
  const btwOn = isBtwOn();
  const caps = currentCaps();
  const canBtw = !!caps.can_btw;
  const btwAllowed = running && btwOn && canBtw;
  if (running && !btwAllowed) {
    $('btn-send').disabled = true;
    $('btn-send').title = !canBtw
      ? 'Turn running (session cannot queue)'
      : 'Turn running (BTW queue disabled)';
    $('btn-send').setAttribute('aria-label', 'Turn running');
    return;
  }
  $('btn-send').disabled = !state.conv || !has;
  if (running && btwAllowed) {
    $('btn-send').title = 'Queue message (BTW)';
    $('btn-send').setAttribute('aria-label', 'Queue message (BTW)');
  } else {
    $('btn-send').title = 'Send';
    $('btn-send').setAttribute('aria-label', 'Send');
  }
}

function renderFiles() {
  const box = $('attach-list');
  box.replaceChildren();
  state.files.forEach((f, i) => {
    const chip = el('span', 'attach-chip');
    chip.append(el('span', 'attach-name', f.name));
    const x = el('button', 'btn btn-icon btn-x', '×');
    x.type = 'button';
    x.setAttribute('aria-label', `Remove ${f.name}`);
    x.addEventListener('click', () => { state.files.splice(i, 1); renderFiles(); updateSend(); });
    chip.append(x);
    box.append(chip);
  });
}

function addFiles(list) {
  const limits = (state.meta && state.meta.limits) || {};
  const maxCount = limits.attach_count || 5;
  const maxBytes = limits.attach_bytes || 16 * 1024 * 1024;
  const exts = limits.attach_exts || null; // older bridges: let the server decide
  for (const f of list) {
    const dot = f.name.lastIndexOf('.');
    const ext = dot >= 0 ? f.name.slice(dot).toLowerCase() : '';
    if (exts && !exts.includes(ext)) {
      notice('chat-notice', `${f.name}: this machine accepts ${exts.join(' ')}`);
      continue;
    }
    if (state.files.length >= maxCount) {
      notice('chat-notice', `Up to ${maxCount} files per message.`);
      break;
    }
    if (f.size > maxBytes) {
      notice('chat-notice', `${f.name} is over ${Math.round(maxBytes / 1048576)} MB.`);
      continue;
    }
    state.files.push(f);
  }
  renderFiles();
  updateSend();
}

function filesKey(list) {
  return list.map((f) => `${f.name}:${f.size}:${f.lastModified}`).join('|');
}

async function send(ev) {
  ev.preventDefault();
  const conv = state.conv;
  const input = $('input');
  const text = input.value.trim();
  if (!conv || (!text && !state.files.length)) return;
  const running = !!state.running;
  const btwOn = isBtwOn();
  const caps = currentCaps();
  const canBtw = !!caps.can_btw;
  if (running && (!btwOn || !canBtw)) return;
  const isBtw = running && btwOn && canBtw;
  const t = snap();
  const fk = filesKey(state.files);
  const draft = draftKey(conv.id);
  // Retrying an unknown outcome with the same message reuses its id, so the
  // bridge returns the first result instead of starting a second turn. The
  // pending send survives chat switches (review #2).
  const p = state.pending;
  const same = p && p.mgen === t.mgen && p.convId === conv.id && p.text === text && p.filesKey === fk;
  const crid = same ? p.crid : requestId();
  state.pending = { mgen: t.mgen, convId: conv.id, text, filesKey: fk, crid };
  $('btn-send').disabled = true;
  notice('chat-notice', '');
  try {
    const res = await t.api.send(conv.id, text, state.files, crid, isBtw);
    if (state.pending && state.pending.crid === crid) state.pending = null;
    try { localStorage.removeItem(draft); } catch { /* ignore */ }
    try { localStorage.removeItem(`bridge-draft-${conv.id}`); } catch { /* ignore */ }
    if (chatStale(t)) return;
    input.value = '';
    state.files = [];
    renderFiles();
    autosize();
    if (res && res.message) addMessages([res.message]);
    scrollBottom();
    follow();
  } catch (err) {
    if (chatStale(t)) return;
    const raw = err instanceof ApiError && err.body && typeof err.body.error === 'string' ? err.body.error : '';
    if (err instanceof ApiError && err.status === 409 && /client_request_id/.test(raw)) {
      // The first try may already be stored with the earlier attachments:
      // show the chat as it is instead of guessing (review #2).
      state.pending = null;
      notice('chat-notice', 'Your earlier try of this message may already have arrived. Check the chat before sending again.');
      poll();
      return;
    }
    // 429 is "wait", not a rejected message: keep the id so Retry sends once.
    if (err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 429) {
      state.pending = null;
    }
    fail('chat-notice', err);
  } finally {
    if (!chatStale(t)) updateSend();
  }
}

async function stop() {
  if (!state.conv) return;
  const t = snap();
  try {
    await t.api.stop(t.convId);
    if (!chatStale(t)) poll();
  } catch (err) {
    if (!chatStale(t)) fail('chat-notice', err);
  }
}

// ---------- snippets (G12): templates replace the draft, bits insert at the cursor ----------

const snip = { kind: 'templates', data: { templates: [], bits: [] }, editing: null };

function onPlusClose() {
  const v = $('dlg-plus').returnValue;
  if (v === 'files') $('files-input').click();
  if (v === 'templates' || v === 'bits') openSnippets(v);
}

async function openSnippets(kind) {
  snip.kind = kind;
  $('snippets-title').textContent = kind === 'templates' ? 'Templates' : 'Prompt bits';
  $('snippets-hint').textContent = kind === 'templates'
    ? 'Tap one to replace your message with it.'
    : 'Tap one to insert it where the cursor is.';
  notice('snippets-notice', '');
  $('snippet-list').replaceChildren(el('li', 'empty', 'Loading…'));
  if (!$('dlg-snippets').open) $('dlg-snippets').showModal();
  try {
    snip.data = await api.snippets();
    renderSnippets();
  } catch (err) {
    $('snippet-list').replaceChildren();
    fail('snippets-notice', err);
  }
}

function renderSnippets() {
  const ul = $('snippet-list');
  ul.replaceChildren();
  const rows = snip.data[snip.kind] || [];
  if (!rows.length) {
    ul.append(el('li', 'empty', snip.kind === 'templates' ? 'No templates yet.' : 'No prompt bits yet.'));
    return;
  }
  for (const s of rows) {
    const li = el('li', 'snippet-row');
    const use = el('button', 'snippet-use');
    use.type = 'button';
    use.append(el('span', 'snippet-name', s.name || 'Untitled'), el('span', 'snippet-text', s.text || ''));
    use.addEventListener('click', () => insertSnippet(s));
    const ed = el('button', 'btn btn-icon', '✎');
    ed.type = 'button';
    ed.setAttribute('aria-label', `Edit ${s.name || 'snippet'}`);
    ed.addEventListener('click', () => editSnippet(s));
    li.append(use, ed);
    ul.append(li);
  }
}

function insertSnippet(s) {
  const t = $('input');
  const text = s.text || '';
  if (snip.kind === 'templates') {
    t.value = text;
    t.setSelectionRange(text.length, text.length);
  } else {
    const start = t.selectionStart ?? t.value.length;
    const end = t.selectionEnd ?? t.value.length;
    const before = t.value.slice(0, start);
    const sep = before && !/\s$/.test(before) ? ' ' : '';
    t.value = before + sep + text + t.value.slice(end);
    const at = (before + sep + text).length;
    t.setSelectionRange(at, at);
  }
  $('dlg-snippets').close();
  t.dispatchEvent(new Event('input'));
  t.focus();
}

function editSnippet(s) {
  snip.editing = s || null;
  const f = $('snippet-edit-form');
  const what = snip.kind === 'templates' ? 'template' : 'prompt bit';
  $('snippet-edit-title').textContent = s ? `Edit ${what}` : `New ${what}`;
  f.name.value = s ? s.name || '' : '';
  f.text.value = s ? s.text || '' : ($('input').value || '');
  $('btn-snippet-delete').hidden = !s;
  notice('snippet-edit-notice', '');
  $('dlg-snippet-edit').showModal();
}

async function saveSnippet() {
  const t = snap();
  const f = $('snippet-edit-form');
  const name = f.name.value.trim();
  const text = f.text.value;
  if (!name || !text.trim()) {
    notice('snippet-edit-notice', 'Name and text are both needed.');
    return;
  }
  try {
    const s = snip.editing;
    if (s) await t.api.editSnippet(snip.kind, s.id, name, text, s.rev);
    else await t.api.addSnippet(snip.kind, name, text);
    if (machineStale(t)) return;
    $('dlg-snippet-edit').close();
    await openSnippets(snip.kind);
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) {
      notice('snippet-edit-notice', 'Changed elsewhere since you opened it. Close and open it again to see the newer version.');
      return;
    }
    fail('snippet-edit-notice', err);
  }
}

async function deleteSnippet() {
  const s = snip.editing;
  if (!s || !confirm(`Delete “${s.name || 'this snippet'}”?`)) return;
  try {
    await api.deleteSnippet(snip.kind, s.id);
    $('dlg-snippet-edit').close();
    await openSnippets(snip.kind);
  } catch (err) {
    fail('snippet-edit-notice', err);
  }
}

// ---------- files (read-only browser over the allowlisted workspaces) ----------

const files = { roots: [], root: 0, dir: '', file: '' };

function joinPath(dir, name) { return dir ? `${dir}/${name}` : name; }

function parentPath(p) { const i = p.lastIndexOf('/'); return i < 0 ? '' : p.slice(0, i); }

async function openFiles() {
  notice('files-notice', '');
  const t = snap();
  try {
    files.roots = await t.api.fileRoots();
  } catch (err) {
    fail('files-notice', err);
  }
  if (machineStale(t)) return;
  const sel = $('files-root');
  sel.replaceChildren(...files.roots.map((r) => {
    const o = el('option', '', r.name);
    o.value = r.idx;
    o.title = r.path;
    return o;
  }));
  if (!$('dlg-files').open) $('dlg-files').showModal();
  if (!files.roots.length) {
    $('files-list').replaceChildren(el('li', 'empty', 'No workspaces are shared on this machine.'));
    return;
  }
  if (!files.roots.some((r) => r.idx === files.root)) { files.root = files.roots[0].idx; files.dir = ''; }
  sel.value = files.root;
  await showDir(files.dir);
}

async function showDir(dir) {
  files.dir = dir;
  files.file = '';
  $('files-view').hidden = true;
  $('files-list').hidden = false;
  $('btn-files-mention').hidden = true;
  $('files-path').textContent = '/' + dir;
  $('btn-files-up').disabled = !dir;
  notice('files-notice', '');
  const ul = $('files-list');
  ul.replaceChildren(el('li', 'empty', 'Loading…'));
  const t = snap();
  try {
    const entries = await t.api.fileList(files.root, dir);
    if (machineStale(t) || files.dir !== dir) return;
    entries.sort((a, b) => (b.is_dir - a.is_dir) || a.name.localeCompare(b.name));
    ul.replaceChildren();
    if (!entries.length) ul.append(el('li', 'empty', 'Empty folder.'));
    for (const e of entries) {
      const li = el('li');
      const b = el('button', 'file-row');
      b.type = 'button';
      const glyph = el('span', 'file-icon');
      glyph.append(el('span', 'nav-glyph-text', e.is_dir ? '▸' : '·'));
      b.append(icon(e.is_dir ? 'folder' : 'file'), glyph, el('span', 'file-name', e.name));
      if (!e.is_dir && e.size !== undefined) b.append(el('span', 'file-size', fmtSize(e.size)));
      b.addEventListener('click', () => (e.is_dir ? showDir(joinPath(dir, e.name)) : showFile(joinPath(dir, e.name))));
      li.append(b);
      ul.append(li);
    }
    refreshIcons();
  } catch (err) {
    if (machineStale(t)) return;
    ul.replaceChildren();
    fail('files-notice', err);
  }
}

function fmtSize(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${Math.round(n / 1024)} KB`;
  return `${(n / 1048576).toFixed(1)} MB`;
}

async function showFile(path) {
  notice('files-notice', '');
  const t = snap();
  const rootIdx = files.root;
  try {
    const { content } = await t.api.fileRead(rootIdx, path);
    if (machineStale(t) || files.root !== rootIdx) return;
    files.file = path;
    $('files-content').textContent = content;
    $('files-path').textContent = '/' + path;
    $('files-list').hidden = true;
    $('files-view').hidden = false;
    $('btn-files-up').disabled = false;
    $('btn-files-mention').hidden = !state.conv;
  } catch (err) {
    fail('files-notice', err);
  }
}

function filesUp() {
  if (files.file) showDir(files.dir);
  else if (files.dir) showDir(parentPath(files.dir));
}

function mentionFile() {
  const root = files.roots.find((r) => r.idx === files.root);
  if (!root || !files.file) return;
  const full = `${root.path.replace(/\/$/, '')}/${files.file}`;
  const t = $('input');
  t.value = t.value ? `${t.value.replace(/\s*$/, '')} ${full}` : full;
  t.dispatchEvent(new Event('input'));
  $('dlg-files').close();
  t.focus();
}

// ---------- machine actions (operator-defined in config.yaml, AB-D28a) ----------
// Each run needs the single-use confirm token from the latest list, so the
// list is re-read after every run.

async function openActions() {
  $('actions-machine').textContent = (state.machine && state.machine.name) || 'this machine';
  $('action-result').hidden = true;
  notice('actions-notice', '');
  if (!$('dlg-actions').open) $('dlg-actions').showModal();
  await loadActions();
}

// A run whose answer was lost keeps its client_request_id so a retry can
// only replay it, never start it again (review #4). action id → crid.
const actionRetry = {};

async function loadActions() {
  const ul = $('action-list');
  ul.replaceChildren(el('li', 'empty', 'Loading…'));
  const t = snap();
  try {
    const actions = await t.api.actions();
    if (machineStale(t)) return;
    ul.replaceChildren();
    if (!actions.length) ul.append(el('li', 'empty', 'No actions are set up on this machine.'));
    for (const a of actions) {
      const li = el('li', 'action-row');
      const info = el('div', 'action-info');
      info.append(el('span', 'action-label', a.label));
      if (a.description) info.append(el('span', 'action-desc', a.description));
      const run = el('button', 'btn', 'Run');
      run.type = 'button';
      run.addEventListener('click', () => runAction(a, run));
      li.append(info, run);
      ul.append(li);
    }
  } catch (err) {
    if (machineStale(t)) return;
    ul.replaceChildren();
    fail('actions-notice', err);
  }
}

async function runAction(a, btn) {
  let question = a.confirm || `Run ${a.label}?`;
  if (a.busy_turns) question += `\n\n${a.busy_turns} agent turn(s) are running right now.`;
  if (!confirm(question)) return;
  // Every Run button waits for the fresh list (a used token never works twice).
  for (const b of $('action-list').querySelectorAll('button')) b.disabled = true;
  notice('actions-notice', '');
  const t = snap();
  const crid = actionRetry[a.id] || requestId();
  actionRetry[a.id] = crid;
  let unknown = false;
  try {
    const r = await t.api.runAction(a.id, a.confirm_token, crid);
    delete actionRetry[a.id];
    if (machineStale(t)) return;
    $('action-result').hidden = false;
    $('action-result-head').textContent = `${a.label}: ${r.ok ? 'done' : 'failed'}`
      + ` (exit ${r.exit_code}, ${r.duration_s}s)`;
    $('action-result-head').className = r.ok ? 'ok' : 'bad';
    $('action-output').textContent = r.output || '';
  } catch (err) {
    if (machineStale(t)) return;
    if (err instanceof ApiError && err.status === 0) {
      unknown = true;
      notice('actions-notice', `No answer from the machine. “${a.label}” may have run (a restart looks exactly like this). Close this sheet and check before running it again.`);
    } else {
      delete actionRetry[a.id];
      fail('actions-notice', err);
    }
  } finally {
    if (!machineStale(t) && !unknown) loadActions();
  }
}

// ---------- long jobs (detached background tasks from config, fixed templates) ----------

let _jobsPollTimer = 0;
let _currentJobDetailId = null;
const _jobStatusSnap = {};

async function openJobs() {
  $('job-result').hidden = true;
  notice('jobs-notice', '');
  closeJobDetail();
  if (!$('dlg-jobs').open) $('dlg-jobs').showModal();
  await loadJobs();
  if (_jobsPollTimer) clearInterval(_jobsPollTimer);
  _jobsPollTimer = setInterval(() => {
    if (!$('dlg-jobs').open) {
      onJobsClosed();
      return;
    }
    if (_currentJobDetailId) {
      refreshJobDetail(_currentJobDetailId);
    } else {
      refreshJobsList();
    }
  }, 3000);
}

function onJobsClosed() {
  if (_jobsPollTimer) {
    clearInterval(_jobsPollTimer);
    _jobsPollTimer = 0;
  }
  _currentJobDetailId = null;
}

async function loadJobs() {
  const t = snap();
  await Promise.all([loadJobTemplates(t), refreshJobsList(t)]);
}

async function loadJobTemplates(t = snap()) {
  const ul = $('jobs-templates-list');
  ul.replaceChildren(el('li', 'empty', 'Loading templates…'));
  try {
    const templates = await t.api.jobTemplates();
    if (machineStale(t)) return;
    ul.replaceChildren();
    if (!templates || !templates.length) {
      ul.append(el('li', 'empty', 'No job templates are set up on this machine.'));
      return;
    }
    for (const item of templates) {
      const li = el('li', 'action-row');
      li.dataset.templateId = item.id;
      const info = el('div', 'action-info');
      info.append(el('span', 'action-label', item.label));
      if (item.description) info.append(el('span', 'action-desc', item.description));

      const startBtn = el('button', 'btn btn-job-start', 'Start');
      startBtn.id = `job-start-${item.id}`;
      startBtn.type = 'button';

      const confirmRow = el('div', 'confirm-row');
      confirmRow.id = `job-confirm-${item.id}`;
      confirmRow.hidden = true;

      const confirmText = el('span', 'confirm-text', `Start “${item.label}” as a background job?`);
      const confirmActions = el('div', 'confirm-actions');

      const yesBtn = el('button', 'btn btn-primary btn-confirm-start', 'Yes, start');
      yesBtn.id = `job-confirm-start-${item.id}`;
      yesBtn.type = 'button';

      const cancelBtn = el('button', 'btn btn-cancel btn-confirm-cancel', 'Cancel');
      cancelBtn.id = `job-confirm-cancel-${item.id}`;
      cancelBtn.type = 'button';

      startBtn.addEventListener('click', () => {
        startBtn.hidden = true;
        confirmRow.hidden = false;
      });

      cancelBtn.addEventListener('click', () => {
        confirmRow.hidden = true;
        startBtn.hidden = false;
      });

      yesBtn.addEventListener('click', () => {
        confirmRow.hidden = true;
        startBtn.hidden = false;
        startJob(item.id, item.label);
      });

      confirmActions.append(yesBtn, cancelBtn);
      confirmRow.append(confirmText, confirmActions);

      li.append(info, startBtn, confirmRow);
      ul.append(li);
    }
  } catch (err) {
    if (machineStale(t)) return;
    ul.replaceChildren();
    fail('jobs-notice', err);
  }
}

function _jobResult(msg, ok) {
  const elResult = $('job-result');
  if (!elResult) return;
  elResult.hidden = false;
  elResult.textContent = msg;
  elResult.className = 'action-result ' + (ok ? 'action-ok' : 'action-err');
}

async function startJob(templateId, label) {
  _jobResult('Starting…', true);
  notice('jobs-notice', '');
  const t = snap();
  try {
    const data = await t.api.startJob(templateId);
    if (machineStale(t)) return;
    _jobResult(`✓ Started ${data.title || data.id}`, true);
    await refreshJobsList(t);
  } catch (err) {
    if (machineStale(t)) return;
    _jobResult('✗ Could not start that.', false);
    fail('jobs-notice', err);
  }
}

async function cancelJob(jobId) {
  const t = snap();
  try {
    await t.api.cancelJob(jobId);
    if (machineStale(t)) return;
    _jobResult(`Stopped ${jobId.slice(0, 8)}…`, true);
    if (_currentJobDetailId === jobId) {
      await refreshJobDetail(jobId);
    }
    await refreshJobsList(t);
  } catch (err) {
    if (machineStale(t)) return;
    _jobResult('✗ Could not stop that.', false);
    fail('jobs-notice', err);
  }
}

function _statusLabel(s) {
  if (s === 'running') return 'Running';
  if (s === 'queued') return 'Queued';
  if (s === 'succeeded') return 'Done';
  if (s === 'failed') return 'Failed';
  if (s === 'cancelled') return 'Stopped';
  if (s === 'stalled') return 'Stalled';
  return s || '?';
}

function _statusClass(s) {
  if (s === 'running' || s === 'queued') return 'job-st-run';
  if (s === 'succeeded') return 'job-st-ok';
  if (s === 'failed' || s === 'stalled') return 'job-st-err';
  return 'job-st-dim';
}

function _announceJobTransitions(jobs) {
  if (!jobs) return;
  jobs.forEach((j) => {
    const prev = _jobStatusSnap[j.id];
    const cur = j.status;
    if (prev && prev !== cur) {
      if (cur === 'succeeded') {
        _jobResult(
          `✓ ${j.title || j.id} finished${j.progress ? ' — ' + j.progress.slice(0, 120) : ''}`,
          true
        );
      } else if (cur === 'failed' || cur === 'stalled') {
        _jobResult(
          `✗ ${j.title || j.id} ${cur}${j.error ? ' — ' + j.error.slice(0, 160) : ''}`,
          false
        );
      } else if (cur === 'cancelled') {
        _jobResult(`Stopped ${j.title || j.id}`, true);
      }
    }
    _jobStatusSnap[j.id] = cur;
  });
}

async function refreshJobsList(t = snap()) {
  const ul = $('jobs-list');
  try {
    const jobs = await t.api.jobs(15);
    if (machineStale(t)) return;
    _announceJobTransitions(jobs);
    ul.replaceChildren();
    if (!jobs || !jobs.length) {
      ul.append(el('li', 'empty jobs-empty', 'No jobs yet.'));
      return;
    }
    for (const j of jobs) {
      const li = el('li', 'job-row');
      li.dataset.jobId = j.id;

      const info = el('div', 'action-info');

      const titleBtn = el('button', 'btn-job-title', j.title || j.id);
      titleBtn.type = 'button';
      titleBtn.addEventListener('click', () => openJob(j.id));

      const statusLine = el('span', 'job-status-line');
      const badge = el('span', `job-badge ${_statusClass(j.status)}`, _statusLabel(j.status));
      statusLine.append(badge);

      if (j.progress) {
        const desc = el('span', 'action-desc', j.progress.slice(0, 100));
        statusLine.append(desc);
      }

      info.append(titleBtn, statusLine);

      if (j.error && (j.status === 'failed' || j.status === 'stalled')) {
        const errSpan = el('span', 'job-error', j.error.slice(0, 200));
        info.append(errSpan);
      }

      const actionsWrap = el('div', 'job-actions');

      const openBtn = el('button', 'btn btn-job-open', 'Open');
      openBtn.type = 'button';
      openBtn.dataset.jobOpen = j.id;
      openBtn.addEventListener('click', () => openJob(j.id));
      actionsWrap.append(openBtn);

      if (j.status === 'queued' || j.status === 'running') {
        const stopBtn = el('button', 'btn btn-danger btn-job-stop', 'Stop');
        stopBtn.type = 'button';
        stopBtn.dataset.jobStop = j.id;
        stopBtn.addEventListener('click', () => cancelJob(j.id));
        actionsWrap.append(stopBtn);
      }

      li.append(info, actionsWrap);
      ul.append(li);
    }
  } catch (err) {
    if (machineStale(t)) return;
    fail('jobs-notice', err);
  }
}

async function openJob(jobId) {
  _currentJobDetailId = jobId;
  $('jobs-main-view').hidden = true;
  $('job-detail').hidden = false;
  $('job-detail-title').textContent = 'Job details';
  const body = $('job-detail-body');
  body.replaceChildren(el('div', 'empty', 'Loading job details…'));
  await refreshJobDetail(jobId);
}

function closeJobDetail() {
  _currentJobDetailId = null;
  $('job-detail').hidden = true;
  $('jobs-main-view').hidden = false;
}

async function refreshJobDetail(jobId) {
  const t = snap();
  const body = $('job-detail-body');
  try {
    const j = await t.api.job(jobId);
    if (machineStale(t)) return;
    if (_currentJobDetailId !== jobId) return;

    $('job-detail-title').textContent = j.title || `Job ${j.id.slice(0, 8)}`;
    body.replaceChildren();

    const dl = el('dl', 'job-detail-fields');

    const addField = (dtText, ddText) => {
      dl.append(el('dt', '', dtText));
      dl.append(el('dd', '', ddText || '—'));
    };

    addField('ID', j.id);
    if (j.template_id) addField('Template', j.template_id);
    if (j.agent_id) addField('Agent', j.agent_id);

    dl.append(el('dt', '', 'Status'));
    const ddStatus = el('dd', '');
    const badge = el('span', `job-badge ${_statusClass(j.status)}`, _statusLabel(j.status));
    ddStatus.append(badge);
    if (j.running) {
      ddStatus.append(el('span', 'job-running-indicator', ' (process active)'));
    }
    dl.append(ddStatus);

    if (j.progress) addField('Progress', j.progress);
    if (j.error) {
      dl.append(el('dt', '', 'Error'));
      const ddErr = el('dd', 'job-error');
      ddErr.textContent = j.error;
      dl.append(ddErr);
    }
    if (j.created_at) addField('Created', j.created_at);
    if (j.updated_at) addField('Updated', j.updated_at);
    if (j.heartbeat_at) addField('Heartbeat', j.heartbeat_at);
    if (j.conversation_id) addField('Conversation', j.conversation_id);

    body.append(dl);

    if (j.status === 'queued' || j.status === 'running') {
      const stopWrap = el('div', 'job-detail-actions');
      const stopBtn = el('button', 'btn btn-danger btn-job-stop', 'Stop job');
      stopBtn.type = 'button';
      stopBtn.dataset.jobStop = j.id;
      stopBtn.addEventListener('click', () => cancelJob(j.id));
      stopWrap.append(stopBtn);
      body.append(stopWrap);
    }
  } catch (err) {
    if (machineStale(t)) return;
    body.replaceChildren();
    fail('jobs-notice', err);
  }
}

// ---------- dialogs ----------

// External CLI sessions (G10): continue one in a bridge chat.
async function loadSessions() {
  const box = $('sessions-box');
  const agent = $('new-form').querySelector('input[name=agent]:checked');
  if (!agent || !can('agents.sessions')) { box.hidden = true; return; }
  const ul = $('session-list');
  ul.replaceChildren();
  let sessions = [];
  const t = snap();
  try { ({ sessions } = await t.api.sessions(agent.value)); } catch { box.hidden = true; return; }
  if (machineStale(t) || !agent.checked) return;
  box.hidden = !sessions.length;
  for (const s of sessions) {
    const b = el('button', 'session-row');
    b.type = 'button';
    b.append(el('span', 'session-preview', s.preview || s.session_id));
    const bits = [];
    if (s.turns) bits.push(`${s.turns} turns`);
    if (s.updated_at) bits.push(when(s.updated_at));
    if (s.attached_conv_id) bits.push('already a chat here');
    else if (s.active_recently) bits.push('may be open in a terminal');
    b.append(el('span', 'session-meta', bits.join(' · ')));
    b.addEventListener('click', () => resumeSession(agent.value, s));
    const li = el('li');
    li.append(b);
    ul.append(li);
  }
}

async function resumeSession(agent, s) {
  const t = snap();
  try {
    let id = s.attached_conv_id;
    if (!id) {
      const conv = await t.api.resume(agent, s.session_id, $('new-form').title.value.trim());
      id = conv.id;
    }
    if (machineStale(t)) return;
    $('dlg-new').close('cancel');
    await loadList();
    location.hash = chatHref(id);
  } catch (err) {
    $('dlg-new').close('cancel');
    fail('list-notice', err);
  }
}

function openNew() {
  const box = $('agent-list');
  box.replaceChildren();
  const surfaces = (state.machine && state.machine.surfaces) || [];
  surfaces.forEach((s, i) => {
    const lab = el('label', 'agent-opt');
    const r = el('input');
    r.type = 'radio';
    r.name = 'agent';
    r.value = s.id;
    r.checked = i === 0;
    lab.append(r, el('span', '', s.label));
    if (!s.live) {
      const off = el('span', 'agent-off');
      const glyph = el('span', 'agent-off-glyph');
      glyph.setAttribute('aria-hidden', 'true');
      off.append(glyph, document.createTextNode('unavailable'));
      lab.append(off);
    }
    box.append(lab);
  });
  if (!surfaces.length) box.append(el('p', 'hint', 'No agents on this machine.'));
  $('new-form').reset();
  if (box.querySelector('input')) box.querySelector('input').checked = true;
  const cwdSel = $('new-cwd');
  if (cwdSel) {
    const defOpt = el('option', '', 'Default folder');
    defOpt.value = '';
    cwdSel.replaceChildren(defOpt);
    cwdSel.value = '';
    const t = snap();
    t.api.fileRoots().then((roots) => {
      if (!machineStale(t) && Array.isArray(roots)) {
        for (const r of roots) {
          const opt = el('option', '', r.name || r.path);
          opt.value = r.path;
          cwdSel.append(opt);
        }
      }
    }).catch(() => {});
  }
  $('dlg-new').showModal();
  loadSessions();
}

async function onNewClose() {
  const dlg = $('dlg-new');
  if (dlg.returnValue !== 'ok') return;
  const form = $('new-form');
  const agent = form.querySelector('input[name=agent]:checked');
  if (!agent) return;
  const cwd = form.cwd ? form.cwd.value.trim() : '';
  const t = snap();
  try {
    const conv = await t.api.create(agent.value, form.title.value.trim(), cwd);
    if (machineStale(t)) return;
    await loadList();
    location.hash = chatHref(conv.id);
  } catch (err) {
    fail('list-notice', err);
  }
}

function openChatMenu() {
  if (!state.conv) return;
  const f = $('chat-form');
  f.title.value = state.conv.title || '';
  $('chat-menu-title').textContent = state.conv.title || 'Chat';
  $('btn-pin').textContent = state.conv.pinned ? 'Unpin' : 'Pin';
  $('btn-archive').textContent = state.conv.archived ? 'Unarchive' : 'Archive';
  $('btn-export').hidden = !can('conversations.export');
  $('dlg-chat').showModal();
}

async function onChatClose() {
  const action = $('dlg-chat').returnValue;
  const conv = state.conv;
  if (!conv || !action || action === 'cancel') return;
  const t = snap();
  try {
    if (action === 'delete') {
      if (!confirm('Delete this chat? This cannot be undone.')) return;
      await t.api.remove(conv.id);
      if (chatStale(t)) return;
      goList();
      await loadList();
      return;
    }
    if (action === 'export') {
      // Same-origin download; the bridge sets Content-Disposition.
      const a = el('a');
      a.href = api.exportUrl(conv.id, 'md');
      a.download = '';
      document.body.append(a);
      a.click();
      a.remove();
      return;
    }
    let updated;
    if (action === 'rename') updated = await t.api.manage(conv.id, 'rename', { title: $('chat-form').title.value });
    if (action === 'pin') updated = await t.api.manage(conv.id, conv.pinned ? 'unpin' : 'pin');
    if (action === 'archive') updated = await t.api.manage(conv.id, conv.archived ? 'unarchive' : 'archive');
    if (chatStale(t)) return;
    if (updated && updated.id) {
      state.conv = updated;
      $('chat-title').textContent = updated.title || 'Untitled';
    }
    await loadList();
  } catch (err) {
    fail('chat-notice', err);
  }
}

// Appearance sheet: edits either the global default or this machine's
// override, and previews live.
function settingsScope() {
  return $('settings-form').querySelector('input[name=scope]:checked').value;
}

function fillSettings() {
  const scope = settingsScope();
  const a = scope === 'machine' ? look.effective(machineKey) : look.globalDefault();
  const f = $('settings-form');
  const theme = f.querySelector(`#theme-grid input[value="${CSS.escape(a.theme)}"]`);
  if (theme) theme.checked = true;
  f.font.value = a.font;
  $('font-out').textContent = `${a.font} px`;
  for (const r of f.querySelectorAll('input[name=density]')) r.checked = r.value === a.density;
  for (const r of f.querySelectorAll('input[name=scheme]')) r.checked = r.value === a.scheme;
  const currentToolbar = document.documentElement.dataset.toolbar || 'top';
  for (const r of f.querySelectorAll('input[name=toolbar]')) r.checked = r.value === currentToolbar;
  const currentHand = document.documentElement.dataset.hand || 'right';
  for (const r of f.querySelectorAll('input[name=hand]')) r.checked = r.value === currentHand;
  const currentBtw = (document.documentElement.dataset.btw || 'on') !== 'off' ? 'on' : 'off';
  for (const r of f.querySelectorAll('input[name=btw]')) r.checked = r.value === currentBtw;
  telemetry.fillSettings(f);
  renderOtherHosts();
  // A stored theme this bundle does not carry falls back to Classic silently
  // (the loader's rule); the sheet says so instead of showing a dead pick.
  const known = !!look.themeInfo(a.theme);
  $('theme-note').hidden = known;
  $('theme-note').textContent = known ? ''
    : `“${a.theme}” is not installed here, so Classic is showing.`;
  $('override-hint').hidden = !look.hasOverride(machineKey);
}

// Theme picker (design §6): the live THEMES array, each option carrying the
// package's own thumbnail, applied on pick so the owner sees it before saving.
function buildThemes() {
  const grid = $('theme-grid');
  grid.replaceChildren();
  for (const [id, label, note] of look.THEMES) {
    const info = look.themeInfo(id);
    if (((info && info.fixture) || note === 'test theme') && !window.__YOM_TEST_FIXTURES__) continue;
    const lab = el('label', 'theme-opt');
    lab.dataset.theme = id;
    const r = el('input');
    r.type = 'radio';
    r.name = 'theme';
    r.value = id;
    lab.append(r);
    const url = look.previewUrl(id);
    if (url) {
      const img = el('img', 'theme-thumb');
      img.alt = '';
      img.src = url;
      lab.append(img);
    }
    lab.append(el('span', 'theme-name', label));
    if (note) lab.append(el('span', 'theme-note', note));
    if (!look.themeInfo(id)) {
      r.disabled = true;
      lab.append(el('span', 'theme-note', 'unavailable'));
    }
    grid.append(lab);
  }
}

// Machine nickname (G13): server-side, so every device sees it.
async function fillMachineName() {
  const box = $('machine-name-box');
  box.hidden = !can('settings');
  if (box.hidden) return;
  const t = snap();
  try {
    const s = await t.api.settings();
    if (machineStale(t)) return;
    $('machine-name-input').value = s.machine_name || '';
    $('machine-name-input').placeholder = s.display_name || '';
  } catch { box.hidden = true; }
}

async function saveMachineName() {
  const t = snap();
  const hint = $('machine-name-hint');
  try {
    const s = await t.api.saveSettings({ machine_name: $('machine-name-input').value.trim() });
    if (machineStale(t)) return;
    hint.textContent = 'Saved.';
    if (state.machine) state.machine.name = s.display_name;
    if (!YOMG) $('machine-name').textContent = s.display_name || 'YOM';
    $('scope-machine').textContent = `Only ${s.display_name || 'this machine'}`;
  } catch (err) {
    hint.textContent = (err instanceof ApiError && err.message) || 'Could not save.';
  }
}

function buildSchemes() {
  const grid = $('scheme-grid');
  for (const [id, label] of look.SCHEMES) {
    const lab = el('label', 'scheme-opt');
    lab.dataset.scheme = id;
    const r = el('input');
    r.type = 'radio';
    r.name = 'scheme';
    r.value = id;
    const sw = el('span', 'swatch');
    sw.setAttribute('aria-hidden', 'true');
    lab.append(r, sw, el('span', 'scheme-name', label));
    grid.append(lab);
  }
}

async function onSettingsInput(ev) {
  const f = $('settings-form');
  if (ev.target.name === 'scope') { fillSettings(); return; }
  if (ev.target.name === 'toolbar') {
    setToolbar(ev.target.value);
    return;
  }
  if (ev.target.name === 'hand') {
    setHand(ev.target.value);
    return;
  }
  if (ev.target.name === 'btw') {
    setBtw(ev.target.value === 'on');
    updateSend();
    return;
  }
  if (telemetry.onSettingsInput(ev)) return;
  const values = {
    theme: (f.querySelector('#theme-grid input:checked') || {}).value || look.CLASSIC,
    font: parseInt(f.font.value, 10),
    density: (f.querySelector('input[name=density]:checked') || {}).value,
    scheme: (f.querySelector('input[name=scheme]:checked') || {}).value,
  };
  $('font-out').textContent = `${values.font} px`;
  look.set(settingsScope(), machineKey, values);
  await applyLook();
  $('override-hint').hidden = !look.hasOverride(machineKey);
  pushPrefs();
}

// ---------- HQ screens (JOB 353 / HQ-PHONE-CONTRACT.md) ----------

const hqState = {
  seats: [],
  defaultSeat: 'coordinator',
  roomMessages: [],
  roomRecipients: ['all'],
  pollTimer: null,
  eventSource: null,
};

async function openHq() {
  stopRoomLiveUpdates();
  closeStream();
  stopPolling();
  showView('hq');
  notice('hq-notice', '');
  if ($('hq-seats-loading')) $('hq-seats-loading').hidden = false;
  if ($('hq-seat-list')) $('hq-seat-list').replaceChildren();
  try {
    const data = await api.hqSeats();
    if ($('hq-seats-loading')) $('hq-seats-loading').hidden = true;
    hqState.seats = data.seats || [];
    hqState.defaultSeat = data.default_seat || 'coordinator';
    renderHqSeats();
  } catch (err) {
    if ($('hq-seats-loading')) $('hq-seats-loading').hidden = true;
    fail('hq-notice', err);
  }
}

function renderHqSeats() {
  const list = $('hq-seat-list');
  if (!list) return;
  list.replaceChildren();
  for (const s of hqState.seats) {
    const li = el('li', 'hq-seat-item');
    const hasChat = !!s.chat_path;
    const row = el(hasChat ? 'button' : 'div', 'hq-seat-row' + (hasChat ? '' : ' hq-seat-disabled'));
    if (hasChat) {
      row.type = 'button';
      row.dataset.seatId = s.id;
      row.dataset.chatPath = s.chat_path;
      row.addEventListener('click', () => {
        const path = s.chat_path.replace(/^\/?/, '');
        location.hash = '#' + path;
      });
    } else {
      row.setAttribute('aria-disabled', 'true');
    }

    const avatar = el('span', 'hq-seat-avatar', (s.name || s.id || '?').charAt(0).toUpperCase());
    const info = el('div', 'hq-seat-info');
    const head = el('div', 'hq-seat-head');
    head.append(el('span', 'hq-seat-name', s.name || s.id));
    if (s.role) head.append(el('span', 'hq-seat-role', s.role));
    info.append(head);

    const sub = el('div', 'hq-seat-sub');
    if (hasChat) {
      const dotState = s.state || 'idle';
      const dot = el('span', `hq-seat-state-dot state-${dotState}`);
      dot.setAttribute('aria-hidden', 'true');
      sub.append(dot);
      const stateLabel = dotState === 'waiting' ? 'waiting for you' : dotState;
      sub.append(el('span', 'hq-seat-state-text', stateLabel));
      if (s.last_activity) {
        const t = when(s.last_activity);
        if (t) sub.append(el('span', 'hq-seat-time', `· ${t}`));
      }
    } else {
      sub.append(el('span', 'hq-seat-not-setup', 'chat not set up'));
    }
    info.append(sub);

    row.append(avatar, info);
    li.append(row);
    list.append(li);
  }

  const defSeat = hqState.seats.find((s) => s.id === hqState.defaultSeat) ||
                  hqState.seats.find((s) => s.id === 'coordinator') ||
                  hqState.seats[0];
  const defName = defSeat ? defSeat.name : 'Coordinator';
  if ($('hq-input')) {
    $('hq-input').placeholder = `Message ${defName}…`;
    $('hq-input').setAttribute('aria-label', `Message ${defName}`);
  }
}

async function sendToCoordinator(text) {
  text = (text || '').trim();
  if (!text) return;
  const shep = hqState.seats.find((s) => s.id === hqState.defaultSeat) ||
               hqState.seats.find((s) => s.id === 'coordinator') ||
               hqState.seats[0];
  if (!shep || !shep.chat_path) {
    notice('hq-notice', 'Coordinator’s chat is not set up.');
    return;
  }
  const convId = shep.chat_path.replace(/^\/?c\//, '').replace(/^#c\//, '');
  const crid = requestId();
  try {
    if ($('btn-hq-send')) $('btn-hq-send').disabled = true;
    if ($('hq-input')) $('hq-input').disabled = true;
    await api.send(convId, text, [], crid);
    if ($('hq-input')) $('hq-input').value = '';
    location.hash = `#c/${encodeURIComponent(convId)}`;
  } catch (err) {
    fail('hq-notice', err);
  } finally {
    if ($('btn-hq-send')) $('btn-hq-send').disabled = false;
    if ($('hq-input')) $('hq-input').disabled = false;
  }
}

async function openHqRoom() {
  closeStream();
  stopPolling();
  showView('hq-room');
  if ($('hq-room-notice')) $('hq-room-notice').hidden = true;
  if ($('hq-room-empty')) $('hq-room-empty').hidden = true;
  if ($('hq-room-msg-list')) $('hq-room-msg-list').replaceChildren();
  if (!hqState.seats.length) {
    try {
      const data = await api.hqSeats();
      hqState.seats = data.seats || [];
      hqState.defaultSeat = data.default_seat || 'coordinator';
    } catch { /* ignore */ }
  }
  renderRecipientChips();
  await loadRoomMessages();
  startRoomLiveUpdates();
}

function renderRecipientChips() {
  const container = $('hq-recipient-chips');
  if (!container) return;
  container.replaceChildren();

  const isAll = hqState.roomRecipients.includes('all');
  const allChip = el('button', 'chip chip-recipient' + (isAll ? ' chip-active' : ''), 'All');
  allChip.type = 'button';
  allChip.dataset.recipient = 'all';
  allChip.setAttribute('aria-pressed', isAll ? 'true' : 'false');
  allChip.addEventListener('click', () => {
    hqState.roomRecipients = ['all'];
    renderRecipientChips();
  });
  container.append(allChip);

  for (const s of hqState.seats) {
    const active = !isAll && hqState.roomRecipients.includes(s.id);
    const chip = el('button', 'chip chip-recipient' + (active ? ' chip-active' : ''), s.name || s.id);
    chip.type = 'button';
    chip.dataset.recipient = s.id;
    chip.setAttribute('aria-pressed', active ? 'true' : 'false');
    chip.addEventListener('click', () => {
      let recips = hqState.roomRecipients.filter((r) => r !== 'all');
      if (recips.includes(s.id)) {
        recips = recips.filter((r) => r !== s.id);
      } else {
        recips.push(s.id);
      }
      if (!recips.length) recips = ['all'];
      hqState.roomRecipients = recips;
      renderRecipientChips();
    });
    container.append(chip);
  }
}

async function loadRoomMessages() {
  if ($('hq-room-loading')) $('hq-room-loading').hidden = false;
  if ($('hq-room-notice')) $('hq-room-notice').hidden = true;
  try {
    const resp = await api.hqRoom();
    if ($('hq-room-loading')) $('hq-room-loading').hidden = true;
    const msgs = roomMessages(resp);
    hqState.roomMessages = msgs;
    renderRoomMessages();
  } catch (err) {
    if ($('hq-room-loading')) $('hq-room-loading').hidden = true;
    if ($('hq-room-error-text')) $('hq-room-error-text').textContent = err.message || 'Failed to load messages.';
    if ($('hq-room-notice')) $('hq-room-notice').hidden = false;
  }
}

async function pollRoomMessages() {
  const lastMsg = hqState.roomMessages.length ? hqState.roomMessages[hqState.roomMessages.length - 1] : null;
  const since = lastMsg ? lastMsg.id : null;
  try {
    const resp = await api.hqRoom(since);
    const msgs = roomMessages(resp);
    if (msgs.length) {
      appendRoomMessages(msgs);
    }
  } catch { /* polling silently retries */ }
}

function roomMessages(resp) {
  // The home returns {"messages":[...]}. A bare array is not the room.
  if (!resp || !Array.isArray(resp.messages)) return [];
  return resp.messages;
}

function renderRoomMessages() {
  const list = $('hq-room-msg-list');
  if (!list) return;
  list.replaceChildren();
  if (!hqState.roomMessages.length) {
    if ($('hq-room-empty')) $('hq-room-empty').hidden = false;
    return;
  }
  if ($('hq-room-empty')) $('hq-room-empty').hidden = true;
  for (const m of hqState.roomMessages) {
    list.append(buildRoomBubble(m));
  }
  scrollRoomToBottom();
}

function appendRoomMessages(newMsgs) {
  const list = $('hq-room-msg-list');
  if (!list) return;
  if ($('hq-room-empty')) $('hq-room-empty').hidden = true;
  for (const m of newMsgs) {
    if (!hqState.roomMessages.find((x) => x.id === m.id)) {
      hqState.roomMessages.push(m);
      list.append(buildRoomBubble(m));
    }
  }
  scrollRoomToBottom();
}

function buildRoomBubble(m) {
  const isOwner = m.from === 'owner';
  const isSummary = m.from === 'summary' || m.kind === 'summary';
  const isStatus = m.kind === 'status';

  let cls = 'bubble bubble-hq';
  if (isOwner) cls += ' bubble-owner';
  else if (isSummary) cls += ' bubble-hq-summary';
  else if (isStatus) cls += ' bubble-note';
  else cls += ' bubble-agent';

  const b = el('div', cls);
  b.dataset.msgId = m.id;

  const senderEl = el('div', 'bubble-hq-sender');
  if (isOwner) {
    senderEl.textContent = 'You';
  } else if (isSummary) {
    const summaryBadge = el('span', 'summary-badge', 'Summary');
    senderEl.append(document.createTextNode('Coordinator '), summaryBadge);
  } else if (isStatus) {
    senderEl.textContent = 'Status';
  } else {
    const seat = hqState.seats.find((s) => s.id === m.from);
    const name = seat ? seat.name : (m.from.charAt(0).toUpperCase() + m.from.slice(1));
    senderEl.textContent = name;
  }
  b.append(senderEl);

  const body = el('div', 'bubble-hq-body');
  if (isStatus) {
    body.textContent = m.text;
  } else {
    body.append(renderMarkdown(m.text || ''));
  }
  b.append(body);

  const t = when(m.ts);
  if (t) {
    const meta = el('div', 'bubble-hq-meta');
    meta.append(el('span', 'hq-msg-time', t));
    b.append(meta);
  }

  return b;
}

function scrollRoomToBottom() {
  const wrap = $('hq-room-messages-wrap');
  if (wrap) wrap.scrollTop = wrap.scrollHeight;
}

async function sendRoomMessage(text) {
  text = (text || '').trim();
  if (!text) return;
  const to = hqState.roomRecipients.includes('all') ? ['all'] : hqState.roomRecipients;
  const input = $('hq-room-input');
  const btn = $('btn-room-send');
  try {
    if (input) input.disabled = true;
    if (btn) btn.disabled = true;
    await api.hqPostRoom({ text, to });
    if (input) input.value = '';
    await pollRoomMessages();
  } catch (err) {
    if ($('hq-room-notice')) {
      $('hq-room-error-text').textContent = err.message || 'Failed to send message.';
      $('hq-room-notice').hidden = false;
    }
  } finally {
    if (input) {
      input.disabled = false;
      input.focus();
    }
    if (btn) btn.disabled = false;
  }
}

function startRoomLiveUpdates() {
  stopRoomLiveUpdates();
  if (typeof EventSource !== 'undefined') {
    try {
      const es = new EventSource('/hq/api/room/events');
      hqState.eventSource = es;
      es.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data);
          if (data) {
            appendRoomMessages(Array.isArray(data) ? data : [data]);
          }
        } catch { /* ignore */ }
      };
      es.onerror = () => {
        if (hqState.eventSource) {
          hqState.eventSource.close();
          hqState.eventSource = null;
        }
        startRoomPolling();
      };
      return;
    } catch { /* ignore */ }
  }
  startRoomPolling();
}

function startRoomPolling() {
  if (hqState.pollTimer) return;
  hqState.pollTimer = setInterval(async () => {
    if (document.visibilityState !== 'visible') return;
    await pollRoomMessages();
  }, 5000);
}

function stopRoomLiveUpdates() {
  if (hqState.eventSource) {
    hqState.eventSource.close();
    hqState.eventSource = null;
  }
  if (hqState.pollTimer) {
    clearInterval(hqState.pollTimer);
    hqState.pollTimer = null;
  }
}

// ---------- start ----------

async function start() {
  applyPrefs();
  look.configureThemes({
    base: `${BUNDLE}themes`,
    index: `${BUNDLE}themes-index.json`,
    supports: SUPPORTS,
    devMode: location.hostname === 'localhost' || location.hostname === '127.0.0.1',
  });
  await look.loadThemes();
  // YOMG mode remembers the machine once one is selected (review #6).
  if (!YOMG) look.rememberMachine(machineKey);
  buildThemes();
  buildSchemes();
  await applyLook();
  $('nav-chats').href = listHref() || '#';

  $('btn-back').addEventListener('click', goList);
  $('btn-new').addEventListener('click', openNew);
  $('dlg-new').addEventListener('close', onNewClose);
  $('agent-list').addEventListener('change', loadSessions);
  $('btn-archived').addEventListener('click', () => {
    state.archived = !state.archived;
    $('btn-archived').setAttribute('aria-pressed', String(state.archived));
    loadList();
  });
  $('btn-chat-menu').addEventListener('click', openChatMenu);
  $('dlg-chat').addEventListener('close', onChatClose);
  $('btn-settings').addEventListener('click', () => { fillSettings(); fillMachineName(); $('dlg-settings').showModal(); });
  $('btn-machine-name').addEventListener('click', saveMachineName);
  if ($('btn-add-host')) $('btn-add-host').addEventListener('click', addOtherHost);
  $('settings-form').addEventListener('input', onSettingsInput);
  // The nav slot: same destinations as the bars' own controls, reachable by
  // keyboard and announced as navigation when a theme shows it.
  $('nav-chats').addEventListener('click', (e) => { e.preventDefault(); goList(); });
  $('nav-files').addEventListener('click', openFiles);
  $('nav-actions').addEventListener('click', openActions);
  $('nav-jobs').addEventListener('click', openJobs);
  $('nav-look').addEventListener('click', () => {
    fillSettings(); fillMachineName(); $('dlg-settings').showModal();
  });
  if ($('nav-services')) $('nav-services').addEventListener('click', openServices);
  if ($('btn-services')) $('btn-services').addEventListener('click', openServices);
  const dlgServices = $('dlg-services');
  if (dlgServices && !('closedBy' in HTMLDialogElement.prototype)) {
    const outside = (e) => {
      const r = dlgServices.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    dlgServices.addEventListener('pointerdown', (e) => { pressedOutside = outside(e); });
    dlgServices.addEventListener('pointerup', (e) => {
      if (pressedOutside && outside(e)) dlgServices.close();
      pressedOutside = false;
    });
  }
  $('btn-clear-override').addEventListener('click', async () => {
    look.clearOverride(machineKey);
    await applyLook();
    pushPrefs();
    $('settings-form').querySelector('input[value=default]').checked = true;
    fillSettings();
  });
  $('btn-earlier').addEventListener('click', loadEarlier);
  $('btn-files').addEventListener('click', openFiles);
  $('btn-actions').addEventListener('click', openActions);
  $('btn-jobs').addEventListener('click', openJobs);
  $('btn-jobs-refresh').addEventListener('click', () => refreshJobsList());
  $('btn-job-back').addEventListener('click', closeJobDetail);
  $('btn-jobs-close').addEventListener('click', () => $('dlg-jobs').close());
  $('dlg-jobs').addEventListener('close', onJobsClosed);
  $('btn-files-up').addEventListener('click', filesUp);
  $('btn-files-mention').addEventListener('click', mentionFile);
  $('files-root').addEventListener('change', (e) => { files.root = Number(e.target.value); showDir(''); });
  $('btn-plus').addEventListener('click', () => {
    for (const b of $('dlg-plus').querySelectorAll('[data-needs]')) b.hidden = !can(b.dataset.needs);
    $('dlg-plus').showModal();
  });
  $('dlg-plus').addEventListener('close', onPlusClose);
  $('btn-snippet-new').addEventListener('click', () => editSnippet(null));
  // Save is the form's default button, so Enter saves (review #5).
  $('snippet-edit-form').addEventListener('submit', (e) => {
    if (e.submitter && e.submitter.value === 'cancel') return;
    e.preventDefault();
    saveSnippet();
  });
  $('btn-snippet-delete').addEventListener('click', deleteSnippet);
  $('search').addEventListener('input', onSearchInput);
  $('composer').addEventListener('submit', send);
  $('btn-stop').addEventListener('click', stop);
  const onFilePick = (e) => {
    if ($('dlg-plus').open) $('dlg-plus').close('files');
    addFiles(e.target.files);
    e.target.value = '';
  };
  if ($('gallery-input')) $('gallery-input').addEventListener('change', onFilePick);
  if ($('files-input')) $('files-input').addEventListener('change', onFilePick);
  if ($('file-input')) $('file-input').addEventListener('change', onFilePick);
  for (const label of $('dlg-plus').querySelectorAll('label.attach-menu-item[for]')) {
    label.addEventListener('click', () => {
      $('dlg-plus').close('files');
    });
  }
  document.addEventListener('click', (ev) => {
    const a = ev.target && ev.target.closest ? ev.target.closest('a.chat-link') : null;
    if (!a) return;
    if (openChatLink(a.href)) {
      ev.preventDefault();
      ev.stopPropagation();
    }
  });
  const input = $('input');
  input.addEventListener('input', () => {
    autosize();
    updateSend();
    if (state.conv) {
      try { localStorage.setItem(draftKey(state.conv.id), input.value); } catch { /* full */ }
    }
  });
  input.addEventListener('keydown', (e) => {
    // Enter sends on a keyboard device; phones keep Enter as a new line.
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && matchMedia('(hover: hover)').matches) {
      e.preventDefault();
      $('composer').requestSubmit();
    }
  });

  if ($('bubble-hq')) {
    $('bubble-hq').addEventListener('click', () => { location.hash = '#hq'; });
  }
  if ($('btn-hq')) {
    $('btn-hq').addEventListener('click', () => { location.hash = '#hq'; });
  }
  if ($('nav-hq')) {
    $('nav-hq').addEventListener('click', (e) => { e.preventDefault(); location.hash = '#hq'; });
  }
  if ($('btn-back-hq')) {
    $('btn-back-hq').addEventListener('click', goList);
  }
  if ($('btn-group-chat')) {
    $('btn-group-chat').addEventListener('click', () => { location.hash = '#hq/room'; });
  }
  if ($('btn-back-room')) {
    $('btn-back-room').addEventListener('click', () => { location.hash = '#hq'; });
  }
  if ($('btn-room-retry')) {
    $('btn-room-retry').addEventListener('click', () => { loadRoomMessages(); });
  }
  if ($('hq-composer')) {
    $('hq-composer').addEventListener('submit', (e) => {
      e.preventDefault();
      sendToCoordinator($('hq-input').value);
    });
  }
  if ($('hq-input')) {
    $('hq-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && matchMedia('(hover: hover)').matches) {
        e.preventDefault();
        $('hq-composer').requestSubmit();
      }
    });
  }
  if ($('hq-room-composer')) {
    $('hq-room-composer').addEventListener('submit', (e) => {
      e.preventDefault();
      sendRoomMessage($('hq-room-input').value);
    });
  }
  if ($('hq-room-input')) {
    $('hq-room-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && matchMedia('(hover: hover)').matches) {
        e.preventDefault();
        $('hq-room-composer').requestSubmit();
      }
    });
  }
  window.addEventListener('hashchange', routeFromHash);
  window.addEventListener('online', () => { loadList(); if (state.running) poll(); });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    if (YOMG) { refreshMachines(); loadServices(); }
    loadList();
    if (state.conv) poll();
  });

  if (YOMG) {
    await startYomg();
  } else {
    await loadMachine();
    await loadList();
  }
  if (typeof YomrShell !== 'undefined') {
    fillApkMachines();
  }
  routeFromHash();
}

async function loadMachine() {
  const t = snap();
  try {
    const [machine, meta] = await Promise.all([t.api.machine(), t.api.meta()]);
    if (machineStale(t)) return;
    state.machine = machine;
    state.meta = meta;
    setRoute(true);
    const name = machine.name || 'YOM';
    $('machine-name').textContent = name;
    $('scope-machine').textContent = `Only ${name}`;
    document.title = `${name} · YOM`;
    $('search-row').hidden = !can('search.chats');
    $('btn-files').hidden = !can('files');
    $('btn-actions').hidden = !can('actions');
    $('btn-jobs').hidden = !can('jobs');
    $('btn-kanban').hidden = !can('kanban');
    $('nav-files').hidden = !can('files');
    $('nav-actions').hidden = !can('actions');
    $('nav-jobs').hidden = !can('jobs');
    $('nav-kanban').hidden = !can('kanban');
    $('link-kanban').hidden = !can('kanban');
    const hqOn = can('hq');
    if ($('bubble-hq')) $('bubble-hq').hidden = !hqOn;
    if ($('btn-hq')) $('btn-hq').hidden = !hqOn;
    if ($('nav-hq')) $('nav-hq').hidden = !hqOn;
    if ($('chip-here-name')) $('chip-here-name').textContent = name;
  } catch (err) {
    if (machineStale(t)) return;
    state.machine = null;
    state.meta = null;
    fail('list-notice', err);
  }
}

// ---------- YOMG mode ----------

// ---------- YOMG services (YOMG mode only) ----------
// The Gateway tells us which products it fronts (GET /yomg/v1/meta →
// meta.services: Fleet, Status, then one row per registered suite service).
// The list is the Gateway's; nothing here names a service, and the current app
// itself (same origin + path) is excluded. Each row opens its href in place:
// same origin, so the YOMG WebView keeps it, no APK change. Direct on a
// machine there is no Gateway, so the entry never appears.
const SERVICE_GLYPHS = {
  machines: '▣', fleet: '▣', status: '◎', conference: '◉', door: '◉',
  control: '▦', room: '◷', tasks: '✓', tracker: '✓', docs: '▤', settings: '⚙',
};
const SERVICE_GLYPH_DEFAULT = '◆';
let yomgMetaPromise = null;
let yomgMetaFetchedAt = 0;
let renderedServicesKey = '';

function normServicePath(pathname) {
  if (!pathname) return '/';
  return pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
}

function safeServiceHref(rawHref, baseHref) {
  const href = typeof rawHref === 'string' ? rawHref.trim() : '';
  if (!href) return null;
  try {
    const base = baseHref || (typeof location !== 'undefined' ? location.href : 'http://localhost/app/');
    const target = new URL(href, base);
    if (target.protocol !== 'http:' && target.protocol !== 'https:') return null;
    const current = new URL(base);
    const isSelf = target.origin === current.origin
      && normServicePath(target.pathname) === normServicePath(current.pathname);
    return { href, isSelf };
  } catch {
    return null;
  }
}

// meta.services → the rows this app offers: objects with a string id,
// a safe http(s)/relative href (excluding the current app itself), and an
// `available` flag that defaults to true when omitted.
export function serviceRows(services, currentHref) {
  if (!Array.isArray(services)) return [];
  const rows = [];
  for (const s of services) {
    if (!s || typeof s !== 'object') continue;
    const parsed = safeServiceHref(s.href, currentHref);
    if (!parsed || parsed.isSelf) continue;
    rows.push({
      id: String(s.id || parsed.href),
      name: String(s.name || s.id || parsed.href),
      href: parsed.href,
      icon: typeof s.icon === 'string' ? s.icon : '',
      available: s.available !== false,
    });
  }
  return rows;
}

function serviceGlyph(row) {
  for (const raw of [row.icon, row.id]) {
    const key = String(raw || '').trim().toLowerCase();
    if (/^[a-z][a-z0-9_-]*$/.test(key) && SERVICE_GLYPHS[key]) return SERVICE_GLYPHS[key];
  }
  return SERVICE_GLYPH_DEFAULT;
}

function renderServices(rows) {
  const list = $('services-list');
  if (!list) return 0;
  const key = JSON.stringify(rows);
  if (key === renderedServicesKey && (rows.length === 0 || list.children.length > 0)) {
    return rows.length;
  }
  renderedServicesKey = key;
  if (!rows.length) {
    list.replaceChildren();
    return 0;
  }
  list.replaceChildren(...rows.map((row) => {
    const li = el('li');
    const a = el('a', 'services-row');
    a.dataset.serviceId = row.id;
    if (row.available) {
      a.href = row.href;
      a.addEventListener('click', () => {
        const dlg = $('dlg-services');
        if (dlg && dlg.open) dlg.close();
      });
    } else {
      a.setAttribute('role', 'link');
      a.setAttribute('aria-disabled', 'true');
      a.tabIndex = 0;
      a.addEventListener('click', (e) => e.preventDefault());
      a.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') e.preventDefault();
      });
    }
    const glyph = el('span', 'services-glyph');
    glyph.setAttribute('aria-hidden', 'true');
    glyph.append(el('span', 'services-glyph-text', serviceGlyph(row)));
    const info = el('span', 'action-info');
    info.append(el('span', 'action-label', row.name));
    if (!row.available) {
      info.append(el('span', 'action-desc services-offline', 'Offline'));
    }
    a.append(glyph, info);
    li.append(a);
    return li;
  }));
  return rows.length;
}

function syncServicesUi() {
  const n = renderServices(serviceRows(state.services));
  const show = n > 0;
  if ($('nav-services')) $('nav-services').hidden = !show;
  if ($('btn-services')) $('btn-services').hidden = !show;
  return n;
}

async function fetchYomgMeta({ refresh = false } = {}) {
  if (!YOMG) return null;
  if (!refresh && state.yomgMeta) return state.yomgMeta;
  if (!yomgMetaPromise) {
    yomgMetaPromise = yomg.meta()
      .then((meta) => {
        if (meta && typeof meta === 'object') {
          state.yomgMeta = meta;
          yomgMetaFetchedAt = Date.now();
          if (Array.isArray(meta.services)) {
            state.services = meta.services;
            syncServicesUi();
          }
        }
        return meta;
      })
      .finally(() => { yomgMetaPromise = null; });
  }
  return yomgMetaPromise;
}

// Show the Services entry only when YOMG fronts at least one service besides
// this app. Concurrent callers share one in-flight fetch.
async function loadServices(opts = { refresh: true }) {
  if (!YOMG) return 0;
  try {
    await fetchYomgMeta(opts);
  } catch { /* keep the last good list; entry stays as it was */ }
  return syncServicesUi();
}

function openServices() {
  const dlg = $('dlg-services');
  if (dlg && !dlg.open) dlg.showModal();
  loadServices({ refresh: true });
}

// Appearance follows the owner to a new phone or browser (DESIGN-YOM-UI §4,
// G15): the YOMG profile wins on start; local edits are pushed, debounced,
// guarded by if_updated. A conflict adopts the newer stored document.
const prefSync = { on: false, updated: null, timer: 0, edits: 0 };

async function startPrefSync() {
  try {
    const meta = await fetchYomgMeta();
    if (!meta || !(meta.capabilities || []).includes('prefs.appearance')) return;
    const doc = await yomg.prefs();
    prefSync.on = true;
    prefSync.updated = doc.updated;
    if (doc.updated !== null) {
      look.replaceAll(doc);
      await applyLook();
    } else {
      const local = look.snapshot();
      if (Object.keys(local.default).length || Object.keys(local.machines).length) pushPrefs();
    }
  } catch { /* older YOMG or offline: device-only, as standalone */ }
}

function pushPrefs() {
  if (!prefSync.on) return;
  prefSync.edits += 1;
  clearTimeout(prefSync.timer);
  prefSync.timer = setTimeout(async () => {
    const editsAtSend = prefSync.edits;
    try {
      const saved = await yomg.savePrefs(look.snapshot(), prefSync.updated);
      prefSync.updated = saved.updated;
    } catch (err) {
      if (err instanceof ApiError && err.status === 409 && err.body && err.body.current) {
        prefSync.updated = err.body.current.updated;
        // An edit made after this save started is newer than the server's
        // copy: keep it (a push with the new updated is already queued).
        if (prefSync.edits !== editsAtSend) return;
        look.replaceAll(err.body.current);
        await applyLook();
        if ($('dlg-settings').open) fillSettings();
      }
    }
  }, 800);
}

async function startYomg() {
  root.dataset.route = 'YOMG';
  $('machine-name').hidden = true;
  const pick = $('machine-pick');
  pick.hidden = false;
  pick.addEventListener('change', () => { location.hash = `#m/${encodeURIComponent(pick.value)}`; });
  $('link-classic').textContent = 'YOMG status';
  await startPrefSync();
  if (!state.yomgMeta) loadServices({ refresh: true });
  try {
    state.machines = await yomgMachines();
    setRoute(true);
  } catch (err) {
    fail('list-notice', err);
    return;
  }
  renderMachinePick();
  if (!state.machines.length) {
    notice('list-notice', 'No machines are connected to YOMG.');
    return;
  }
  const want = location.hash.match(/^#m\/([^/]+)/);
  if (want) return; // routeFromHash selects it
  let last = '';
  try { last = localStorage.getItem('yom-last-machine') || ''; } catch { /* ignore */ }
  const first = state.machines.find((m) => m.id === last)
    || state.machines.find((m) => m.connected) || state.machines[0];
  history.replaceState(null, '', `#m/${encodeURIComponent(first.id)}`);
}

function renderMachinePick() {
  $('machine-pick').replaceChildren(...state.machines.map((m) => {
    const o = el('option', '', yomMachineOption(m));
    o.value = m.id;
    if (!m.connected) o.dataset.state = 'offline';
    return o;
  }));
  if (state.machineId) $('machine-pick').value = state.machineId;
}

// Machines come and go: refresh on return to the tab (review #7).
async function refreshMachines() {
  try {
    state.machines = await yomgMachines();
  } catch { return; }
  renderMachinePick();
  const cur = state.machines.find((m) => m.id === state.machineId);
  const offline = !cur || !cur.connected;
  if (offline !== state.offline) {
    const id = state.machineId;
    state.machineId = '';
    await selectMachine(id);
  }
}

async function selectMachine(id) {
  const m = state.machines.find((x) => x.id === id);
  if (!m) {
    notice('list-notice', 'That machine is not on YOMG.');
    return;
  }
  state.mgen += 1;
  for (const d of ['dlg-files', 'dlg-actions', 'dlg-jobs', 'dlg-snippets', 'dlg-snippet-edit', 'dlg-new', 'dlg-chat', 'dlg-plus']) {
    if ($(d).open) $(d).close('cancel');
  }
  closeChat();
  state.machineId = m.id;
  state.machine = null;
  state.meta = null;
  state.offline = !m.connected;
  $('btn-new').disabled = state.offline;
  machineKey = m.id;
  api = createApi(`/m/${encodeURIComponent(m.id)}/api/v1`, apiHooks);
  look.rememberMachine(machineKey);
  await applyLook();
  $('nav-chats').href = listHref() || '#';
  $('machine-pick').value = m.id;
  state.convs = [];
  state.listed = false;
  state.query = '';
  $('search').value = '';
  // Don't claim "No chats yet" until a list actually comes back.
  $('chat-list').replaceChildren();
  if (Date.now() - yomgMetaFetchedAt > 5000) loadServices({ refresh: true });
  $('btn-files').hidden = true;
  $('btn-actions').hidden = true;
  $('btn-jobs').hidden = true;
  $('btn-kanban').hidden = true;
  $('nav-files').hidden = true;
  $('nav-actions').hidden = true;
  $('nav-jobs').hidden = true;
  $('nav-kanban').hidden = true;
  $('link-kanban').hidden = true;
  if ($('bubble-hq')) $('bubble-hq').hidden = true;
  if ($('btn-hq')) $('btn-hq').hidden = true;
  if ($('nav-hq')) $('nav-hq').hidden = true;
  files.roots = [];
  files.dir = '';
  files.file = '';
  $('search-row').hidden = true;
  notice('list-notice', '');
  if (!m.connected) {
    notice('list-notice', yomOfflineMessage(m.name, m.last_seen), {
      quiet: true,
      retry: () => { refreshMachines().then(() => selectMachine(m.id)); },
    });
    $('scope-machine').textContent = `Only ${m.name}`;
    return;
  }
  await loadMachine();
  await loadList();
}

// ---------- APK hooks (unified-ui step 1) ----------

function apkMachineRows() {
  try {
    if (typeof YomrShell !== 'undefined' && YomrShell.listMachines) {
      const listed = JSON.parse(YomrShell.listMachines());
      if (listed && listed.length) return listed;
    }
    if (window.__yomrMachines && window.__yomrMachines.length) {
      return window.__yomrMachines;
    }
  } catch { /* ignore */ }
  return null;
}

export function fillApkMachines() {
  if (typeof YomrShell === 'undefined') return false;
  const rows = apkMachineRows();
  if (!rows || !rows.length) return false;
  const pick = $('machine-pick');
  const nameEl = $('machine-name');
  if (pick) {
    pick.hidden = false;
    if (nameEl) nameEl.hidden = true;
    pick.replaceChildren(...rows.map((m) => {
      const opt = document.createElement('option');
      opt.value = m.id;
      let label = m.name || m.id;
      if (m.status && m.status !== 'online') {
        label += ' — ' + m.status;
      }
      opt.textContent = label;
      if (m.current) opt.selected = true;
      return opt;
    }));
    const cur = rows.find((m) => m.current);
    if (cur) pick.value = cur.id;
    if (!pick.dataset.apkBound) {
      pick.dataset.apkBound = '1';
      pick.addEventListener('change', () => {
        if (typeof YomrShell !== 'undefined' && YomrShell.switchMachine) {
          YomrShell.switchMachine(pick.value);
        }
      });
    }
  }
  return true;
}

export function wrapChatLinks(root) {
  root = root || document;
  const boxes = root.querySelectorAll ? root.querySelectorAll('.bubble-content, .bubble-body') : [];
  const list = [];
  if (root.classList && (root.classList.contains('bubble-content') || root.classList.contains('bubble-body'))) {
    list.push(root);
  }
  for (let i = 0; i < boxes.length; i++) {
    list.push(boxes[i]);
  }
  const urlRe = /https?:\/\/[^\s<>"'`]+|www\.[^\s<>"'`]+|(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\/[^\s<>"'`]+/g;
  list.forEach((el) => {
    el.querySelectorAll('code').forEach((code) => {
      if (code.closest('a, pre')) return;
      const raw = (code.textContent || '').trim();
      if (!/^https?:\/\//.test(raw) && !/^www\./i.test(raw)) return;
      const a = document.createElement('a');
      a.className = 'chat-link';
      a.href = /^https?:\/\//i.test(raw) ? raw : ('https://' + raw);
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      a.textContent = raw;
      code.parentNode.replaceChild(a, code);
    });
    el.querySelectorAll('a:not(.chat-link)').forEach((a) => {
      const href = a.getAttribute('href') || '';
      if (/^https?:\/\//i.test(href) || /^www\./i.test(href)) {
        a.classList.add('chat-link');
      }
    });
    const texts = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null);
    while (walker.nextNode()) texts.push(walker.currentNode);
    texts.forEach((node) => {
      if (!node.parentElement || node.parentElement.closest('a, script')) return;
      const t = node.nodeValue;
      urlRe.lastIndex = 0;
      if (!urlRe.test(t)) return;
      urlRe.lastIndex = 0;
      const frag = document.createDocumentFragment();
      let last = 0;
      let m;
      while ((m = urlRe.exec(t))) {
        if (m.index > last) frag.appendChild(document.createTextNode(t.slice(last, m.index)));
        let href = m[0];
        while (href && '.,;:)]'.indexOf(href.charAt(href.length - 1)) !== -1) {
          href = href.slice(0, -1);
        }
        const a = document.createElement('a');
        a.className = 'chat-link';
        a.href = /^https?:\/\//i.test(href) ? href : ('https://' + href);
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = href;
        frag.appendChild(a);
        if (href.length < m[0].length) {
          frag.appendChild(document.createTextNode(m[0].slice(href.length)));
        }
        last = m.index + m[0].length;
      }
      if (last < t.length) frag.appendChild(document.createTextNode(t.slice(last)));
      node.parentNode.replaceChild(frag, node);
    });
  });
}

export function openChatLink(href) {
  if (!href || !/^https?:/i.test(href)) return false;
  try {
    const u = new URL(href, location.href);
    const path = (u.pathname || '').toLowerCase();
    const download = path.slice(-4) === '.apk' || path.indexOf('/downloads') === 0
        || u.port === '8888' || u.port === '8443';
    if (!download && u.origin === location.origin) return false;
  } catch { /* ignore */ }
  if (typeof YomrShell !== 'undefined' && YomrShell.openExternal) {
    YomrShell.openExternal(href);
    return true;
  }
  return false;
}

window.fillApkMachines = fillApkMachines;
window.wrapChatLinks = wrapChatLinks;
window.openChatLink = openChatLink;
window.copyText = copyText;
window.announceCopy = announceCopy;
window.copyBubble = copyBubble;

start();
