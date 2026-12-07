// Plain words for bridge and YOMG failures. One copy, used by /app/ and by
// the classic screens that call the same JSON API. A person sees a sentence.
// A raw code stays out of the page until they open Details.
(function (root) {
  'use strict';

  // Underscore codes, plus the known single-word codes. A word that is not
  // in this list (for example "boom") is not a code.
  const WORD_CODES = { unauthorized: true, forbidden: true, upstream: true };

  function isRawCode(text) {
    if (typeof text !== 'string') return false;
    const t = text.trim();
    if (/^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(t)) return true;
    return Object.prototype.hasOwnProperty.call(WORD_CODES, t);
  }

  function isHttpLabel(text) {
    return typeof text === 'string' && /^HTTP\s+\d{3}$/i.test(text.trim());
  }

  function isJsonish(text) {
    if (typeof text !== 'string') return false;
    const t = text.trim();
    return (t.charAt(0) === '{' && t.charAt(t.length - 1) === '}')
      || (t.charAt(0) === '[' && t.charAt(t.length - 1) === ']');
  }

  function looksTechnical(text) {
    if (typeof text !== 'string') return true;
    const t = text.trim();
    if (!t) return true;
    if (isRawCode(t) || isHttpLabel(t) || isJsonish(t)) return true;
    if (/^[\w$.]*Error[:\s]/.test(t)) return true;
    if (/^Failed to fetch$/i.test(t)) return true;
    if (t.indexOf('\n') !== -1 && t.indexOf('    at ') !== -1) return true;
    return false;
  }

  // A bridge sentence ("conversation not found") is already for a person.
  // A single token is a code, even when this table does not know it.
  function sentence(text) {
    if (looksTechnical(text)) return '';
    const t = text.trim();
    if (!/\s/.test(t)) return '';
    return t;
  }

  function names(machine) {
    const n = (machine || '').trim();
    return { start: n || 'This machine', mid: n || 'this machine' };
  }

  function tail(intent) {
    if (intent === 'send') return " Your message wasn't sent.";
    if (intent === 'action') return ' It was not confirmed.';
    if (intent === 'save') return ' Nothing was saved.';
    if (intent === 'write') return ' Nothing was changed.';
    return '';
  }

  function ago(ts, nowMs) {
    let n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n < 1e12) n *= 1000;
    const now = nowMs == null ? Date.now() : nowMs;
    const secs = Math.max(0, Math.round((now - n) / 1000));
    if (secs < 45) return 'just now';
    if (secs < 3600) {
      const mins = Math.max(1, Math.round(secs / 60));
      return mins === 1 ? '1 min ago' : mins + ' min ago';
    }
    if (secs < 86400) {
      const hours = Math.max(1, Math.round(secs / 3600));
      return hours === 1 ? '1 h ago' : hours + ' h ago';
    }
    const days = Math.max(1, Math.round(secs / 86400));
    return days === 1 ? '1 d ago' : days + ' d ago';
  }

  function machineOption(machine, nowMs) {
    const name = (machine && String(machine.name || '').trim()) || 'Machine';
    if (machine && machine.connected) return name;
    const seen = ago(machine && machine.last_seen, nowMs);
    return seen ? name + ' — offline, last seen ' + seen : name + ' — offline';
  }

  function offlineMessage(name, lastSeen, nowMs) {
    const who = names(typeof name === 'string' ? name : (name && name.name)).start;
    const seen = typeof lastSeen === 'string'
      ? lastSeen
      : ago(lastSeen != null ? lastSeen : (name && name.last_seen), nowMs);
    let text = who + " isn't connected right now. It will reconnect by itself.";
    if (seen) text += ' Last seen ' + seen + '.';
    return text;
  }

  function explain(opts) {
    opts = opts || {};
    const status = Number(opts.status) || 0;
    const body = opts.body && typeof opts.body === 'object' ? opts.body : null;
    const intent = opts.intent || 'read';
    const who = names(opts.machine);
    const raw = body && typeof body.error === 'string' ? body.error.trim() : '';
    const code = isRawCode(raw) ? raw : '';
    const human = sentence(raw);
    const read = intent === 'read';
    const downRead = "Can't reach " + who.mid + ' right now — retrying…';
    const downDone = "Can't reach " + who.mid + ' right now.';
    let text = '';
    let retry = false;
    let auto = false;
    let quiet = false;

    if (code === 'machine_offline' || code === 'uplink_web_off') {
      text = who.start + " isn't connected right now. It will reconnect by itself.";
      if (!read) text += tail(intent);
      retry = true;
      auto = read;
      quiet = read;
    } else if (status === 429 || code === 'rate_limit_exceeded' || code === 'rate_limited'
        || code === 'too_many_attempts') {
      text = 'Too many tries — wait a minute.';
    } else if (status === 401 || code === 'unauthorized') {
      text = 'Signed out. Reload to sign in again.';
    } else if (code === 'owner_only') {
      text = 'Only the owner can use this.';
    } else if (status === 403 || code === 'forbidden') {
      text = 'This request was refused.';
    } else if (code === 'unknown_machine') {
      text = 'That machine is not on YOMG.';
    } else if (code === 'not_found') {
      text = "That isn't available.";
    } else if (code === 'bad_request') {
      text = "That request wasn't understood.";
    } else if (status === 413 || code === 'body_too_large') {
      text = 'That is too large to send.';
      if (intent === 'send') text += " Your message wasn't sent.";
    } else if (code === 'too_many_streams') {
      text = 'Too many pages are open. Close one and try again.';
      retry = true;
    } else if (status === 0 || status === 502 || status === 503 || status === 504 || code === 'upstream') {
      // The bridge already wrote a sentence for a degraded host. Keep it.
      if (human && status === 503) {
        text = human;
        retry = !!(body && body.retry);
      } else if (read) {
        text = downRead;
        auto = true;
        retry = true;
      } else {
        text = downDone + tail(intent);
        retry = true;
      }
    } else if (human) {
      text = human;
    } else if (status >= 500) {
      text = read ? downRead : ('Something went wrong.' + tail(intent));
      auto = read;
      retry = true;
    } else if (status >= 400) {
      text = "That didn't go through." + (read ? '' : tail(intent));
    } else {
      text = 'Something went wrong.' + (read ? '' : tail(intent));
    }

    const settled = text.indexOf(' — retrying…') === -1
      ? text
      : text.replace(' — retrying…', '.');
    let detail = '';
    if (code) detail = code;
    else if (isHttpLabel(raw)) detail = raw;
    else if (raw && looksTechnical(raw)) detail = raw.slice(0, 180);
    else if (!human && (status >= 400 || status === 0)) detail = status === 0 ? 'network' : ('HTTP ' + status);
    else if (opts.thrown && looksTechnical(String(opts.thrown))) {
      detail = String(opts.thrown).split('\n')[0].slice(0, 180);
    }

    return {
      text: text,
      settled: settled,
      detail: detail,
      retry: retry,
      auto: auto,
      quiet: quiet,
      code: code,
    };
  }

  function yomPlain(status, body, intent, fallback) {
    const info = explain({ status: status || 0, body: body || null, intent: intent || 'read' });
    return (info && (info.settled || info.text)) || fallback || 'Something went wrong.';
  }

  // attempt is how many failures have already happened. Three retries, then stop.
  function shouldRetry(info, attempt) {
    return !!(info && info.auto) && attempt < 3;
  }

  function retryDelay(attempt) {
    return [400, 900, 1600][Math.max(0, attempt - 1)] || 1600;
  }

  root.yomExplain = explain;
  root.yomPlain = yomPlain;
  root.yomMachineOption = machineOption;
  root.yomOfflineMessage = offlineMessage;
  root.yomShouldRetry = shouldRetry;
  root.yomRetryDelay = retryDelay;
  root.yomIsRawCode = isRawCode;
})(typeof globalThis !== 'undefined' ? globalThis : this);
