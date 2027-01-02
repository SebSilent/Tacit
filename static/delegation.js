/**
 * The Delegation panel: what sub-agents and research are doing, live.
 *
 * Each sub-agent/research gets its own expandable card showing the full trace:
 * thinking (reason), tool calls with args/results, and text output.
 */
(function () {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  let models = [];
  let delegateModel = '';
  // Per-session (plan item 3): cards are stored per session and the panel
  // renders only the active session's. Key is `sid + '\n' + delegation key`,
  // so two sessions delegating the same call id never cross-report.
  let cards = new Map();
  let order = [];            // insertion order of keys
  let settingsOpen = false;
  let activeSid = '';        // which session's cards are on show

  const sid = () => (window.Tacit && window.Tacit.getSid ? window.Tacit.getSid() : '');
  const keyFor = (k) => sid() + '\n' + k;

  async function api(path, opts) {
    const r = await fetch(path, Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts));
    try { return await r.json(); } catch (e) { return { ok: false, error: 'bad response' }; }
  }
  const post = (p, body) => api(p, { method: 'POST', body: JSON.stringify(body || {}) });

  function toast(text, isErr) {
    if (window.Tacit && window.Tacit.toast) window.Tacit.toast(text, isErr);
  }

  // ── rendering ──────────────────────────────────────────────────────────
  function renderMessages() {
    const box = $('#dgMessages');
    if (!box) return;
    // Only this session's cards are on show. Other sessions' delegations
    // exist in their own keys and are rendered when their session is active.
    const mine = order.filter((k) => k.startsWith(sid() + '\n'));
    if (!mine.length) {
      box.innerHTML = '<div class="as-empty">Nothing is running. When the agent delegates to a ' +
        'sub-agent or calls research, what those are doing shows up here, live.<br><br>' +
        '<span class="as-note">Sub-agents run in their own context; only their report reaches ' +
        'the transcript.</span></div>';
      return;
    }
    // Every event re-renders the whole card set, so anything the person has
    // *done* to a card (expanded its trace) has to live on the card object or
    // it is lost on the next one. With research ticking once a second, a trace
    // that collapses under the reader is the failure mode here.
    box.innerHTML = mine.map((k) => {
      const c = cards.get(k);
      const age = Math.max(0, Math.round((Date.now() - (c.ts || 0)) / 1000));
      const traceHtml = renderTrace(c.trace || []);
      const open = !!c.expanded;
      return `
      <div class="card dg-card ${c.state || 'active'}" data-key="${esc(k)}" data-ts="${c.ts || 0}">
        <div class="card-head">
          <span class="dg-dot"></span>
          <span class="dg-label">${esc(c.label || k)}</span>
          <span class="dg-age">${age}s</span>
          <button class="dg-toggle" title="Expand/collapse" aria-expanded="${open ? 'true' : 'false'}">
            ${icon('chevron', 'dg-caret')}
          </button>
        </div>
        <div class="dg-activity">${esc(c.activity || 'working…')}</div>
        ${c.budget ? `<div class="dg-budget">${esc(budgetLine(c.budget))}</div>` : ''}
        <div class="dg-trace"${open ? '' : ' hidden'}>${traceHtml}</div>
      </div>`;
    }).join('');

    // Attach toggle handlers
    box.querySelectorAll('.dg-toggle').forEach((btn) => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const card = btn.closest('.dg-card');
        const trace = card?.querySelector('.dg-trace');
        const expanded = trace && !trace.hidden;
        if (trace) {
          trace.hidden = expanded;
          // The arrow turns from the attribute, not from a style written here: the
          // element already states its own expanded state, and a second copy of it in an
          // inline transform is the thing that disagrees after a re-render.
          btn.setAttribute('aria-expanded', expanded ? 'false' : 'true');
        }
        const c = cards.get(card.getAttribute('data-key'));
        if (c) c.expanded = !expanded;
      });
    });
  }

  // Rendered from the budget the backend sent with the first note, never from a
  // constant copied into this file: the numbers a person reads have to be the
  // numbers the run enforces, and `config` is the only place they live.
  function budgetLine(b) {
    const bits = [];
    if (b.aspects) bits.push('up to ' + b.aspects + ' aspects');
    if (b.steps) bits.push(b.steps + ' steps each');
    if (b.cap_s) bits.push(b.cap_s + 's cap');
    return bits.join(' · ');
  }

  function renderTrace(trace) {
    if (!trace.length) return '<div class="dg-empty">working…</div>';
    return trace.map((ev) => {
      if (ev.type === 'reason') {
        return `<div class="dg-reason">${esc(ev.delta || '')}</div>`;
      }
      if (ev.type === 'tool_start') {
        const args = ev.args ? `<pre class="dg-args">${esc(JSON.stringify(ev.args, null, 2))}</pre>` : '';
        return `<div class="dg-tool"><span class="dg-tool-name">${icon('arrow', 'dg-tool-ic')}${esc(ev.name || 'tool')}</span>${args}</div>`;
      }
      if (ev.type === 'tool_end') {
        const status = icon(ev.is_error ? 'close' : 'check');
        const result = ev.result ? `<pre class="dg-result">${esc(String(ev.result).slice(0, 2000))}</pre>` : '';
        return `<div class="dg-tool ${ev.is_error ? 'dg-tool-err' : ''}"><span class="dg-tool-name">${status}${esc(ev.name || 'tool')}</span>${result}</div>`;
      }
      if (ev.type === 'text') {
        return `<div class="dg-text">${esc(ev.delta || '')}</div>`;
      }
      if (ev.type === 'notify') {
        return `<div class="dg-notify">${esc(ev.message || '')}</div>`;
      }
      return '';
    }).join('');
  }

  function renderSettings() {
    const box = $('#dgSettings');
    if (!box) return;
    const providers = [];
    models.forEach((m) => { if (!providers.includes(m.provider)) providers.push(m.provider); });
    const chosen = models.find((m) => m.id === delegateModel) || null;
    const provider = (chosen && chosen.provider) || providers[0] || '';
    const providerModels = models.filter((m) => m.provider === provider);
    const opt = (v, label, on) =>
      `<option value="${esc(v)}"${on ? ' selected' : ''}>${esc(label)}</option>`;
    box.innerHTML = `
      <div class="as-group">Model for sub-agents & research</div>
      <div class="as-row as-pickers">
        <select class="ctl-select as-sel" data-set="provider">
          <option value="">(session model)</option>
          ${providers.map((p) => opt(p, p, p === provider && !!delegateModel)).join('')}
        </select>
        <select class="ctl-select as-sel" data-set="model">
          <option value="">(session model)</option>
          ${providerModels.map((m) => opt(m.id, m.name || m.id, m.id === delegateModel)).join('')}
        </select>
      </div>`;
    box.querySelectorAll('[data-set]').forEach((el) => {
      el.addEventListener('change', async () => {
        if (el.dataset.set === 'provider') {
          const first = models.find((m) => m.provider === el.value);
          await save({ delegate_model: first ? first.id : '' });
          return;
        }
        await save({ delegate_model: el.value });
      });
    });
  }

  async function save(patch) {
    const d = await post('/api/harness/delegate-model', patch);
    if (!d.ok) { toast(d.error || 'could not save that', true); return; }
    delegateModel = d.delegate_model || '';
    renderSettings();
    toast(delegateModel ? 'delegation model: ' + delegateModel
                        : 'delegation runs on the session model');
  }

  async function load() {
    const d = await api('/api/harness/delegate-model');
    if (d.ok) {
      models = d.models || [];
      delegateModel = d.delegate_model || '';
      renderSettings();
    }
  }

  // ── the socket's delegation_activity events ────────────────────────────
  function handle(m) {
    // One card per sub-agent call id, namespaced by session (plan item 3):
    // the events carry their sid, and a card from session B must never
    // render while session A is on screen.
    const parentId = m.parent_call_id || '';
    const local = m.research ? ('research:' + (m.aspect || 'general'))
                             : ('call:' + (parentId || m.id || m.name || 'x'));
    const key = keyFor(local);
    const label = m.research
      ? ('research · ' + (m.aspect || 'general'))
      : ('sub-agent ' + String(parentId || m.id || '').slice(0, 8));
    let activity = '';
    let isDone = false;
    if (m.type === 'tool_start') {
      activity = 'running ' + (m.name || 'tool');
    } else if (m.type === 'tool_end') {
      activity = (m.is_error ? 'failed ' : 'done ') + (m.name || '');
    } else if (m.type === 'reason') {
      activity = 'thinking…';
    } else if (m.type === 'text') {
      // Sub-agent finishes with a text event (the report). Show a snippet.
      const delta = m.delta || '';
      if (delta.trim()) {
        activity = delta.slice(0, 80).replace(/\n/g, ' ') + (delta.length > 80 ? '…' : '');
        // If this looks like a substantial final report, mark done.
        // Heuristic: non-trivial text after we've seen some tool activity.
        const existing = cards.get(key);
        const hadTools = existing && existing.trace && existing.trace.some(e => e.type === 'tool_start');
        if (hadTools && delta.length > 100) isDone = true;
      }
    } else if (m.message) {
      activity = m.message;
      // Explicit completion notify from backend
      if (m.message && (m.message.includes('complete') || m.message.includes('finished'))) {
        isDone = true;
      }
    }
    const existing = cards.get(key);
    const trace = (existing && existing.trace) || [];
    // A heartbeat tick is a timer, not history. It has to reach the card, that
    // is the whole point of sending it, without piling up to 240 invisible
    // entries onto the trace of a run that hits its cap.
    if (m.type !== 'tool_progress') trace.push(m);
    // Determine done state: explicit done flag, or tool_end without error,
    // or a substantial text event after tool activity.
    let state = 'active';
    if (isDone) state = 'done';
    else if (m.type === 'tool_end' && !m.is_error) state = 'done';
    else if (existing && existing.state === 'done') state = 'done'; // sticky once done
    cards.set(key, {
      label: label || (existing && existing.label) || key,
      activity: activity || (existing && existing.activity) || 'working…',
      state: state,
      // How long this card has existed. Refreshing `ts` on every event pinned
      // every busy card to "0s", which is the one number the person waiting on
      // this run came here to read.
      ts: (existing && existing.ts) || Date.now(),
      budget: m.budget || (existing && existing.budget) || null,
      // Set from the card, not from the DOM: the next event rebuilds this node.
      expanded: existing ? !!existing.expanded : false,
      trace: trace,
    });
    if (!order.includes(key)) order.push(key);
    if (order.length > 12) {           // bounded: a panel, not a transcript
      const drop = order.shift();
      cards.delete(drop);
    }
    renderMessages();
  }

  function clear() {
    // Clearing means this session's cards, not every session's: the panel is
    // per-session, and so is its clear action.
    const prefix = sid() + '\n';
    for (const k of [...order]) {
      if (k.startsWith(prefix)) { cards.delete(k); order.splice(order.indexOf(k), 1); }
    }
    renderMessages();
  }

  // ── the age keeps moving even when nothing is arriving ─────────────────
  // Research ticks once a second on its own, but a `task` sub-agent sitting in a
  // ninety-second build emits nothing at all, and a card frozen at "0s" looks
  // exactly like a dead one. Text-only update on purpose: rebuilding innerHTML
  // here would close the trace the reader is currently looking at.
  function tickAges() {
    if (!isOpen()) return;
    document.querySelectorAll('.dg-card').forEach((el) => {
      const ts = Number(el.getAttribute('data-ts') || 0);
      if (!ts) return;
      const out = el.querySelector('.dg-age');
      if (out) out.textContent = Math.max(0, Math.round((Date.now() - ts) / 1000)) + 's';
    });
  }

  // ── auto-open on launch ────────────────────────────────────────────────
  function isOpen() {
    const panel = $('#dgPanel');
    return !!(panel && panel.classList.contains('open'));
  }

  function openPanel() {
    const panel = $('#dgPanel');
    if (!panel || panel.classList.contains('open')) return;
    panel.classList.add('open');
    const btn = $('#dgToggle');
    if (btn) btn.classList.add('on');
    try { localStorage.setItem('tacit.delegationOpen', '1'); } catch (e) { /* ignore */ }
    load();
  }

  // A delegation launches when the main transcript draws its tool card: the
  // `task` and `research` tool_start events arrive before any sub-agent has run
  // a step, so the panel is open before the first delegation_activity lands.
  // app.js calls this from its tool_start handler.
  function maybeLaunch(name) {
    if (name === 'task' || name === 'research') openPanel();
  }

  // The panel follows the session: switching sessions swaps the card set.
  function sessionChanged(newSid) {
    if (newSid === activeSid) return;
    activeSid = newSid;
    renderMessages();
  }

  // ── wiring ─────────────────────────────────────────────────────────────
  function install() {
    const panel = $('#dgPanel');
    if (!panel) return;
    $('#dgClose').addEventListener('click', togglePanel);
    $('#dgToggle').addEventListener('click', togglePanel);
    $('#dgSettingsBtn').addEventListener('click', () => {
      const box = $('#dgSettingsWrap');
      if (box) {
        box.hidden = !box.hidden;
        settingsOpen = !box.hidden;
        if (settingsOpen) load();
      }
    });
    renderMessages();
    setInterval(tickAges, 1000);   // install() has already returned if the panel is not here
  }

  function togglePanel() {
    const panel = $('#dgPanel');
    if (!panel) return;
    panel.classList.toggle('open');
    const open = panel.classList.contains('open');
    try { localStorage.setItem('tacit.delegationOpen', open ? '1' : '0'); } catch (e) { /* ignore */ }
    const btn = $('#dgToggle');
    if (btn) btn.classList.toggle('on', open);
    if (open) load();
  }

  install();
  try {
    if (localStorage.getItem('tacit.delegationOpen') === '1') {
      const panel = $('#dgPanel');
      if (panel) {
        panel.classList.add('open');
        const btn = $('#dgToggle');
        if (btn) btn.classList.add('on');
      }
    }
  } catch (e) { /* ignore */ }

  window.TacitDelegation = { handle, clear, togglePanel, load, maybeLaunch, sessionChanged };
})();