/* Bonsai harness front-end. A focused SPA: sessions, streaming chat, and a
   memory inspector. Talks to the /bonsai sub-app's own API, which drives Tacit's
   agent with memory always on. No assistant/brain/delegation/plan - this is a
   harness for a 16k model, so it surfaces the conversation and its memory. */
(function () {
  'use strict';

  const $ = (s) => document.querySelector(s);
  const el = (tag, cls, txt) => { const n = document.createElement(tag); if (cls) n.className = cls; if (txt != null) n.textContent = txt; return n; };
  const API = '/bonsai/api';

  const state = { sessions: [], current: null, settings: null, models: [], busy: false, abort: null };

  // ── api helpers ──────────────────────────────────────────────────────────
  async function jget(p) { const r = await fetch(API + p); return r.ok ? r.json() : null; }
  async function jsend(p, method, body) {
    const r = await fetch(API + p, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
    return r.ok ? r.json() : { ok: false, error: 'request failed' };
  }

  // ── minimal markdown (code fences, inline code, bold, links, lists) ──────
  function md(text) {
    const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const parts = String(text || '').split(/```/);
    let html = '';
    for (let i = 0; i < parts.length; i++) {
      if (i % 2 === 1) { // fenced block; first line may be a language
        const nl = parts[i].indexOf('\n');
        const code = nl >= 0 ? parts[i].slice(nl + 1) : parts[i];
        html += '<pre><code>' + esc(code.replace(/\n$/, '')) + '</code></pre>';
      } else {
        let t = esc(parts[i]);
        t = t.replace(/`([^`]+)`/g, '<code>$1</code>')
             .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
             .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
        html += t;
      }
    }
    return html;
  }

  // ── theme ────────────────────────────────────────────────────────────────
  function applyTheme(t) {
    document.documentElement.setAttribute('data-theme', t);
    try { localStorage.setItem('bonsai-theme', t); } catch (e) {}
  }

  // ── sessions ─────────────────────────────────────────────────────────────
  async function loadSessions() {
    const d = await jget('/sessions');
    state.sessions = (d && d.sessions) || [];
    renderSessions();
  }

  function renderSessions() {
    const list = $('#sessionList'); list.innerHTML = '';
    if (!state.sessions.length) { list.appendChild(el('div', 'empty', 'No sessions yet.')); return; }
    for (const s of state.sessions) {
      const row = el('div', 'session' + (state.current && s.id === state.current.id ? ' active' : ''));
      row.appendChild(el('div', 't', s.title || 'Untitled'));
      const meta = el('div', 'm');
      meta.appendChild(el('span', '', (s.messages || 0) + ' msgs'));
      const del = el('span', 'del', '✕'); del.title = 'Delete';
      del.addEventListener('click', (e) => { e.stopPropagation(); delSession(s.id); });
      meta.appendChild(del);
      row.appendChild(meta);
      row.addEventListener('click', () => openSession(s.id));
      list.appendChild(row);
    }
  }

  async function newSession() {
    const d = await jsend('/sessions', 'POST', { title: 'Bonsai session' });
    if (!d.ok) return;
    await loadSessions();
    openSession(d.session.id, d.session);
  }

  async function delSession(id) {
    await jsend('/sessions/' + encodeURIComponent(id), 'DELETE', {});
    if (state.current && state.current.id === id) { state.current = null; $('#messages').innerHTML = ''; renderMemory(null); }
    await loadSessions();
  }

  async function openSession(id, preloaded) {
    const d = preloaded ? { ok: true, session: preloaded } : await jget('/sessions/' + encodeURIComponent(id));
    if (!d || !d.ok) return;
    state.current = d.session;
    if (d.session.model) $('#model').value = d.session.model;
    if (d.session.thinking) $('#thinking').value = d.session.thinking;
    renderSessions();
    renderMessages(d.session.messages || []);
    refreshMemory();
  }

  function renderMessages(msgs) {
    const box = $('#messages'); box.innerHTML = '';
    for (const m of msgs) {
      if (m.role === 'user') addBubble('user', m.content);
      else if (m.role === 'assistant' && m.content) addBubble('bot', m.content);
    }
    box.scrollTop = box.scrollHeight;
  }

  function addBubble(role, text) {
    const box = $('#messages');
    const wrap = el('div', 'msg ' + role);
    wrap.appendChild(el('div', 'role', role === 'user' ? 'you' : 'bonsai'));
    const body = el('div', 'body'); body.innerHTML = md(text);
    wrap.appendChild(body);
    box.appendChild(wrap); box.scrollTop = box.scrollHeight;
    return body;
  }

  function addTool(name, status) {
    const box = $('#messages');
    const t = el('div', 'tool');
    t.innerHTML = '<span class="name">' + name + '</span> ' + (status || '');
    box.appendChild(t); box.scrollTop = box.scrollHeight;
    return t;
  }

  function addReasoning(delta) {
    const box = $('#messages');
    let r = box.lastElementChild;
    if (!r || !r.classList.contains('reasoning')) { r = el('div', 'reasoning'); box.appendChild(r); }
    r.textContent += delta; box.scrollTop = box.scrollHeight;
  }

  // ── turn (SSE) ───────────────────────────────────────────────────────────
  async function send() {
    if (state.busy) return;
    const text = $('#input').value.trim();
    if (!text) return;
    // New-user guard: nothing to run on. Point at the fix instead of failing deep
    // in a stream the user cannot cancel.
    const model = $('#model').value;
    if (!model && !state.models.length) {
      showHint('No model is configured yet. Add a provider and model in Tacit Settings, then pick it in the model list above.');
      return;
    }
    if (!state.current) { await newSession(); }
    $('#input').value = ''; autosize();
    addBubble('user', text);
    setBusy(true);
    let botBody = null;
    const thinking = $('#thinking').value;
    state.abort = new AbortController();

    try {
      const resp = await fetch(API + '/turn', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        signal: state.abort.signal,
        body: JSON.stringify({ session: state.current.id, text, model, thinking })
      });
      if (!resp.ok) {
        let msg = 'request failed';
        try { msg = (await resp.json()).error || msg; } catch (e) {}
        addBubble('bot', 'ERROR: ' + msg);
        return;
      }
      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const frame = buf.slice(0, idx); buf = buf.slice(idx + 2);
          const line = frame.split('\n').find((l) => l.startsWith('data:'));
          if (!line) continue;
          let ev; try { ev = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
          handleEvent(ev, () => (botBody || (botBody = addBubble('bot', ''))));
        }
      }
    } catch (e) {
      if (e.name !== 'AbortError') addBubble('bot', 'ERROR: ' + e.message);
    } finally {
      setBusy(false);
      await loadSessions(); refreshMemory();
    }
  }

  // One place flips the composer between Send and Stop, so the two can never
  // disagree about whether a turn is in flight.
  function setBusy(on) {
    state.busy = on;
    $('#send').hidden = on;
    $('#stop').hidden = !on;
    $('#input').disabled = on;
  }

  async function cancel() {
    if (!state.busy) return;
    // Tell the server to stop the run_turn loop, then drop the stream. The
    // server flag interrupts between steps; aborting the fetch ends the SSE now.
    if (state.current) { try { await jsend('/cancel/' + encodeURIComponent(state.current.id), 'POST', {}); } catch (e) {} }
    if (state.abort) { try { state.abort.abort(); } catch (e) {} }
    addSys('cancelled');
    setBusy(false);
  }

  function addSys(text) {
    const box = $('#messages');
    box.appendChild(el('div', 'sysnote', text));
    box.scrollTop = box.scrollHeight;
  }

  function showHint(text) {
    const box = $('#messages');
    const h = el('div', 'sysnote', text);
    h.style.color = 'var(--warn)';
    box.appendChild(h); box.scrollTop = box.scrollHeight;
  }

  function handleEvent(ev, getBot) {
    switch (ev.type) {
      case 'text': getBot().innerHTML = md((getBot()._raw = (getBot()._raw || '') + (ev.delta || ''))); break;
      case 'reason': addReasoning(ev.delta || ''); break;
      case 'tool_start': addTool(ev.name || ev.tool || 'tool', 'running…'); break;
      case 'tool_end': { const box = $('#messages'); const t = box.querySelector('.tool:last-of-type'); if (t) t.innerHTML += ' ✓'; break; }
      case 'error': addBubble('bot', 'ERROR: ' + (ev.message || 'unknown')); break;
      case 'turn_end': if (ev.memory) renderMemory(ev.memory); break;
      default: break;
    }
    $('#messages').scrollTop = $('#messages').scrollHeight;
  }

  // ── memory inspector ─────────────────────────────────────────────────────
  async function refreshMemory() {
    if (!state.current) { renderMemory(null); return; }
    const d = await jget('/memory/' + encodeURIComponent(state.current.id));
    renderMemory(d && d.report);
  }

  function renderMemory(rep) {
    const body = $('#memBody'); body.innerHTML = '';
    const badge = $('#memBadge');
    if (!rep) { body.appendChild(el('p', 'empty', 'Select or start a session.')); badge.textContent = 'memory idle'; badge.className = 'pill'; $('#capsule').hidden = true; return; }
    badge.textContent = 'memory on'; badge.className = 'pill on';
    const c = rep.counts || {};
    // capsule strip: the 16k working window vs how much memory was paged in
    const cap = $('#capsule');
    const paged = (rep.last_retrieval && rep.last_retrieval.tokens) || 0;
    cap.hidden = false;
    cap.innerHTML = '16k window · <b>' + paged + '</b>/' + (rep.budget || 0) +
      ' tok memory paged · ' + (rep.active_facts || 0) + ' facts live · ' +
      (c.events || 0) + ' events stored';

    // overview + budget
    const ov = el('div', 'card');
    ov.appendChild(el('h3', '', 'Store'));
    const g = el('div', 'stat-grid');
    const rows = [['events', c.events], ['facts', (rep.active_facts || 0) + ' / ' + (c.facts || 0)],
                  ['archived', rep.archived_facts], ['superseded', rep.superseded_facts],
                  ['entities', c.entities], ['summaries', c.summaries],
                  ['transcript', (rep.transcript_tokens || 0) + ' tok']];
    for (const [k, v] of rows) { g.appendChild(el('span', 'k', k)); g.appendChild(el('span', 'v', String(v))); }
    ov.appendChild(g);
    const budget = rep.budget || 0;
    const used = (rep.last_retrieval && rep.last_retrieval.tokens) || 0;
    const bwrap = el('div', ''); bwrap.appendChild(el('div', 'meter-cap', 'inject budget'));
    const bar = el('div', 'meter'); const fill = el('i'); fill.style.width = Math.min(100, budget ? (used / budget * 100) : 0) + '%';
    bar.appendChild(fill); bwrap.appendChild(bar);
    bwrap.appendChild(el('div', 'meter-cap', used + ' / ' + budget + ' tokens last retrieval'));
    ov.appendChild(bwrap);
    body.appendChild(ov);

    // task state
    const ts = rep.task_state || [];
    if (ts.length) {
      const card = el('div', 'card'); card.appendChild(el('h3', '', 'Task state'));
      for (const r of ts.slice(0, 8)) { const d = el('div', 'fact'); d.appendChild(el('span', 'kind', r.key)); d.appendChild(el('span', '', r.value)); card.appendChild(d); }
      body.appendChild(card);
    }

    // recall / remember
    const act = el('div', 'card'); act.appendChild(el('h3', '', 'Query memory'));
    const inp = el('input'); inp.placeholder = 'recall…'; inp.type = 'text';
    const rbtn = el('button', '', 'Recall'); const mbtn = el('button', '', 'Maintain');
    const hits = el('div', '');
    rbtn.addEventListener('click', async () => {
      const d = await jsend('/memory/' + encodeURIComponent(state.current.id) + '/recall', 'POST', { query: inp.value });
      hits.innerHTML = '';
      for (const h of (d.hits || [])) { const f = el('div', 'fact'); f.appendChild(el('span', 'kind', h.kind)); f.appendChild(el('span', '', h.text)); f.appendChild(el('span', 'sal', (h.salience || 0).toFixed(1))); hits.appendChild(f); }
      if (!(d.hits || []).length) hits.appendChild(el('p', 'empty', 'no matches'));
    });
    mbtn.addEventListener('click', async () => { await jsend('/memory/' + encodeURIComponent(state.current.id) + '/maintain', 'POST', {}); refreshMemory(); });
    const row = el('div', 'insp-actions'); row.appendChild(inp); row.appendChild(rbtn); row.appendChild(mbtn);
    act.appendChild(row); act.appendChild(hits);
    body.appendChild(act);

    // last retrieval provenance
    if (rep.last_retrieval) {
      const card = el('div', 'card'); card.appendChild(el('h3', '', 'Last retrieval'));
      card.appendChild(el('div', 'retr', 'tiers: ' + (rep.last_retrieval.tiers || '—')));
      card.appendChild(el('div', 'retr', 'facts ' + (rep.last_retrieval.used_facts || 0) + ' · events ' + (rep.last_retrieval.used_events || 0) + ' · ' + (rep.last_retrieval.tokens || 0) + ' tok'));
      body.appendChild(card);
    }
  }

  // ── settings ─────────────────────────────────────────────────────────────
  function openSettings() {
    const s = state.settings || {};
    $('#setTheme').value = s.theme || 'dark';
    $('#setBudget').value = s.memoryBudget || 900;
    fillSelect($('#setModel'), state.models, s.model);
    fillSelect($('#setThinking'), (state.thinkingLevels || []).map((t) => ({ id: t, name: t })), s.thinking);
    $('#settingsModal').hidden = false;
  }
  async function saveSettings() {
    const patch = { theme: $('#setTheme').value, model: $('#setModel').value,
                    thinking: $('#setThinking').value, memoryBudget: parseInt($('#setBudget').value || '900', 10) };
    const d = await jsend('/settings', 'PUT', patch);
    if (d.ok) { state.settings = d.settings; applyTheme(d.settings.theme); syncTopbar(); }
    $('#settingsModal').hidden = true;
  }
  function fillSelect(sel, items, val) {
    sel.innerHTML = '';
    sel.appendChild(new Option('— default —', ''));
    for (const m of items) sel.appendChild(new Option(m.name + (m.contextWindow ? ' (' + Math.round(m.contextWindow / 1000) + 'k)' : ''), m.id));
    if (val) sel.value = val;
  }
  function syncTopbar() {
    const s = state.settings || {};
    if (s.model && !state.current) $('#model').value = s.model;
    if (s.thinking) $('#thinking').value = s.thinking;
  }

  // ── composer autosize ────────────────────────────────────────────────────
  function autosize() { const t = $('#input'); t.style.height = 'auto'; t.style.height = Math.min(200, t.scrollHeight) + 'px'; }

  // ── thinking levels (per model, discovered from the model) ───────────────
  async function loadThinking(model, keep) {
    const d = await jget('/thinking' + (model ? '?model=' + encodeURIComponent(model) : ''));
    let levels = (d && d.levels) || ['default'];
    state.thinkingLevels = levels;
    const sel = $('#thinking');
    sel.innerHTML = '';
    for (const t of levels) sel.appendChild(new Option(t, t));
    // keep the current pick if the model supports it, else the model's default,
    // else 'default' (send nothing). Never leave a level the model would reject.
    const want = keep && levels.includes(keep) ? keep
               : (d && d.default && levels.includes(d.default)) ? d.default
               : (levels.includes('high') ? 'high' : levels[0]);
    sel.value = want;
    return sel.value;
  }

  // ── boot ─────────────────────────────────────────────────────────────────
  async function boot() {
    applyTheme(localStorage.getItem('bonsai-theme') || 'dark');
    const [ms, st] = await Promise.all([jget('/models'), jget('/settings')]);
    state.models = (ms && ms.models) || [];
    state.settings = (st && st.settings) || {};
    fillSelect($('#model'), state.models, state.settings.model);
    await loadThinking(state.settings.model, state.settings.thinking);
    applyTheme(state.settings.theme || 'dark');

    $('#newSession').addEventListener('click', newSession);
    $('#send').addEventListener('click', send);
    $('#stop').addEventListener('click', cancel);
    $('#input').addEventListener('input', autosize);
    $('#input').addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
    $('#themeBtn').addEventListener('click', () => {
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      applyTheme(next); jsend('/settings', 'PUT', { theme: next });
    });
    $('#settingsBtn').addEventListener('click', openSettings);
    const closeSettings = () => { $('#settingsModal').hidden = true; };
    $('#cancelSettings').addEventListener('click', closeSettings);
    $('#closeSettings').addEventListener('click', closeSettings);
    // click the backdrop (not the card) to dismiss
    $('#settingsModal').addEventListener('click', (e) => { if (e.target.id === 'settingsModal') closeSettings(); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeSettings(); });
    $('#saveSettings').addEventListener('click', saveSettings);
    $('#refreshMem').addEventListener('click', refreshMemory);
    $('#model').addEventListener('change', async () => {
      const lv = await loadThinking($('#model').value, null);
      if (state.current) jsend('/sessions/' + encodeURIComponent(state.current.id), 'PATCH', { model: $('#model').value, thinking: lv });
    });
    $('#thinking').addEventListener('change', () => { if (state.current) jsend('/sessions/' + encodeURIComponent(state.current.id), 'PATCH', { thinking: $('#thinking').value }); });

    await loadSessions();
    if (state.sessions.length) openSession(state.sessions[0].id);
    // New-user guidance: say what to do first instead of showing a blank pane.
    if (!state.models.length) {
      showHint('No model is configured yet. Add a provider and model in Tacit Settings, then pick it in the model list above.');
    } else if (!state.sessions.length) {
      showHint('Start a new session, or just type below — Bonsai remembers the whole session even though its window is only 16k.');
    }
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
