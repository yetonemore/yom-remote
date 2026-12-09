// YOM Remote — Telemetry meters and usage limits display (Phase 2, AGENTS rule 11)

const PREF_LIST_PRICE_KEY = 'bridge-list-price';

let lastTelemetry = null;
let lastRuntime = null;
let currentConvId = null;

export function isListPriceOn() {
  try {
    const val = localStorage.getItem(PREF_LIST_PRICE_KEY);
    return val === 'on' || val === '1' || val === 'true';
  } catch {
    return false;
  }
}

export function setListPrice(on) {
  try {
    localStorage.setItem(PREF_LIST_PRICE_KEY, on ? 'on' : 'off');
  } catch { /* ignore */ }
  document.documentElement.dataset.listPrice = on ? 'on' : 'off';
  renderDimLine(lastTelemetry, lastRuntime);
  updatePanelVisibility();
}

export function applyPrefs() {
  const on = isListPriceOn();
  document.documentElement.dataset.listPrice = on ? 'on' : 'off';
}

export function fillSettings(form) {
  if (!form) return;
  const input = form.querySelector('input[name="list_price"]');
  if (input) {
    input.checked = isListPriceOn();
  }
}

export function onSettingsInput(ev) {
  if (!ev || !ev.target) return false;
  if (ev.target.name === 'list_price') {
    setListPrice(!!ev.target.checked);
    return true;
  }
  return false;
}

export function formatTokens(n) {
  const num = Number(n);
  if (!num || num <= 0) return '';
  if (num >= 1000) {
    const val = (num / 1000).toFixed(1).replace(/\.0$/, '');
    return `${val}k`;
  }
  return String(num);
}

export function formatCost(usd) {
  const num = Number(usd);
  if (typeof num !== 'number' || Number.isNaN(num)) return '';
  if (num < 0.01) {
    return num.toFixed(3);
  }
  return num.toFixed(2);
}

export function formatResetTime(resetsAt) {
  if (!resetsAt) return '';
  const ms = typeof resetsAt === 'number' && resetsAt < 1e11 ? resetsAt * 1000 : Number(resetsAt);
  if (Number.isNaN(ms)) return '';
  const diffSec = Math.round((ms - Date.now()) / 1000);
  if (diffSec > 0) {
    const hours = Math.floor(diffSec / 3600);
    const mins = Math.floor((diffSec % 3600) / 60);
    const days = Math.floor(hours / 24);
    if (days > 0) {
      return `resets in ${days}d ${hours % 24}h`;
    }
    if (hours > 0) {
      return `resets in ${hours}h ${mins}m`;
    }
    return `resets in ${Math.max(1, mins)}m`;
  }
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return '';
  return `resets ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
}

export function calculateContext(rt, telem) {
  // Returns { pct: number | null, text: string | null, overCapacity: boolean }
  // Unknown shows NOTHING (pct: null, text: null) — never 0%, never divide-by-zero on 0 window.

  // 1. Qoder or stream ratio
  if (telem && typeof telem.context_usage_ratio === 'number') {
    if (telem.context_usage_ratio > 1.0) {
      return { pct: null, text: 'context n/a', overCapacity: true };
    }
    if (telem.context_usage_ratio > 0) {
      const pct = Math.round(telem.context_usage_ratio * 100);
      return { pct, text: `${pct}% context`, overCapacity: false };
    }
  }

  // 2. Pre-computed fill_pct on telemetry
  if (telem && typeof telem.fill_pct === 'number' && telem.fill_pct > 0) {
    if (telem.fill_pct > 100) {
      return { pct: null, text: 'context n/a', overCapacity: true };
    }
    return { pct: telem.fill_pct, text: `${telem.fill_pct}% context`, overCapacity: false };
  }

  // 3. Runtime context_fill
  const fill = (rt && rt.context_fill) || (telem && telem.context_fill) || {};
  if (typeof fill.fill_pct === 'number' && fill.fill_pct > 0) {
    if (fill.fill_pct > 100 || fill.over_capacity) {
      return { pct: null, text: 'context n/a', overCapacity: true };
    }
    return { pct: fill.fill_pct, text: `${fill.fill_pct}% context`, overCapacity: false };
  }
  if (fill.over_capacity) {
    return { pct: null, text: 'context n/a', overCapacity: true };
  }

  // 4. Raw tokens and window both positive
  if (telem && typeof telem.context_window === 'number' && telem.context_window > 0 &&
      typeof telem.context_used_tokens === 'number' && telem.context_used_tokens > 0) {
    const raw = Math.round(100 * telem.context_used_tokens / telem.context_window);
    if (raw > 100) {
      return { pct: null, text: 'context n/a', overCapacity: true };
    }
    return { pct: raw, text: `${raw}% context`, overCapacity: false };
  }

  return { pct: null, text: null, overCapacity: false };
}

function shortModel(id) {
  return String(id || '').replace(/^claude-/, '').replace(/\[.*\]$/, '');
}

function createBarElement(id, className, labelText, showReset) {
  const bar = document.createElement('div');
  bar.id = id;
  bar.className = className;
  bar.hidden = true;

  const info = document.createElement('div');
  info.className = 'telemetry-bar-info';

  const label = document.createElement('span');
  label.className = 'telemetry-bar-label';
  label.textContent = labelText;
  info.appendChild(label);

  const pct = document.createElement('span');
  pct.className = 'telemetry-bar-pct';
  pct.id = `${id}-pct`;
  info.appendChild(pct);

  if (showReset) {
    const reset = document.createElement('span');
    reset.className = 'telemetry-bar-reset';
    reset.id = `${id}-reset`;
    info.appendChild(reset);
  }

  bar.appendChild(info);

  const track = document.createElement('div');
  track.className = 'telemetry-bar-track';

  const fill = document.createElement('div');
  fill.className = 'telemetry-bar-fill';
  fill.id = `${id}-fill`;
  track.appendChild(fill);

  bar.appendChild(track);
  return bar;
}

function ensureTelemetryPanel() {
  let panel = document.getElementById('telemetry-panel');
  if (!panel) {
    const chatPane = document.querySelector('.pane-chat');
    if (!chatPane) return null;
    panel = document.createElement('div');
    panel.id = 'telemetry-panel';
    panel.className = 'telemetry-panel';
    panel.hidden = true;
    const header = chatPane.querySelector('header.bar');
    if (header && header.nextSibling) {
      chatPane.insertBefore(panel, header.nextSibling);
    } else {
      chatPane.prepend(panel);
    }
  }

  let bars = document.getElementById('telemetry-bars');
  if (!bars) {
    bars = document.createElement('div');
    bars.id = 'telemetry-bars';
    bars.className = 'telemetry-bars';
    panel.appendChild(bars);
  }

  if (!document.getElementById('telemetry-context-bar')) {
    bars.appendChild(createBarElement('telemetry-context-bar', 'telemetry-bar telemetry-bar-context', 'Context', false));
  }

  if (!document.getElementById('telemetry-limit-5h')) {
    bars.appendChild(createBarElement('telemetry-limit-5h', 'telemetry-bar telemetry-bar-limit', '5-hour', true));
  }

  if (!document.getElementById('telemetry-limit-7d')) {
    bars.appendChild(createBarElement('telemetry-limit-7d', 'telemetry-bar telemetry-bar-limit', '7-day', true));
  }

  let dim = document.getElementById('telemetry-dim-line');
  if (!dim) {
    dim = document.createElement('div');
    dim.id = 'telemetry-dim-line';
    dim.className = 'telemetry-dim-line';
    dim.hidden = true;
    panel.appendChild(dim);
  }

  return panel;
}

function updatePanelVisibility() {
  const panel = document.getElementById('telemetry-panel');
  if (!panel) return;
  const ctxBar = document.getElementById('telemetry-context-bar');
  const bar5h = document.getElementById('telemetry-limit-5h');
  const bar7d = document.getElementById('telemetry-limit-7d');
  const dim = document.getElementById('telemetry-dim-line');

  const hasBars = (ctxBar && !ctxBar.hidden) || (bar5h && !bar5h.hidden) || (bar7d && !bar7d.hidden);
  const hasDim = dim && !dim.hidden;
  panel.hidden = !(hasBars || hasDim);
}

function renderDimLine(telem, rt) {
  const dim = document.getElementById('telemetry-dim-line');
  if (!dim) return;

  if (!isListPriceOn()) {
    dim.hidden = true;
    dim.textContent = '';
    return;
  }

  const parts = [];
  const modelId = (telem && telem.model_id) || (rt && rt.model) || '';
  if (modelId) parts.push(modelId);

  const outTokens = telem && telem.output_tokens;
  if (outTokens && outTokens > 0) {
    parts.push(`${formatTokens(outTokens)} out`);
  }

  const cost = telem && telem.cost_list_usd;
  const credits = telem && telem.total_credits;
  if (cost !== null && cost !== undefined && cost !== '') {
    parts.push(`$${formatCost(cost)} (list price)`);
  } else if (credits !== null && credits !== undefined && credits !== '') {
    parts.push(`${credits} credits`);
  }

  if (parts.length > 0) {
    dim.textContent = parts.join(' · ');
    dim.hidden = false;
  } else {
    dim.hidden = true;
    dim.textContent = '';
  }
}

export function updateHeader(rt, telem) {
  const subRest = document.getElementById('chat-sub-rest');
  if (!subRest) return;

  const parts = [];
  const model = (rt && rt.model) || (telem && telem.model_id) || '';
  if (model) parts.push(shortModel(model));

  const ctx = calculateContext(rt, telem);
  if (ctx.text) parts.push(ctx.text);

  subRest.textContent = parts.length ? ' · ' + parts.join(' · ') : '';
  const sub = document.getElementById('chat-sub');
  if (sub) sub.hidden = false;
}

export function renderBars(rt, telem) {
  ensureTelemetryPanel();

  const ctx = calculateContext(rt, telem);
  const ctxBar = document.getElementById('telemetry-context-bar');
  const ctxPct = document.getElementById('telemetry-context-pct');
  const ctxFill = document.getElementById('telemetry-context-fill');

  if (ctxBar && ctxPct && ctxFill) {
    if (ctx.pct !== null) {
      ctxPct.textContent = `${ctx.pct}%`;
      ctxPct.dataset.warn = 'false';
      ctxFill.style.width = `${Math.min(100, Math.max(0, ctx.pct))}%`;
      ctxFill.dataset.warn = 'false';
      ctxBar.hidden = false;
    } else if (ctx.overCapacity) {
      ctxPct.textContent = 'context n/a';
      ctxPct.dataset.warn = 'true';
      ctxFill.style.width = '100%';
      ctxFill.dataset.warn = 'true';
      ctxBar.hidden = false;
    } else {
      ctxBar.hidden = true;
    }
  }

  const rl = telem && telem.rate_limit;
  const five = rl && rl.five_hour;
  const bar5h = document.getElementById('telemetry-limit-5h');
  const bar5hPct = document.getElementById('telemetry-limit-5h-pct');
  const bar5hReset = document.getElementById('telemetry-limit-5h-reset');
  const bar5hFill = document.getElementById('telemetry-limit-5h-fill');

  if (bar5h && bar5hPct && bar5hReset && bar5hFill) {
    if (five && typeof five.utilization === 'number' && five.utilization >= 0) {
      const u = five.utilization;
      const pct = u <= 1.0 ? Math.round(u * 100) : Math.round(u);
      bar5hPct.textContent = `${pct}%`;
      bar5hReset.textContent = formatResetTime(five.resets_at);
      bar5hFill.style.width = `${Math.min(100, Math.max(0, pct))}%`;
      bar5h.hidden = false;
    } else {
      bar5h.hidden = true;
    }
  }

  const seven = rl && rl.seven_day;
  const bar7d = document.getElementById('telemetry-limit-7d');
  const bar7dPct = document.getElementById('telemetry-limit-7d-pct');
  const bar7dReset = document.getElementById('telemetry-limit-7d-reset');
  const bar7dFill = document.getElementById('telemetry-limit-7d-fill');

  if (bar7d && bar7dPct && bar7dReset && bar7dFill) {
    if (seven && typeof seven.utilization === 'number' && seven.utilization >= 0) {
      const u = seven.utilization;
      const pct = u <= 1.0 ? Math.round(u * 100) : Math.round(u);
      bar7dPct.textContent = `${pct}%`;
      bar7dReset.textContent = formatResetTime(seven.resets_at);
      bar7dFill.style.width = `${Math.min(100, Math.max(0, pct))}%`;
      bar7d.hidden = false;
    } else {
      bar7d.hidden = true;
    }
  }

  renderDimLine(telem, rt);
  updatePanelVisibility();
}

export async function update({ conv, rt, api, chatStale, messages }) {
  if (!conv) {
    clear();
    return;
  }
  if (conv.id !== currentConvId) {
    currentConvId = conv.id;
    lastTelemetry = null;
    lastRuntime = null;
  }
  lastRuntime = rt;

  let msgTelem = null;
  if (Array.isArray(messages)) {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i] && messages[i].telemetry) {
        msgTelem = messages[i].telemetry;
        break;
      }
    }
    lastTelemetry = msgTelem;
  }

  // Render immediately with whatever runtime/messages have
  updateHeader(rt, lastTelemetry);
  renderBars(rt, lastTelemetry);

  if (!api || !api.conversationTelemetry) return;

  try {
    const data = await api.conversationTelemetry(conv.id);
    if (chatStale && chatStale()) return;
    if (data && data.telemetry) {
      lastTelemetry = data.telemetry;
      if (data.context_fill && (!lastRuntime || !lastRuntime.context_fill)) {
        if (!lastRuntime) lastRuntime = {};
        lastRuntime.context_fill = data.context_fill;
      }
    } else {
      lastTelemetry = msgTelem || null;
    }
  } catch {
    // If endpoint fails or not found, keep quiet / fall back to message telemetry
    if (chatStale && chatStale()) return;
    if (Array.isArray(messages)) {
      lastTelemetry = msgTelem;
    }
  }

  updateHeader(lastRuntime, lastTelemetry);
  renderBars(lastRuntime, lastTelemetry);
}

export function clear() {
  lastTelemetry = null;
  lastRuntime = null;
  currentConvId = null;
  const subRest = document.getElementById('chat-sub-rest');
  if (subRest) subRest.textContent = '';
  const panel = document.getElementById('telemetry-panel');
  if (panel) panel.hidden = true;

  const ctxBar = document.getElementById('telemetry-context-bar');
  if (ctxBar) ctxBar.hidden = true;

  const bar5h = document.getElementById('telemetry-limit-5h');
  if (bar5h) bar5h.hidden = true;

  const bar7d = document.getElementById('telemetry-limit-7d');
  if (bar7d) bar7d.hidden = true;

  const dim = document.getElementById('telemetry-dim-line');
  if (dim) {
    dim.hidden = true;
    dim.textContent = '';
  }
}
