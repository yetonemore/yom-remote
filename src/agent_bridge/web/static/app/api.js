// API client for one machine's headless API (/api/v1, AB-D61).
// Direct on a bridge the base is same-origin /api/v1; through YOMG it is
// /m/{machine}/api/v1 (YOMG-012). Same calls either way.

export class ApiError extends Error {
  constructor(status, message, body) {
    super(message);
    this.status = status;
    this.body = body;
    this.code = '';
    this.detail = '';
    this.retry = false;
    this.quiet = false;
  }
}

// errors.js (a classic script, so the classic screens share it) publishes
// yomExplain. The module graph loads after that script.
function explain(opts) {
  return globalThis.yomExplain(opts);
}

let sharedHooks = {};

export function setApiHooks(hooks) {
  sharedHooks = hooks || {};
}

function wait(ms, signal) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      if (signal) signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException('Aborted', 'AbortError'));
    };
    if (!signal) return;
    if (signal.aborted) { onAbort(); return; }
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

function toApiError(status, body, info) {
  const err = new ApiError(status, (info && (info.settled || info.text)) || 'Something went wrong.', body);
  err.code = (info && info.code) || '';
  err.detail = (info && info.detail) || '';
  err.retry = !!(info && info.retry);
  err.quiet = !!(info && info.quiet);
  return err;
}

// Idempotent reads retry a short backoff on a dead connection. Sends do not:
// the caller keeps a "not sent" state and a person retries on purpose.
async function requestJson(url, method, opts, intent, machineName) {
  const headers = { Accept: 'application/json' };
  const init = { method, headers, credentials: 'same-origin', signal: opts.signal };
  if (opts.json !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.json);
  } else if (opts.form) {
    init.body = opts.form;
  }
  const nameOf = () => {
    try { return (machineName && machineName()) || ''; } catch { return ''; }
  };
  let attempt = 0;
  for (;;) {
    let res;
    try {
      res = await fetch(url, init);
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      const info = explain({ status: 0, machine: nameOf(), intent, thrown: err && err.message });
      if (globalThis.yomShouldRetry(info, attempt)) {
        attempt += 1;
        if (sharedHooks.onRetry) sharedHooks.onRetry(info);
        await wait(globalThis.yomRetryDelay(attempt), opts.signal);
        continue;
      }
      throw toApiError(0, null, info);
    }
    if (res.status === 204) return null;
    let body = null;
    try { body = await res.json(); } catch { /* non-JSON: status still maps */ }
    if (res.ok) return body;
    const info = explain({ status: res.status, body, machine: nameOf(), intent });
    if (globalThis.yomShouldRetry(info, attempt)) {
      attempt += 1;
      if (sharedHooks.onRetry) sharedHooks.onRetry(info);
      await wait(globalThis.yomRetryDelay(attempt), opts.signal);
      continue;
    }
    throw toApiError(res.status, body, info);
  }
}

// 8–64 chars of [A-Za-z0-9_-], as the bridge requires.
export function requestId() {
  const bytes = new Uint8Array(12);
  crypto.getRandomValues(bytes);
  return 'yom-' + Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

export function createApi(base, hooks = {}) {
  const machineName = () => (hooks.machineName ? hooks.machineName() : '');

  function call(method, path, opts = {}) {
    const intent = opts.intent || (method === 'GET' || method === 'HEAD' ? 'read' : 'write');
    const url = path.startsWith('/hq/api/') ? path : base + path;
    return requestJson(url, method, opts, intent, machineName);
  }

  return {
    base,
    meta: () => call('GET', '/meta'),
    machine: () => call('GET', '/machine'),
    conversations: (archived = false) => call('GET', `/conversations?archived=${archived ? 1 : 0}`),
    create: (agentId, title, cwd) => call('POST', '/conversations', {
      json: {
        agent_id: agentId,
        title,
        ...(cwd ? { cwd } : {}),
        client_request_id: requestId(),
      },
    }),
    conversation: (id) => call('GET', `/conversations/${encodeURIComponent(id)}`),
    poll: (id, afterId) => call('GET', `/conversations/${encodeURIComponent(id)}/messages?after_id=${afterId}`),
    earlier: (id, beforeId, limit) => call(
      'GET', `/conversations/${encodeURIComponent(id)}/messages?before_id=${beforeId}&limit=${limit}`,
    ),
    send(id, text, files, crid, btw = false) {
      const path = `/conversations/${encodeURIComponent(id)}/messages`;
      if (files && files.length) {
        const form = new FormData();
        form.append('text', text);
        form.append('client_request_id', crid);
        if (btw) form.append('btw', '1');
        for (const f of files) form.append('files', f, f.name);
        return call('POST', path, { form, intent: 'send' });
      }
      const json = { text, client_request_id: crid };
      if (btw) json.btw = true;
      return call('POST', path, { json, intent: 'send' });
    },
    stop: (id, fence = {}) => {
      const q = new URLSearchParams();
      if (fence.generation) q.set('generation', String(fence.generation));
      if (fence.run_id) q.set('run_id', String(fence.run_id));
      const qs = q.toString();
      return call('POST', `/conversations/${encodeURIComponent(id)}/stop${qs ? `?${qs}` : ''}`, { json: {}, intent: 'action' });
    },
    manage: (id, action, json = {}) => call(
      'POST', `/conversations/${encodeURIComponent(id)}/${action}`,
      { json: { ...json, client_request_id: requestId() }, intent: 'write' },
    ),
    remove: (id) => call('DELETE', `/conversations/${encodeURIComponent(id)}`),
    streamUrl: (id) => `${base}/conversations/${encodeURIComponent(id)}/stream`,
    runtime: (id) => call('GET', `/conversations/${encodeURIComponent(id)}/runtime`),
    conversationTelemetry: (id) => call('GET', `/conversations/${encodeURIComponent(id)}/telemetry`),
    telemetry: () => call('GET', '/telemetry'),
    events: (id, mid) => call('GET', `/conversations/${encodeURIComponent(id)}/messages/${mid}/events`),
    sessions: (agent) => call('GET', `/agents/${encodeURIComponent(agent)}/sessions`),
    resume: (agent, sid, title) => call(
      'POST', `/agents/${encodeURIComponent(agent)}/sessions/${encodeURIComponent(sid)}/resume`,
      { json: { title: title || '', client_request_id: requestId() } },
    ),
    actions: () => call('GET', '/actions'),
    runAction: (id, token, crid) => call(
      'POST', `/actions/${encodeURIComponent(id)}/run?confirm_token=${encodeURIComponent(token)}`,
      { json: { client_request_id: crid || requestId() }, intent: 'action' },
    ),
    jobTemplates: () => call('GET', '/jobs/templates'),
    jobs: (limit = 50) => call('GET', `/jobs?limit=${limit}`),
    job: (id) => call('GET', `/jobs/${encodeURIComponent(id)}`),
    startJob: (templateId, title) => call('POST', '/jobs', {
      json: { template_id: templateId, ...(title ? { title } : {}) },
      intent: 'write',
    }),
    cancelJob: (id) => call('POST', `/jobs/${encodeURIComponent(id)}/cancel`, {
      json: {},
      intent: 'write',
    }),
    settings: () => call('GET', '/settings'),
    saveSettings: (values) => call('PATCH', '/settings', {
      json: { ...values, client_request_id: requestId() }, intent: 'save',
    }),
    fileRoots: () => call('GET', '/files/roots'),
    fileList: (root, path) => call('GET', `/files/${root}/list?path=${encodeURIComponent(path)}`),
    fileRead: (root, path) => call('GET', `/files/${root}/read?path=${encodeURIComponent(path)}`),
    snippets: () => call('GET', '/snippets'),
    addSnippet: (kind, name, text) => call('POST', '/snippets', {
      json: { kind, name, text, client_request_id: requestId() },
    }),
    editSnippet: (kind, id, name, text, rev) => call('PATCH', `/snippets/${encodeURIComponent(id)}`, {
      json: rev === undefined ? { kind, name, text } : { kind, name, text, rev },
    }),
    deleteSnippet: (kind, id) => call('DELETE', `/snippets/${encodeURIComponent(id)}?kind=${encodeURIComponent(kind)}`),
    search: (q, signal) => call('GET', `/search/chats?q=${encodeURIComponent(q)}&limit=50`, { signal }),
    exportUrl: (id, format = 'md') => `${base}/conversations/${encodeURIComponent(id)}/export?format=${format}`,
    hqSeats: () => call('GET', '/hq/api/seats'),
    hqRoom: (since) => call('GET', since ? `/hq/api/room?since=${encodeURIComponent(since)}` : '/hq/api/room'),
    hqPostRoom: (data) => call('POST', '/hq/api/room', { json: data }),
  };
}

// YOMG mode: the machines this owner can reach (YOMG phone API, owner-only).
export async function yomgMachines() {
  const body = await requestJson('/phone/v1/machines', 'GET', {}, 'read', () => 'YOMG');
  return (body && body.machines) || [];
}

// YOMG instance meta and the owner's appearance document (YOMG profile).
function yomgCall(method, path, json) {
  const intent = method === 'GET' || method === 'HEAD' ? 'read' : 'save';
  return requestJson(path, method, json === undefined ? {} : { json }, intent, () => 'YOMG');
}

export const yomg = {
  meta: () => yomgCall('GET', '/yomg/v1/meta'),
  prefs: () => yomgCall('GET', '/yomg/v1/prefs/appearance'),
  savePrefs: (doc, ifUpdated) => yomgCall('PUT', '/yomg/v1/prefs/appearance', {
    default: doc.default || {}, machines: doc.machines || {}, if_updated: ifUpdated ?? null,
  }),
};

// Truthful route label for the indicator (DESIGN-YOM-UI §1.3). Through YOMG
// the shell sets the route itself; direct, the host name tells.
export function directRoute(hostname) {
  const h = (hostname || '').toLowerCase();
  if (h === 'localhost' || h === '::1' || h === '[::1]' || h.startsWith('127.')) return 'Local';
  if (/[.]ts[.]net$/.test(h)) return 'Tailnet';
  const m = h.match(/^(\d+)\.(\d+)\.\d+\.\d+$/);
  if (m) {
    const a = +m[1];
    const b = +m[2];
    if (a === 10 || (a === 192 && b === 168) || (a === 172 && b >= 16 && b <= 31)) return 'LAN';
    if (a === 100 && b >= 64 && b <= 127) return 'Tailnet';
  }
  if (h.endsWith('.local') || h.endsWith('.lan') || h.endsWith('.home.arpa')) return 'LAN';
  return 'Direct';
}
