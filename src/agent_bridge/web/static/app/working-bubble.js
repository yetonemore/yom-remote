// Classic working bubble on /app/ (AB-D40, AB-D41).
// Markup matches templates/_working.html. Styles are static/working-bubble.css,
// the same rules as style.css. The arm steps match chat.html armStop:
// first tap shows "Stop turn?", it disarms after 3 s, the second tap stops.

export const STOP_ARM_MS = 3000;

export function reduceStop(state, action, now) {
  const cur = state || { phase: 'rest', until: 0 };
  if (action === 'reset') return { phase: 'rest', until: 0, call: false };
  if (action === 'tick') {
    if (cur.phase === 'armed' && now >= cur.until) {
      return { phase: 'rest', until: 0, call: false };
    }
    return { phase: cur.phase, until: cur.until, call: false };
  }
  if (action === 'tap') {
    if (cur.phase === 'requesting') {
      return { phase: 'requesting', until: 0, call: false };
    }
    if (cur.phase === 'armed') {
      return { phase: 'requesting', until: 0, call: true };
    }
    return { phase: 'armed', until: now + STOP_ARM_MS, call: false };
  }
  return { phase: cur.phase, until: cur.until, call: false };
}

function el(tag, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  return node;
}

function textLine(turn) {
  const t = turn || {};
  const gen = Number.isFinite(Number(t.generation)) ? Number(t.generation) : 0;
  const line = el('div', 'turn-state-line');
  const state = el('span', 'turn-state');
  state.textContent = t.state_label || 'Working';
  line.append(state);
  if (t.elapsed_s !== undefined && t.elapsed_s !== null && t.elapsed_s !== '') {
    const elapsed = el('span', 'turn-elapsed');
    elapsed.textContent = `${Math.trunc(Number(t.elapsed_s))}s`;
    line.append(elapsed);
  }
  if (t.quiet_s !== undefined && t.quiet_s !== null && t.quiet_s !== '') {
    const quiet = el('span', 'turn-quiet');
    quiet.textContent = `evidence ${Math.trunc(Number(t.quiet_s))}s ago`;
    line.append(quiet);
  }
  const trn = el('span', 'turn-trn');
  trn.title = 'Turn generation';
  trn.textContent = `trn ${gen}`;
  line.append(trn);
  return line;
}

function warningLines(turn, box) {
  const t = turn || {};
  if (t.wait_kind) {
    const row = el('div', 'turn-wait-line');
    row.textContent = t.wait_detail || t.wait_kind;
    box.append(row);
  }
  if (t.client_disconnected) {
    const row = el('div', 'turn-reconnect-line');
    row.textContent = 'client disconnected — worker still running';
    box.append(row);
  }
  if (t.orphan_possible && t.semantic_state === 'interrupted') {
    const row = el('div', 'turn-reconnect-line');
    row.textContent = 'interrupted — worker may still be an orphan';
    box.append(row);
  }
  if (t.orphan_possible && t.semantic_state === 'cancelled') {
    const row = el('div', 'turn-reconnect-line');
    row.textContent = 'stopped — descendant cleanup could not be confirmed';
    box.append(row);
  }
}

// Fill #turn-poll with the classic _working.html structure.
export function fillWorkingBubble(poll, turn, sparkle) {
  const t = turn || {};
  const gen = Number.isFinite(Number(t.generation)) ? Number(t.generation) : 0;
  const caps = t.capabilities && typeof t.capabilities === 'object' ? t.capabilities : {};
  const wasOpen = !!(poll.querySelector('details.turn-details') && poll.querySelector('details.turn-details').open);
  const anim = el('span', `turn-anim sp-${sparkle || 'ripple'}`);
  anim.setAttribute('aria-hidden', 'true');
  const instrument = el('div', 'turn-instrument');
  instrument.dataset.generation = String(gen);
  instrument.dataset.runId = t.run_id || '';
  instrument.dataset.lastSeq = String(t.last_seq == null ? 0 : t.last_seq);
  instrument.dataset.state = t.semantic_state || 'starting';
  instrument.dataset.caps = JSON.stringify(caps);
  const text = el('div', 'turn-poll-text');
  text.append(textLine(t));
  warningLines(t, text);
  instrument.append(text);
  if (caps.can_stop) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn-stop-bubble';
    btn.setAttribute('aria-label', 'Stop turn');
    btn.dataset.generation = String(gen);
    btn.dataset.runId = t.run_id || '';
    btn.textContent = '\u25A0';
    instrument.append(btn);
  }
  const details = document.createElement('details');
  details.className = 'turn-details';
  details.setAttribute('data-turn-events', '');
  if (wasOpen) details.open = true;
  const summary = document.createElement('summary');
  summary.append(document.createTextNode('Events'));
  const chev = el('span', 'turn-details-chevron');
  chev.setAttribute('aria-hidden', 'true');
  summary.append(chev);
  const body = el('div', 'turn-details-body');
  const tool = t.tool_name || t.last_tool_name;
  if (tool) {
    const row = el('div', 'turn-tool-line');
    const target = t.tool_target || t.last_tool_target;
    row.textContent = target ? `${tool} · ${target}` : tool;
    body.append(row);
  }
  if (t.progress) {
    const row = el('div', 'turn-progress-line');
    row.textContent = t.progress;
    body.append(row);
  }
  if (t.mode || t.session_id) {
    const row = el('div', 'turn-id-line');
    const bits = [];
    if (t.surface) bits.push(t.surface);
    if (t.mode) bits.push(t.mode);
    if (t.session_id) bits.push(String(t.session_id).slice(0, 8));
    bits.push(`trn ${gen}`);
    row.textContent = bits.join(' · ');
    body.append(row);
  }
  const list = document.createElement('ol');
  list.className = 'turn-events';
  const events = Array.isArray(t.events) ? t.events : [];
  if (!events.length) {
    const li = el('li', 'turn-ev-empty');
    li.textContent = 'No structured milestones yet — surface may be opaque.';
    list.append(li);
  } else {
    for (const ev of events) {
      const li = document.createElement('li');
      const kind = el('span', 'turn-ev-kind');
      kind.textContent = (ev && ev.kind) || '';
      li.append(kind, document.createTextNode(` ${(ev && ev.summary) || ''}`));
      list.append(li);
    }
  }
  body.append(list);
  const tail = t.tail;
  if (tail && Array.isArray(tail.lines) && tail.lines.length) {
    const pre = document.createElement('pre');
    pre.className = 'turn-tail';
    pre.setAttribute('aria-label', 'sanitized native output');
    pre.textContent = tail.lines.join('\n');
    body.append(pre);
    if (tail.truncated) {
      const meta = el('div', 'turn-tail-meta');
      meta.textContent = `truncated · dropped ${tail.dropped || 0}`;
      body.append(meta);
    }
  }
  const jump = document.createElement('button');
  jump.type = 'button';
  jump.className = 'events-jump';
  jump.hidden = true;
  jump.setAttribute('aria-label', 'Jump to newest events');
  jump.textContent = '\u2193';
  details.append(summary, body, jump);
  poll.replaceChildren(anim, instrument, details);
}

function paintStop(btn, phase) {
  if (!btn) return;
  btn.classList.remove('stop-armed', 'stop-requesting');
  if (phase === 'armed') {
    btn.textContent = 'Stop turn?';
    btn.classList.add('stop-armed');
    btn.disabled = false;
    btn.setAttribute('aria-label', 'Stop turn?');
  } else if (phase === 'requesting') {
    btn.textContent = 'Stopping\u2026';
    btn.classList.add('stop-requesting');
    btn.disabled = true;
    btn.setAttribute('aria-label', 'Stopping\u2026');
  } else {
    btn.textContent = '\u25A0';
    btn.disabled = false;
    btn.setAttribute('aria-label', 'Stop turn');
  }
}

// Page-level arm, same survival rule as chat.html: the poll replaces the
// button, so the phase lives here and is painted onto whatever button is
// in the bubble now.
export function createStopArm({ now, stop }) {
  let state = { phase: 'rest', until: 0 };
  let timer = 0;
  const clock = now || (() => Date.now());

  function button() {
    return document.querySelector('#turn-poll .btn-stop-bubble');
  }

  function apply() {
    paintStop(button(), state.phase);
  }

  function clearTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = 0;
    }
  }

  function armTimer() {
    clearTimer();
    if (state.phase !== 'armed') return;
    const fire = () => {
      const t = clock();
      const next = reduceStop(state, 'tick', t);
      if (next.phase === 'armed') {
        timer = setTimeout(fire, Math.max(0, next.until - t));
        return;
      }
      timer = 0;
      state = next;
      apply();
    };
    timer = setTimeout(fire, Math.max(0, state.until - clock()));
  }

  async function onTap(btn) {
    const next = reduceStop(state, 'tap', clock());
    state = { phase: next.phase, until: next.until };
    apply();
    armTimer();
    if (!next.call) return;
    const gen = btn.getAttribute('data-generation') || '';
    const rid = btn.getAttribute('data-run-id') || '';
    try {
      const body = await stop({ generation: gen, run_id: rid });
      if (body && body.accepted) return;
      state = { phase: 'rest', until: 0 };
      const cur = button();
      if (cur) {
        if (body && body.generation) cur.setAttribute('data-generation', body.generation);
        if (body && body.run_id) cur.setAttribute('data-run-id', body.run_id);
      }
      apply();
    } catch {
      state = { phase: 'rest', until: 0 };
      apply();
    }
  }

  function bind(root) {
    const btn = root && root.querySelector('.btn-stop-bubble');
    if (!btn || btn.dataset.stopBound) return;
    btn.dataset.stopBound = '1';
    btn.addEventListener('click', () => { onTap(btn); });
  }

  return {
    bind,
    rearm: apply,
    reset() {
      clearTimer();
      state = reduceStop(state, 'reset', clock());
      apply();
    },
  };
}
