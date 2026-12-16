/* Bonsai memory console.
   A focused SPA over the /bonsai API: isolated sessions, streaming turns, and
   inspectable session-episodic memory. No assistant, autonomy, brain, delegation,
   or plan mode. The backend contract is unchanged; this file owns the chrome. */
(function () {
  'use strict';

  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => Array.from(root.querySelectorAll(s));
  const API = '/bonsai/api';
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  const svg = (name, cls = 'icon') => {
    const node = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    node.setAttribute('class', cls);
    node.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', '#i-' + name);
    node.appendChild(use);
    return node;
  };
  const esc = (value) => String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
  const clamp = (n, min, max) => Math.max(min, Math.min(max, n));
  const fmtInt = (n) => Number(n || 0).toLocaleString();
  const fmtTok = (n) => {
    n = Number(n || 0);
    if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
    if (n >= 1000) return (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k';
    return String(Math.round(n));
  };
  const fmtTime = (ts) => {
    if (!ts) return '';
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  };
  const fmtDate = (ts) => {
    if (!ts) return 'never';
    return new Date(Number(ts) * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
  };
  const fmtRelative = (ts) => {
    if (!ts) return 'just now';
    const seconds = Math.max(0, (Date.now() - Number(ts) * 1000) / 1000);
    if (seconds < 45) return 'now';
    if (seconds < 3600) return Math.round(seconds / 60) + 'm';
    if (seconds < 86400) return Math.round(seconds / 3600) + 'h';
    if (seconds < 604800) return Math.round(seconds / 86400) + 'd';
    return new Date(Number(ts) * 1000).toLocaleDateString([], { month: 'short', day: 'numeric' });
  };
  const shortModel = (ref) => {
    const found = state.models.find((m) => m.id === ref);
    if (found) return found.name || found.id;
    return String(ref || '').split('/').pop() || 'No model selected';
  };

  // The same palette names as Tacit, with a migration for the first Bonsai UI.
  const THEMES = [
    { id: 'graphite', name: 'Graphite', tone: 'dark', hint: 'warm graphite · petrol' },
    { id: 'verdigris', name: 'Verdigris', tone: 'dark', hint: 'grey-green · copper' },
    { id: 'mono', name: 'Mono', tone: 'dark', hint: 'greyscale · status colour' },
    { id: 'amethyst', name: 'Amethyst', tone: 'dark', hint: 'plum · iris' },
    { id: 'nocturne', name: 'Nocturne', tone: 'dark', hint: 'indigo-slate · brass' },
    { id: 'lagoon', name: 'Lagoon', tone: 'dark', hint: 'teal-slate · cyan' },
    { id: 'rosewood', name: 'Rosewood', tone: 'dark', hint: 'plum-rose · mauve' },
    { id: 'absinthe', name: 'Absinthe', tone: 'dark', hint: 'green-slate · chartreuse' },
    { id: 'iris', name: 'Iris', tone: 'dark', hint: 'cool neutral · violet-blue' },
    { id: 'slate', name: 'Slate', tone: 'dark', hint: 'mid-tone grey · ice blue' },
    { id: 'oxide', name: 'Oxide', tone: 'dark', hint: 'iron · chalk' },
    { id: 'kinpaku-dark', name: 'Kinpaku dark', tone: 'dark', hint: 'black lacquer · gold' },
    { id: 'contrast', name: 'Contrast', tone: 'dark', hint: 'AAA · white on black' },
    { id: 'vellum', name: 'Vellum', tone: 'light', hint: 'warm paper · ultramarine' },
    { id: 'signal', name: 'Signal', tone: 'light', hint: 'cool white · chart colour' },
    { id: 'celadon', name: 'Celadon', tone: 'light', hint: 'jade glaze · deep teal' },
    { id: 'frost', name: 'Frost', tone: 'light', hint: 'blue-white · deep cyan' },
    { id: 'monotype', name: 'Monotype', tone: 'light', hint: 'neutral light · ink' },
    { id: 'foxglove', name: 'Foxglove', tone: 'light', hint: 'warm light · plum' },
    { id: 'sorrel', name: 'Sorrel', tone: 'light', hint: 'pale clay · indigo' },
    { id: 'kinpaku', name: 'Kinpaku', tone: 'light', hint: 'gold paper · patina' },
    { id: 'contrast-light', name: 'Contrast light', tone: 'light', hint: 'AAA · black on white' },
  ];
  const themeById = (id) => THEMES.find((t) => t.id === id);
  const resolveTheme = (id) => themeById(id) ? id : ({ dark: 'graphite', light: 'vellum' }[id] || 'graphite');

  const state = {
    sessions: [], current: null, settings: {}, models: [], thinkingLevels: ['default'],
    busy: false, abort: null, memory: null, memoryTab: 'overview', recall: { query: '', hits: null },
    sessionFilter: '', stickToBottom: true, turn: null, usage: { input: 0, output: 0 },
    inspectorOpen: localStorage.getItem('bonsai.inspector') !== 'closed',
    sidebarOpen: false, settingsTab: 'appearance', draftTheme: null, draftDensity: null,
    themeBeforeSettings: null, density: localStorage.getItem('bonsai.density') || 'default', confirmAction: null,
  };

  // ── small infrastructure ────────────────────────────────────────────────
  async function request(path, options = {}) {
    let response;
    try {
      response = await fetch(API + path, options);
    } catch (error) {
      return { ok: false, error: error.message || 'network error' };
    }
    let data = null;
    try { data = await response.json(); } catch (e) { data = null; }
    if (!response.ok) return { ok: false, error: (data && data.error) || ('HTTP ' + response.status) };
    return data || { ok: true };
  }
  const jget = (path) => request(path);
  const jsend = (path, method, body) => request(path, {
    method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}),
  });

  function toast(message, kind = 'info', duration = 3600) {
    const region = $('#toastRegion');
    const item = el('div', 'toast ' + kind);
    item.appendChild(svg(kind === 'error' ? 'info' : kind === 'success' ? 'check' : 'info'));
    item.appendChild(el('span', '', message));
    region.appendChild(item);
    const timer = setTimeout(() => item.remove(), duration);
    item.addEventListener('click', () => { clearTimeout(timer); item.remove(); });
  }

  function applyTheme(id, persist = true) {
    const theme = resolveTheme(id);
    document.documentElement.dataset.theme = theme;
    if (persist) {
      try { localStorage.setItem('bonsai-theme', theme); } catch (e) { /* private mode */ }
    }
    return theme;
  }
  function applyDensity(id, persist = true) {
    const density = ['compact', 'roomy'].includes(id) ? id : 'default';
    state.density = density;
    if (density === 'default') delete document.documentElement.dataset.density;
    else document.documentElement.dataset.density = density;
    if (persist) {
      try { localStorage.setItem('bonsai.density', density); } catch (e) { /* private mode */ }
    }
    $$('#densitySeg button').forEach((b) => b.classList.toggle('active', b.dataset.dens === density));
    return density;
  }

  function copyText(text, button) {
    const done = () => {
      if (!button) return;
      const old = button.textContent;
      button.textContent = 'Copied';
      setTimeout(() => { button.textContent = old; }, 1300);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
    } else fallbackCopy(text, done);
  }
  function fallbackCopy(text, done) {
    const area = el('textarea');
    area.value = text; area.style.position = 'fixed'; area.style.opacity = '0';
    document.body.appendChild(area); area.select();
    try { document.execCommand('copy'); done(); } catch (e) { toast('Copy is unavailable in this browser.', 'error'); }
    area.remove();
  }

  // Prefer Tacit's tested renderer when mounted under the parent server. The
  // fallback keeps the standalone harness usable without weakening escaping.
  function markdown(text) {
    if (window.TacitMarkdown && typeof window.TacitMarkdown.md === 'function') {
      return window.TacitMarkdown.md(String(text == null ? '' : text));
    }
    const source = String(text == null ? '' : text);
    const blocks = [];
    let rendered = source.replace(/```(\w*)\n?([\s\S]*?)```/g, (_, lang, code) => {
      const i = blocks.length; blocks.push({ lang, code }); return `\x00CODE${i}\x00`;
    });
    rendered = esc(rendered)
      .replace(/^### (.*)$/gm, '<h3>$1</h3>').replace(/^## (.*)$/gm, '<h2>$1</h2>').replace(/^# (.*)$/gm, '<h1>$1</h1>')
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>').replace(/`([^`\n]+)`/g, '<code>$1</code>')
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    rendered = rendered.split(/\n{2,}/).map((p) => /^\x00CODE\d+\x00$/.test(p.trim()) ? p : '<p>' + p.replace(/\n/g, '<br>') + '</p>').join('\n');
    return rendered.replace(/\x00CODE(\d+)\x00/g, (_, i) => {
      const b = blocks[+i];
      return '<div class="code-block"><div class="code-head"><span>' + esc(b.lang || 'code') + '</span><button class="copy-btn">Copy</button></div><pre><code>' + esc(b.code.replace(/\n$/, '')) + '</code></pre></div>';
    });
  }

  // ── sessions and top bar ──────────────────────────────────────────────────
  async function loadSessions() {
    const data = await jget('/sessions');
    if (!data.ok) { toast(data.error || 'Could not load sessions.', 'error'); return; }
    state.sessions = data.sessions || [];
    renderSessions();
  }

  function renderSessions() {
    const list = $('#sessionList');
    list.innerHTML = '';
    const query = state.sessionFilter.trim().toLowerCase();
    const rows = state.sessions.filter((s) => !query || (s.title || '').toLowerCase().includes(query) || shortModel(s.model).toLowerCase().includes(query));
    $('#sessionCount').textContent = String(state.sessions.length);
    if (!rows.length) {
      list.appendChild(el('div', 'session-empty', query ? 'No sessions match that filter.' : 'No sessions yet. Start one and give Bonsai something worth remembering.'));
      return;
    }
    for (const session of rows) {
      const row = el('div', 'session-item' + (state.current && session.id === state.current.id ? ' active' : '') + (state.busy && state.current && session.id === state.current.id ? ' working' : ''));
      row.setAttribute('role', 'button'); row.tabIndex = 0;
      row.setAttribute('aria-label', 'Open ' + (session.title || 'session'));
      row.appendChild(el('span', 's-dot'));
      const main = el('div', 's-main');
      main.appendChild(el('span', 's-title', session.title || 'Untitled session'));
      const meta = el('div', 's-meta');
      meta.appendChild(el('span', '', (session.messages || 0) + ' msgs'));
      meta.appendChild(el('span', 'sep', '·'));
      meta.appendChild(el('span', '', fmtRelative(session.updated)));
      main.appendChild(meta); row.appendChild(main);
      const del = el('button', 's-del'); del.title = 'Delete session'; del.setAttribute('aria-label', 'Delete ' + (session.title || 'session'));
      del.appendChild(svg('trash'));
      del.addEventListener('click', (event) => { event.stopPropagation(); confirmDelete(session.id); });
      row.appendChild(del);
      row.addEventListener('click', () => openSession(session.id));
      row.addEventListener('keydown', (event) => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openSession(session.id); } });
      list.appendChild(row);
    }
  }

  async function newSession() {
    if (state.busy) { toast('Stop the running turn before starting another session.', 'info'); return null; }
    const data = await jsend('/sessions', 'POST', {
      title: 'Bonsai session', model: $('#model').value || '', thinking: $('#thinking').value || 'default',
    });
    if (!data.ok) { toast(data.error || 'Could not create a session.', 'error'); return null; }
    await loadSessions();
    await openSession(data.session.id, data.session);
    $('#input').focus();
    return data.session;
  }

  async function openSession(id, preloaded) {
    if (state.busy && (!state.current || state.current.id !== id)) {
      toast('Stop the running turn before switching sessions.', 'info'); return;
    }
    const data = preloaded ? { ok: true, session: preloaded } : await jget('/sessions/' + encodeURIComponent(id));
    if (!data.ok) { toast(data.error || 'Could not open that session.', 'error'); return; }
    state.current = data.session;
    state.current.thinking = state.current.thinking || state.settings.thinking || 'default';
    state.recall = { query: '', hits: null };
    state.memory = null;
    if (state.current.model) $('#model').value = state.current.model;
    await loadThinking(state.current.model || $('#model').value, state.current.thinking);
    renderSessions(); renderMessages(state.current.messages || []); updateTopbar();
    await refreshMemory();
    closeSidebar();
  }

  function updateTopbar() {
    const current = state.current;
    $('#topTitle').textContent = current ? (current.title || 'Untitled session') : 'New session';
    const model = current ? (current.model || $('#model').value) : $('#model').value;
    const thinking = current ? (current.thinking || $('#thinking').value) : $('#thinking').value;
    $('#topMeta').textContent = model ? shortModel(model) + ' · ' + (thinking || 'default') + ' thinking' : 'A small window with a long memory';
    $('#renameSessionBtn').disabled = !current || state.busy;
    $('#deleteSessionBtn').disabled = !current || state.busy;
    $('#memBadge').textContent = state.busy ? 'turn running' : (state.memory ? 'memory on' : 'memory idle');
    $('#connDot').className = 'status-dot' + (state.busy ? ' busy' : (state.memory ? ' on' : ''));
    $('#composerState').textContent = state.busy ? 'streaming' : 'ready';
    $('#composerState').classList.toggle('busy', state.busy);
  }

  function fillModels(select, selected, placeholder = 'Choose a model') {
    select.innerHTML = '';
    select.appendChild(new Option(placeholder, ''));
    for (const model of state.models) {
      const context = model.contextWindow ? ' · ' + fmtTok(model.contextWindow) : '';
      select.appendChild(new Option((model.name || model.id) + context, model.id));
    }
    if (selected && Array.from(select.options).some((o) => o.value === selected)) select.value = selected;
  }

  async function loadThinking(model, keep) {
    const data = await jget('/thinking' + (model ? '?model=' + encodeURIComponent(model) : ''));
    const levels = data.ok && Array.isArray(data.levels) && data.levels.length ? data.levels : ['default'];
    state.thinkingLevels = levels;
    const select = $('#thinking'); select.innerHTML = '';
    for (const level of levels) select.appendChild(new Option(level === 'default' ? 'default · model choice' : level, level));
    const wanted = keep && levels.includes(keep) ? keep
      : data.default && levels.includes(data.default) ? data.default
        : levels.includes('high') ? 'high' : levels[0];
    select.value = wanted;
    return wanted;
  }

  function confirmDelete(id) {
    if (state.busy) { toast('Stop the running turn before deleting a session.', 'info'); return; }
    const session = state.sessions.find((s) => s.id === id) || state.current;
    openConfirm('Delete session?', 'This removes “' + (session && session.title || 'Untitled session') + '” and its Bonsai memory. Main Tacit sessions are not affected.', 'Delete session', async () => {
      const data = await jsend('/sessions/' + encodeURIComponent(id), 'DELETE', {});
      if (!data.ok) { toast(data.error || 'Could not delete the session.', 'error'); return; }
      if (state.current && state.current.id === id) {
        state.current = null; state.memory = null; renderMessages([]); renderMemory(null); updateTopbar();
      }
      await loadSessions(); toast('Session deleted.', 'success');
    });
  }

  function renameSession() {
    if (!state.current || state.busy) return;
    const current = state.current;
    const title = $('#topTitle');
    const input = el('input', 'rename-input'); input.value = current.title || ''; input.setAttribute('aria-label', 'Session title');
    title.textContent = ''; title.appendChild(input); input.focus(); input.select();
    let finished = false;
    const finish = async (save) => {
      if (finished) return; finished = true;
      const value = input.value.trim();
      if (save && value && value !== current.title) {
        const data = await jsend('/sessions/' + encodeURIComponent(current.id), 'PATCH', { title: value });
        if (data.ok) { current.title = value; toast('Session renamed.', 'success'); await loadSessions(); }
        else toast(data.error || 'Could not rename the session.', 'error');
      }
      updateTopbar();
    };
    input.addEventListener('keydown', (event) => { if (event.key === 'Enter') finish(true); if (event.key === 'Escape') finish(false); });
    input.addEventListener('blur', () => finish(true));
  }

  // ── transcript ────────────────────────────────────────────────────────────
  function renderMessages(messages) {
    const inner = $('#messagesInner'); inner.innerHTML = '';
    state.turn = null;
    if (!messages.length) { renderEmpty(); return; }
    for (const message of messages) {
      if (message.role === 'user') addMessage('user', message.content || '', { scroll: false, timestamp: message.ts });
      else if (message.role === 'assistant' && message.content) addMessage('assistant', message.content, { scroll: false, timestamp: message.ts });
    }
    scrollToBottom(true);
  }

  function renderEmpty() {
    const inner = $('#messagesInner'); inner.innerHTML = '';
    const empty = el('section', 'empty-state');
    const mark = el('div', 'empty-mark'); mark.appendChild(svg('leaf')); empty.appendChild(mark);
    empty.appendChild(el('h1', '', 'A small window. A long memory.'));
    empty.appendChild(el('p', '', 'Bonsai keeps the working prompt focused and pages the useful parts of the session back in when they matter. Ask a question, make a decision, then come back to it later.'));
    const specs = el('div', 'empty-specs');
    for (const [icon, text] of [['database', 'per-session memory'], ['activity', '16k working window'], ['check', 'local and inspectable']]) {
      const spec = el('span', 'empty-spec'); spec.appendChild(svg(icon)); spec.appendChild(el('span', '', text)); specs.appendChild(spec);
    }
    empty.appendChild(specs);
    const suggestions = el('div', 'suggestions');
    const prompts = [
      ['Start a thread', 'What should we keep track of in this session?'],
      ['Test recall', 'Remember that our deploy target is the edge cluster on port 8443.'],
      ['Make a decision', 'We decided to use SQLite with a pool of 8. Explain what that implies.'],
      ['Inspect memory', 'What do you remember about this session so far?'],
    ];
    for (const [title, prompt] of prompts) {
      const button = el('button', 'suggestion'); button.appendChild(el('b', '', title)); button.appendChild(el('span', '', prompt));
      button.addEventListener('click', () => { $('#input').value = prompt; autosize(); $('#input').focus(); });
      suggestions.appendChild(button);
    }
    empty.appendChild(suggestions); inner.appendChild(empty);
  }

  function addMessage(role, text, options = {}) {
    const inner = $('#messagesInner');
    const empty = $('.empty-state', inner); if (empty) empty.remove();
    const root = el('article', 'msg ' + (role === 'user' ? 'user' : 'assistant'));
    const avatar = el('div', 'avatar');
    if (role === 'user') avatar.textContent = 'you'; else avatar.appendChild(svg('leaf'));
    root.appendChild(avatar);
    const body = el('div', 'msg-body');
    const roleRow = el('div', 'msg-role');
    roleRow.appendChild(el('span', 'msg-role-name', role === 'user' ? 'You' : 'Bonsai'));
    const copy = el('button', 'msg-action'); copy.title = 'Copy message'; copy.setAttribute('aria-label', 'Copy message'); copy.appendChild(svg('copy'));
    roleRow.appendChild(copy);
    roleRow.appendChild(el('time', 'msg-time', fmtTime(options.timestamp || Date.now() / 1000)));
    body.appendChild(roleRow);
    const content = el('div', 'msg-content'); content.innerHTML = markdown(text); body.appendChild(content);
    root.appendChild(body); inner.appendChild(root);
    const record = { root, body, content, raw: String(text || ''), role };
    // Read the live record, not the initial empty string, when a streamed answer
    // is copied before (or after) the turn has finished.
    copy.addEventListener('click', () => copyText(record.raw, null));
    if (options.streaming) root.classList.add('streaming');
    if (options.scroll !== false) scrollToBottom();
    return record;
  }

  function ensureTurnAssistant() {
    if (!state.turn) state.turn = { assistant: null, reason: null, tools: null, toolMap: new Map(), started: Date.now() };
    if (!state.turn.assistant) {
      state.turn.assistant = addMessage('assistant', '', { streaming: true });
      state.turn.assistant.content.innerHTML = '<span class="stream-caret"></span>';
    }
    return state.turn.assistant;
  }

  function updateAssistantText(delta) {
    const assistant = ensureTurnAssistant();
    assistant.raw += delta || '';
    assistant.content.innerHTML = markdown(assistant.raw) + (state.busy ? '<span class="stream-caret"></span>' : '');
    scrollToBottom();
  }

  function ensureReasoning() {
    const assistant = ensureTurnAssistant();
    if (state.turn.reason) return state.turn.reason;
    const block = el('div', 'reason-block');
    const toggle = el('button', 'reason-toggle'); toggle.type = 'button'; toggle.textContent = 'Reasoning';
    const reasonBody = el('div', 'reason-body');
    toggle.addEventListener('click', () => { block.classList.toggle('open'); toggle.setAttribute('aria-expanded', block.classList.contains('open') ? 'true' : 'false'); });
    block.appendChild(toggle); block.appendChild(reasonBody);
    assistant.body.insertBefore(block, assistant.content);
    state.turn.reason = { block, toggle, body: reasonBody, raw: '' };
    return state.turn.reason;
  }
  function addReasoning(delta) {
    const reason = ensureReasoning(); reason.raw += delta || '';
    reason.body.textContent = reason.raw;
    reason.toggle.textContent = 'Reasoning · ' + fmtInt(reason.raw.length) + ' chars';
    scrollToBottom();
  }

  function ensureTools() {
    const assistant = ensureTurnAssistant();
    if (state.turn.tools) return state.turn.tools;
    const tools = el('div', 'tools'); assistant.body.appendChild(tools); state.turn.tools = tools;
    return tools;
  }
  function argsSummary(args) {
    if (args == null) return '';
    const text = typeof args === 'string' ? args : JSON.stringify(args);
    return text.length > 180 ? text.slice(0, 177) + '…' : text;
  }
  function addTool(event) {
    const tools = ensureTools();
    const card = el('div', 'tool-card run');
    const head = el('button', 'tool-head'); head.type = 'button';
    head.appendChild(el('span', 'tool-badge', event.name || event.tool || 'tool'));
    head.appendChild(el('span', 'tool-args', argsSummary(event.args)));
    const meta = el('span', 'tool-meta', 'running'); head.appendChild(meta);
    const spin = el('span', 'tool-spin'); head.appendChild(spin);
    const body = el('div', 'tool-body'); const pre = el('pre'); body.appendChild(pre);
    head.addEventListener('click', () => card.classList.toggle('open'));
    card.appendChild(head); card.appendChild(body); tools.appendChild(card);
    if (tools.children.length >= 3) tools.classList.add('contained');
    const record = { card, head, meta, spin, pre, started: Date.now(), output: '' };
    state.turn.toolMap.set(event.id || event.name || String(Date.now()), record);
    scrollToBottom();
  }
  function finishTool(event) {
    const record = state.turn && state.turn.toolMap.get(event.id || event.name || '');
    if (!record) return;
    const elapsed = ((Date.now() - record.started) / 1000).toFixed(1) + 's';
    record.card.classList.remove('run'); record.spin.remove();
    const result = event.result == null ? '' : (typeof event.result === 'string' ? event.result : JSON.stringify(event.result, null, 2));
    record.output += result;
    record.pre.textContent = record.output || '(no output)';
    record.meta.textContent = elapsed + (result ? ' · ' + fmtTok(result.length) + ' chars' : '');
    if (event.error || event.is_error) { record.card.classList.add('err'); record.meta.textContent = 'error · ' + elapsed; }
    scrollToBottom();
  }
  function progressTool(event) {
    const record = state.turn && state.turn.toolMap.get(event.id || event.name || '');
    if (!record) return;
    record.output += event.chunk || ''; record.pre.textContent = record.output;
  }

  function addNotice(text, kind = '') {
    const inner = $('#messagesInner');
    const note = el('div', 'sysnote' + (kind ? ' ' + kind : ''), text);
    inner.appendChild(note); scrollToBottom(true); return note;
  }

  function setBusy(on) {
    state.busy = on;
    $('#send').hidden = on; $('#stop').hidden = !on;
    $('#input').disabled = on;
    $('#newSession').disabled = on;
    updateTopbar(); renderSessions();
    if (!on && state.turn && state.turn.assistant) {
      state.turn.assistant.root.classList.remove('streaming');
      state.turn.assistant.content.innerHTML = markdown(state.turn.assistant.raw);
    }
  }

  function scrollToBottom(force = false) {
    const box = $('#messages');
    if (force || state.stickToBottom) box.scrollTop = box.scrollHeight;
  }

  // ── streaming turns ───────────────────────────────────────────────────────
  async function send() {
    if (state.busy) return;
    const input = $('#input'); const text = input.value.trim();
    if (!text) return;
    const model = $('#model').value;
    if (!model && !state.models.length) {
      toast('Add a provider and model in Tacit Settings, then choose it here.', 'error', 6000); return;
    }
    if (!state.current) { const created = await newSession(); if (!created) return; }
    input.value = ''; autosize();
    addMessage('user', text);
    state.usage = { input: 0, output: 0 }; state.turn = null;
    setBusy(true);
    const thinking = $('#thinking').value;
    state.abort = new AbortController();
    let streamError = null;
    try {
      const response = await fetch(API + '/turn', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: state.abort.signal,
        body: JSON.stringify({ session: state.current.id, text, model, thinking }),
      });
      if (!response.ok) {
        let message = 'Request failed';
        try { message = (await response.json()).error || message; } catch (e) { /* non-json error */ }
        throw new Error(message);
      }
      const reader = response.body.getReader(); const decoder = new TextDecoder(); let buffer = '';
      while (true) {
        const { value, done } = await reader.read(); if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let index;
        while ((index = buffer.indexOf('\n\n')) >= 0) {
          const frame = buffer.slice(0, index); buffer = buffer.slice(index + 2);
          const line = frame.split('\n').find((l) => l.startsWith('data:'));
          if (!line) continue;
          try { handleEvent(JSON.parse(line.slice(5).trim())); } catch (e) { /* ignore malformed keepalive */ }
        }
      }
    } catch (error) {
      if (error.name !== 'AbortError') { streamError = error; addNotice(error.message || 'The turn failed.', 'error'); }
    } finally {
      setBusy(false); state.abort = null;
      await loadSessions(); await refreshMemory();
      if (streamError) updateTopbar();
    }
  }

  function handleEvent(event) {
    switch (event.type) {
      case 'text': updateAssistantText(event.delta || ''); break;
      case 'reason': addReasoning(event.delta || ''); break;
      case 'tool_start': addTool(event); break;
      case 'tool_end': finishTool(event); break;
      case 'tool_progress': progressTool(event); break;
      case 'usage': {
        const usage = event.usage || {};
        state.usage.input += Number(usage.input || usage.prompt_tokens || 0);
        state.usage.output += Number(usage.output || usage.completion_tokens || 0);
        if (state.busy) $('#composerState').textContent = 'streaming · ' + fmtTok(state.usage.output) + ' out';
        break;
      }
      case 'error': addNotice(event.message || 'Unknown model error.', 'error'); break;
      case 'done':
        if (event.status && event.status !== 'completed') addNotice('Turn ' + String(event.status).replace(/_/g, ' ') + '.', event.status === 'cancelled' ? '' : 'warn');
        break;
      case 'cancelled': addNotice('Turn cancelled.'); break;
      case 'turn_end': if (event.memory) renderMemory(event.memory); break;
      default: break;
    }
    scrollToBottom();
  }

  async function cancel() {
    if (!state.busy) return;
    if (state.current) await jsend('/cancel/' + encodeURIComponent(state.current.id), 'POST', {});
    if (state.abort) { try { state.abort.abort(); } catch (e) { /* already closed */ } }
    addNotice('Turn cancelled.'); setBusy(false);
  }

  // ── memory inspector ──────────────────────────────────────────────────────
  async function refreshMemory() {
    if (!state.current) { renderMemory(null); return; }
    const [data, mind] = await Promise.all([
      jget('/memory/' + encodeURIComponent(state.current.id)),
      jget('/mind/' + encodeURIComponent(state.current.id)),
    ]);
    if (!data.ok) { toast(data.error || 'Could not read session memory.', 'error'); return; }
    renderMemory(data.report, mind.ok ? mind.mind : null);
  }

  function renderMemory(report, mind) {
    state.memory = report || null; state.mind = mind || null;
    const body = $('#memBody'); body.innerHTML = '';
    const has = Boolean(report && state.current);
    $('#summaryFacts').textContent = has ? fmtInt(report.active_facts || 0) : '—';
    $('#summarySub').textContent = has
      ? fmtInt((report.counts || {}).events || 0) + ' events · ' + fmtInt(report.transcript_tokens || 0) + ' transcript tokens'
      : 'Select a session to inspect its memory.';
    $('#maintainMem').disabled = !has || state.busy;
    $('#refreshMem').disabled = !has;
    updateCapsule(report);
    updateTopbar();
    if (!has) { body.appendChild(el('div', 'insp-empty', 'Start or select a Bonsai session. Its facts, task state, retrieval history, and maintenance status will appear here.')); return; }
    if (state.memoryTab === 'facts') renderFactsTab(body, report);
    else if (state.memoryTab === 'activity') renderActivityTab(body, report);
    else if (state.memoryTab === 'mind') renderMindTab(body, report, state.mind);
    else renderOverviewTab(body, report);
  }

  function updateCapsule(report) {
    const capsule = $('#capsule');
    if (!report || !state.current) { capsule.hidden = true; updateMeter(0, 0); return; }
    const counts = report.counts || {}; const retrieval = report.last_retrieval || {};
    const paged = Number(retrieval.tokens || 0); const budget = Number(report.budget || 0);
    capsule.hidden = false;
    $('#capsulePaged').textContent = fmtInt(paged); $('#capsuleBudget').textContent = fmtInt(budget);
    $('#capsuleFacts').textContent = fmtInt(report.active_facts || 0); $('#capsuleEvents').textContent = fmtInt(counts.events || 0);
    updateMeter(paged, budget);
  }
  function updateMeter(used, budget) {
    const pct = budget > 0 ? clamp((used / budget) * 100, 0, 100) : 0;
    $('#tokCount').textContent = fmtTok(used) + ' tok'; $('#tokPct').textContent = Math.round(pct) + '%';
    $('#tokFill').style.width = pct + '%';
    $('#tokFill').className = 'tok-fill' + (pct >= 90 ? ' alert' : pct >= 70 ? ' warn' : '');
    $('#tokMeter').title = used + ' / ' + budget + ' memory tokens paged into the last request';
  }

  function memoryCard(title, iconName, meta) {
    const card = el('section', 'memory-card');
    const head = el('div', 'memory-card-head'); head.appendChild(svg(iconName || 'database'));
    head.appendChild(el('h3', '', title));
    if (meta) head.appendChild(el('span', 'card-meta', meta));
    const body = el('div', 'memory-card-body'); card.appendChild(head); card.appendChild(body);
    return { card, body };
  }
  function statRows(body, rows) {
    const grid = el('div', 'stat-grid');
    for (const [key, value] of rows) { grid.appendChild(el('span', 'k', key)); grid.appendChild(el('span', 'v', String(value == null ? 0 : value))); }
    body.appendChild(grid); return grid;
  }
  function budgetBlock(body, report) {
    const used = Number((report.last_retrieval || {}).tokens || 0); const budget = Number(report.budget || 0);
    const pct = budget ? clamp(used / budget * 100, 0, 100) : 0;
    const wrap = el('div', 'memory-meter');
    const head = el('div', 'meter-head'); head.appendChild(el('span', '', 'Last injection')); head.appendChild(el('b', '', fmtInt(used) + ' / ' + fmtInt(budget) + ' tok')); wrap.appendChild(head);
    const track = el('div', 'meter-track'); const fill = el('i'); fill.style.width = pct + '%'; fill.className = pct >= 90 ? 'alert' : pct >= 70 ? 'warn' : ''; track.appendChild(fill); wrap.appendChild(track);
    wrap.appendChild(el('div', 'meter-note', 'The current request keeps priority. Memory is paged only inside this budget.')); body.appendChild(wrap);
  }
  function taskBlock(body, report) {
    const tasks = report.task_state || [];
    if (!tasks.length) return;
    const list = el('div', 'task-list');
    for (const row of tasks.slice(0, 12)) {
      const item = el('div', 'task-row'); item.appendChild(el('span', 'task-key', row.key)); item.appendChild(el('span', 'task-value', row.value)); list.appendChild(item);
    }
    body.appendChild(list);
  }

  function renderOverviewTab(container, report) {
    const counts = report.counts || {};
    const store = memoryCard('Store', 'database', 'live');
    statRows(store.body, [
      ['events', fmtInt(counts.events)], ['facts · active / total', fmtInt(report.active_facts) + ' / ' + fmtInt(counts.facts)],
      ['archived', fmtInt(report.archived_facts)], ['superseded', fmtInt(report.superseded_facts)],
      ['entities', fmtInt(counts.entities)], ['summaries', fmtInt(counts.summaries)],
      ['transcript', fmtTok(report.transcript_tokens) + ' tok'],
    ]);
    budgetBlock(store.body, report); container.appendChild(store.card);

    const tasks = memoryCard('Task state', 'bookmark', (report.task_state || []).length + ' slots');
    if ((report.task_state || []).length) taskBlock(tasks.body, report);
    else tasks.body.appendChild(el('div', 'form-note', 'No structured task state yet. Decisions and current goals are distilled as the session grows.'));
    container.appendChild(tasks.card);

    const remember = memoryCard('Remember explicitly', 'plus', 'write');
    const form = el('form', 'remember-form');
    const text = el('textarea', 'text-input'); text.rows = 2; text.placeholder = 'A fact, preference, or decision worth keeping…'; text.setAttribute('aria-label', 'Fact to remember');
    const row = el('div', 'query-row');
    const kind = el('select', 'select-input'); kind.setAttribute('aria-label', 'Memory kind');
    for (const value of ['fact', 'decision', 'preference', 'correction']) kind.appendChild(new Option(value, value));
    const submit = el('button', 'ho-btn primary small'); submit.type = 'submit'; submit.textContent = 'Remember';
    row.appendChild(kind); row.appendChild(submit); form.appendChild(text); form.appendChild(row);
    form.appendChild(el('div', 'form-note', 'Writes directly to this session’s durable memory. It does not change main Tacit.'));
    form.addEventListener('submit', async (event) => {
      event.preventDefault(); const fact = text.value.trim(); if (!fact || !state.current) return;
      submit.disabled = true;
      const data = await jsend('/memory/' + encodeURIComponent(state.current.id) + '/remember', 'POST', { fact, kind: kind.value });
      submit.disabled = false;
      if (!data.ok) { toast(data.error || 'Could not remember that fact.', 'error'); return; }
      text.value = ''; toast('Memory recorded.', 'success'); await refreshMemory();
    });
    remember.body.appendChild(form); container.appendChild(remember.card);
  }

  function renderFactsTab(container, report) {
    const query = memoryCard('Recall memory', 'search', 'all tiers');
    const form = el('form', 'query-form');
    const row = el('div', 'query-row'); const input = el('input', 'text-input'); input.type = 'search'; input.placeholder = 'Search facts and raw events…'; input.value = state.recall.query; input.setAttribute('aria-label', 'Recall query');
    const button = el('button', 'ho-btn primary small'); button.type = 'submit'; button.textContent = 'Recall'; row.appendChild(input); row.appendChild(button); form.appendChild(row);
    form.appendChild(el('div', 'form-note', 'Lexical match, entity overlap, salience, and recency. Empty queries do not invent a recent-facts list.'));
    const results = el('div', 'recall-results');
    if (state.recall.hits) renderRecallHits(results, state.recall.hits);
    form.appendChild(results);
    form.addEventListener('submit', async (event) => {
      event.preventDefault(); if (!state.current) return;
      state.recall.query = input.value.trim(); button.disabled = true;
      const data = await jsend('/memory/' + encodeURIComponent(state.current.id) + '/recall', 'POST', { query: state.recall.query });
      button.disabled = false;
      if (!data.ok) { toast(data.error || 'Recall failed.', 'error'); return; }
      state.recall.hits = data.hits || []; results.innerHTML = ''; renderRecallHits(results, state.recall.hits);
    });
    query.body.appendChild(form); container.appendChild(query.card);

    const facts = memoryCard('Fact ledger', 'database', fmtInt(report.active_facts) + ' active');
    facts.body.appendChild(el('div', 'form-note', fmtInt(report.archived_facts) + ' archived · ' + fmtInt(report.superseded_facts) + ' superseded. Use Recall above to inspect the actual text; the inspector never dumps the whole store into the prompt.'));
    container.appendChild(facts.card);
  }
  function renderRecallHits(container, hits) {
    const label = el('div', 'recall-label', hits.length + ' result' + (hits.length === 1 ? '' : 's')); container.appendChild(label);
    if (!hits.length) { container.appendChild(el('div', 'insp-empty', 'No matching memory. Try a distinctive name, decision, or phrase.')); return; }
    for (const hit of hits) {
      const row = el('div', 'fact-row');
      const top = el('div', 'fact-top'); top.appendChild(el('span', 'fact-kind', hit.kind || 'fact')); top.appendChild(el('span', 'fact-sal', Number(hit.salience || 0).toFixed(1) + ' salience')); row.appendChild(top);
      row.appendChild(el('div', 'fact-text', hit.text || '')); container.appendChild(row);
    }
  }

  function renderActivityTab(container, report) {
    const retrieval = report.last_retrieval;
    const last = memoryCard('Last retrieval', 'activity', retrieval ? 'recorded' : 'none yet');
    if (retrieval) {
      statRows(last.body, [
        ['tiers', retrieval.tiers || '—'], ['facts used', fmtInt(retrieval.used_facts)],
        ['events used', fmtInt(retrieval.used_events)], ['tokens paged', fmtInt(retrieval.tokens)],
        ['query', retrieval.query || '—'], ['recorded', fmtDate(retrieval.ts)],
      ]);
    } else last.body.appendChild(el('div', 'form-note', 'The first turn will record which memory tiers were paged into the request.'));
    container.appendChild(last.card);

    const maintenance = report.maintenance || {};
    const maintain = memoryCard('Automatic maintenance', 'check', 'transactional');
    statRows(maintain.body, [
      ['runs every', fmtInt(maintenance.every || 24) + ' events'], ['last sequence', fmtInt(maintenance.last_seq)],
      ['last run', maintenance.maintained_at ? fmtDate(maintenance.maintained_at) : 'never'], ['FTS index', report.fts ? 'available' : 'LIKE fallback'],
    ]);
    const note = el('div', 'maintenance-note'); note.appendChild(svg('info')); note.appendChild(el('span', '', 'Maintenance is store hygiene, not context survival. Each turn still builds a fresh, budgeted memory slice.')); maintain.body.appendChild(note);
    container.appendChild(maintain.card);
  }

  async function maintainMemory() {
    if (!state.current || state.busy) return;
    const button = $('#maintainMem'); button.disabled = true;
    const data = await jsend('/memory/' + encodeURIComponent(state.current.id) + '/maintain', 'POST', {});
    button.disabled = false;
    if (!data.ok) { toast(data.error || 'Maintenance failed.', 'error'); return; }
    toast('Memory maintenance complete.', 'success'); await refreshMemory();
  }

  // ── the .mind inspector (H-017) ───────────────────────────────────────
  function renderMindTab(container, report, mind) {
    if (!mind) { container.appendChild(el('div', 'insp-empty', 'The .mind state opens with the first turn of this session.')); return; }
    const head = memoryCard('Mind state', 'database', 'revision ' + fmtInt(mind.revision));
    statRows(head.body, [
      ['revision', fmtInt(mind.revision)], ['events', fmtInt(mind.events)],
      ['ledger paths', fmtInt((mind.ledger || []).length)], ['pins', fmtInt((mind.pins || []).length)],
      ['open conflicts', fmtInt((mind.conflicts || []).length)], ['prefetch hit rate',
        Number(mind.prefetch ? mind.prefetch.hit_rate || 0 : 0).toFixed(2)],
    ]);
    const integrity = mind.check || {};
    head.body.appendChild(el('div', 'form-note', 'integrity: ' + (integrity.quick_check || 'ok')
      + ' · foreign keys ' + fmtInt((integrity.foreign_key_violations || []).length)
      + ' · blobs missing ' + fmtInt((integrity.missing || []).length)
      + ' / size-mismatch ' + fmtInt((integrity.size_mismatch || []).length)));
    container.appendChild(head.card);

    const ledger = memoryCard('Ledger (current projection)', 'bookmark', (mind.ledger || []).length + ' paths');
    for (const row of (mind.ledger || []).slice(0, 10)) {
      const item = el('div', 'task-row');
      item.appendChild(el('span', 'task-key', row.path));
      item.appendChild(el('span', 'task-value', row.value + '  [rev ' + row.revision + ']'));
      ledger.body.appendChild(item);
    }
    if (!(mind.ledger || []).length) ledger.body.appendChild(el('div', 'form-note', 'Committed saves land here as `save.<key>` projections.'));
    container.appendChild(ledger.card);

    const pins = memoryCard('Pins (exact, typed)', 'plus', (mind.pins || []).length + ' keys');
    for (const p of (mind.pins || []).slice(0, 10)) {
      const item = el('div', 'task-row');
      item.appendChild(el('span', 'task-key', p.key + ' · ' + p.kind));
      item.appendChild(el('span', 'task-value', String(p.value)));
      pins.body.appendChild(item);
    }
    if (!(mind.pins || []).length) pins.body.appendChild(el('div', 'form-note', 'Pinned exact values appear once a commit accepts one.'));
    container.appendChild(pins.card);

    const verdicts = memoryCard('Commit verdicts', 'check', 'harness-owned');
    for (const v of (mind.verdicts || []).slice(0, 8)) {
      const item = el('div', 'task-row');
      if (v.kind === 'commit') item.appendChild(el('span', 'task-key', 'D-' + v.seq + ' · rev ' + v.revision));
      else item.appendChild(el('span', 'task-key', 'rejected(' + v.reason + ')'));
      item.appendChild(el('span', 'task-value', v.kind === 'commit' ? 'accepted' : (v.detail || '')));
      verdicts.body.appendChild(item);
    }
    if (!(mind.verdicts || []).length) verdicts.body.appendChild(el('div', 'form-note', 'Every proposed delta gets an inspectable verdict here, accepted or rejected.'));
    container.appendChild(verdicts.card);

    const searches = memoryCard('Multi-hop searches', 'activity', (mind.searches || []).length + ' recent');
    for (const s of (mind.searches || []).slice(0, 6)) {
      const item = el('div', 'task-row');
      item.appendChild(el('span', 'task-key', s.search_id.slice(0, 14) + ' · ' + s.status));
      item.appendChild(el('span', 'task-value', (s.question || '').slice(0, 72)));
      searches.body.appendChild(item);
    }
    if (!(mind.searches || []).length) searches.body.appendChild(el('div', 'form-note', 'Questions opened as search tasks (H-014) show their frontier status here.'));
    container.appendChild(searches.card);

    const scratchCard = memoryCard('Scratch frontier', 'bookmark', (mind.scratch || {}).length + ' keys');
    for (const [k, v] of Object.entries(mind.scratch || {}).slice(0, 8)) {
      const item = el('div', 'task-row');
      item.appendChild(el('span', 'task-key', k));
      item.appendChild(el('span', 'task-value', String(v).slice(0, 90)));
      scratchCard.body.appendChild(item);
    }
    if (!Object.keys(mind.scratch || {}).length) scratchCard.body.appendChild(el('div', 'form-note', 'Bounded working notes survive a restart here (H-007).'));
    container.appendChild(scratchCard.card);

    if ((mind.doctrine || []).length) {
      const doc = memoryCard('Doctrine drafts', 'database', (mind.doctrine || []).length);
      for (const d of mind.doctrine) {
        const item = el('div', 'task-row');
        item.appendChild(el('span', 'task-key', d.title + ' v' + d.version));
        item.appendChild(el('span', 'task-value', d.status));
        doc.body.appendChild(item);
      }
      doc.body.appendChild(el('div', 'form-note', 'Drafts are never applied; approval rides the commit pipeline.'));
      container.appendChild(doc.card);
    }
  }

  // ── settings and dialogs ──────────────────────────────────────────────────
  function switchSettingsTab(tab) {
    state.settingsTab = tab;
    $$('[data-settingtab]').forEach((b) => b.classList.toggle('active', b.dataset.settingtab === tab));
    $$('[data-settings-panel]').forEach((p) => { p.hidden = p.dataset.settingsPanel !== tab; });
  }
  function renderThemeGallery() {
    const gallery = $('#themeGallery'); gallery.innerHTML = '';
    for (const tone of ['dark', 'light']) {
      gallery.appendChild(el('div', 'theme-group-label', tone === 'dark' ? 'Dark palettes' : 'Light palettes'));
      for (const theme of THEMES.filter((t) => t.tone === tone)) {
        const button = el('button', 'theme-card' + (state.draftTheme === theme.id ? ' active' : '')); button.type = 'button'; button.dataset.theme = theme.id;
        const dot = el('span', 'theme-dot sw-' + theme.id); button.appendChild(dot);
        const meta = el('span', 'theme-meta'); meta.appendChild(el('b', '', theme.name)); meta.appendChild(el('small', '', theme.hint)); button.appendChild(meta);
        button.appendChild(el('span', 'theme-check', state.draftTheme === theme.id ? 'Active' : ''));
        button.addEventListener('click', () => previewTheme(theme.id)); gallery.appendChild(button);
      }
    }
  }
  function previewTheme(id) {
    state.draftTheme = resolveTheme(id); applyTheme(state.draftTheme, false); $('#setTheme').value = state.draftTheme; renderThemeGallery();
  }
  function openSettings(tab = 'appearance') {
    const settings = state.settings || {};
    state.themeBeforeSettings = resolveTheme(document.documentElement.dataset.theme || settings.theme);
    state.draftTheme = state.themeBeforeSettings;
    state.draftDensity = state.density;
    const themeSelect = $('#setTheme'); themeSelect.innerHTML = '';
    for (const theme of THEMES) themeSelect.appendChild(new Option(theme.name + ' · ' + theme.tone, theme.id));
    themeSelect.value = state.draftTheme;
    $('#setBudget').value = settings.memoryBudget == null ? 900 : settings.memoryBudget;
    fillModels($('#setModel'), settings.model, 'Use the session model');
    const thinking = $('#setThinking'); thinking.innerHTML = '';
    for (const level of state.thinkingLevels) thinking.appendChild(new Option(level, level));
    if (settings.thinking && state.thinkingLevels.includes(settings.thinking)) thinking.value = settings.thinking;
    $('#settingsStatus').textContent = ''; $('#settingsStatus').className = 'settings-status';
    renderThemeGallery(); applyDensity(state.draftDensity, false); switchSettingsTab(tab);
    $('#settingsModal').hidden = false;
    const first = $('.settings-nav button.active'); if (first) first.focus();
  }
  function closeSettings(restore = true) {
    if (restore && state.themeBeforeSettings) applyTheme(state.themeBeforeSettings, false);
    if (restore && state.draftDensity) applyDensity(state.draftDensity, false);
    $('#settingsModal').hidden = true;
    state.draftTheme = null; state.draftDensity = null; state.themeBeforeSettings = null;
  }
  async function saveSettings() {
    const budget = clamp(parseInt($('#setBudget').value || '900', 10) || 0, 0, 4000);
    const patch = { theme: state.draftTheme || resolveTheme($('#setTheme').value), model: $('#setModel').value, thinking: $('#setThinking').value || 'default', memoryBudget: budget };
    const status = $('#settingsStatus'); status.textContent = 'Saving…'; status.className = 'settings-status';
    const data = await jsend('/settings', 'PUT', patch);
    if (!data.ok) { status.textContent = data.error || 'Save failed'; status.className = 'settings-status error'; return; }
    state.settings = data.settings || patch;
    applyTheme(state.settings.theme); applyDensity(state.draftDensity || state.density);
    state.draftTheme = null; state.draftDensity = null; state.themeBeforeSettings = null;
    $('#settingsModal').hidden = true;
    if (!state.current) {
      if (state.settings.model) $('#model').value = state.settings.model;
      await loadThinking($('#model').value, state.settings.thinking);
    }
    updateTopbar(); toast('Preferences saved.', 'success');
  }

  function openConfirm(title, text, actionLabel, action) {
    $('#confirmTitle').textContent = title; $('#confirmText').textContent = text; $('#confirmAccept').textContent = actionLabel;
    state.confirmAction = action; $('#confirmModal').hidden = false; $('#confirmCancel').focus();
  }
  function closeConfirm() { $('#confirmModal').hidden = true; state.confirmAction = null; }

  // ── panels, keyboard, and boot ────────────────────────────────────────────
  function isMobile() { return window.matchMedia('(max-width: 860px)').matches; }
  function setInspector(open) {
    state.inspectorOpen = open; $('#inspector').classList.toggle('closed', !open);
    $('#inspectorToggle').setAttribute('aria-pressed', open ? 'true' : 'false');
    $('#app').classList.toggle('inspector-open', open && window.matchMedia('(max-width: 1240px)').matches);
    try { localStorage.setItem('bonsai.inspector', open ? 'open' : 'closed'); } catch (e) { /* private mode */ }
  }
  function closeSidebar() {
    state.sidebarOpen = false;
    $('#app').classList.remove('sidebar-open');
    // Closing the mobile drawer must not collapse the desktop sidebar after every
    // session selection; the two layouts share state but not this behaviour.
    if (isMobile()) $('#sidebar').classList.add('collapsed');
  }
  function toggleSidebar() {
    if (isMobile()) {
      state.sidebarOpen = !state.sidebarOpen; $('#sidebar').classList.toggle('collapsed', !state.sidebarOpen); $('#app').classList.toggle('sidebar-open', state.sidebarOpen);
    } else $('#sidebar').classList.toggle('collapsed');
  }
  function autosize() {
    const input = $('#input'); input.style.height = 'auto'; input.style.height = Math.min(200, input.scrollHeight) + 'px';
    const length = input.value.length; $('#charCount').textContent = length ? fmtInt(length) + ' chars' : '';
  }

  function bindEvents() {
    $('#newSession').addEventListener('click', newSession);
    $('#send').addEventListener('click', send); $('#stop').addEventListener('click', cancel);
    $('#input').addEventListener('input', autosize);
    $('#input').addEventListener('keydown', (event) => { if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); send(); } });
    $('#sessionSearch').addEventListener('input', (event) => { state.sessionFilter = event.target.value; renderSessions(); });
    $('#sidebarToggle').addEventListener('click', toggleSidebar);
    $('#inspectorToggle').addEventListener('click', () => setInspector(!state.inspectorOpen));
    $('#inspectorClose').addEventListener('click', () => setInspector(false));
    $('#refreshMem').addEventListener('click', refreshMemory); $('#maintainMem').addEventListener('click', maintainMemory);
    $('#renameSessionBtn').addEventListener('click', renameSession); $('#deleteSessionBtn').addEventListener('click', () => state.current && confirmDelete(state.current.id));
    $('#themeBtn').addEventListener('click', () => openSettings('appearance'));
    $('#settingsBtn').addEventListener('click', () => openSettings('appearance')); $('#sidebarSettings').addEventListener('click', () => openSettings('appearance'));
    $('#closeSettings').addEventListener('click', () => closeSettings(true)); $('#cancelSettings').addEventListener('click', () => closeSettings(true));
    $('#saveSettings').addEventListener('click', saveSettings);
    $('#setTheme').addEventListener('change', (event) => previewTheme(event.target.value));
    $$('[data-settingtab]').forEach((button) => button.addEventListener('click', () => switchSettingsTab(button.dataset.settingtab)));
    $$('#densitySeg button').forEach((button) => button.addEventListener('click', () => { state.draftDensity = button.dataset.dens; applyDensity(state.draftDensity, false); }));
    $$('[data-memtab]').forEach((button) => button.addEventListener('click', () => {
      state.memoryTab = button.dataset.memtab;
      $$('[data-memtab]').forEach((b) => b.classList.toggle('active', b === button));
      renderMemory(state.memory);
    }));
    $('#confirmClose').addEventListener('click', closeConfirm); $('#confirmCancel').addEventListener('click', closeConfirm);
    $('#confirmAccept').addEventListener('click', async () => { const action = state.confirmAction; closeConfirm(); if (action) await action(); });
    for (const id of ['settingsModal', 'confirmModal']) {
      $('#' + id).addEventListener('click', (event) => { if (event.target.id === id) { if (id === 'settingsModal') closeSettings(true); else closeConfirm(); } });
    }
    $('#model').addEventListener('change', async () => {
      const level = await loadThinking($('#model').value, null);
      if (state.current) {
        const data = await jsend('/sessions/' + encodeURIComponent(state.current.id), 'PATCH', { model: $('#model').value, thinking: level });
        if (data.ok) { state.current.model = $('#model').value; state.current.thinking = level; updateTopbar(); }
      }
    });
    $('#thinking').addEventListener('change', async () => {
      if (state.current) {
        const data = await jsend('/sessions/' + encodeURIComponent(state.current.id), 'PATCH', { thinking: $('#thinking').value });
        if (data.ok) { state.current.thinking = $('#thinking').value; updateTopbar(); }
      }
    });
    $('#messages').addEventListener('scroll', () => {
      const box = $('#messages'); const distance = box.scrollHeight - box.scrollTop - box.clientHeight;
      state.stickToBottom = distance < 80; $('#jumpBtn').hidden = state.stickToBottom;
    });
    $('#jumpBtn').addEventListener('click', () => { state.stickToBottom = true; scrollToBottom(true); $('#jumpBtn').hidden = true; });
    $('#messagesInner').addEventListener('click', (event) => {
      const button = event.target.closest('.copy-btn'); if (!button) return;
      const code = button.closest('.code-block') && button.closest('.code-block').querySelector('code');
      if (code) copyText(code.textContent, button);
    });
    document.addEventListener('keydown', (event) => {
      const mod = event.metaKey || event.ctrlKey;
      if (mod && event.key.toLowerCase() === 'n') { event.preventDefault(); newSession(); }
      if (mod && event.key.toLowerCase() === 'k') { event.preventDefault(); $('#sessionSearch').focus(); if (isMobile()) { state.sidebarOpen = true; $('#sidebar').classList.remove('collapsed'); $('#app').classList.add('sidebar-open'); } }
      if (event.key === 'Escape') {
        if (!$('#confirmModal').hidden) closeConfirm();
        else if (!$('#settingsModal').hidden) closeSettings(true);
        else if (state.sidebarOpen) closeSidebar();
        else if (isMobile() && state.inspectorOpen) setInspector(false);
      }
    });
    document.addEventListener('click', (event) => {
      if (state.sidebarOpen && isMobile() && !event.target.closest('#sidebar') && !event.target.closest('#sidebarToggle')) closeSidebar();
      if (state.inspectorOpen && window.matchMedia('(max-width: 1240px)').matches && !event.target.closest('#inspector') && !event.target.closest('#inspectorToggle') && !event.target.closest('#settingsModal')) {
        if (event.target.closest('#main')) setInspector(false);
      }
    });
    window.addEventListener('resize', () => { if (!isMobile()) { state.sidebarOpen = false; $('#app').classList.remove('sidebar-open'); } setInspector(state.inspectorOpen); });
  }

  async function boot() {
    applyDensity(state.density, false);
    const [models, settings] = await Promise.all([jget('/models'), jget('/settings')]);
    state.models = models.ok ? (models.models || []) : [];
    state.settings = settings.ok ? (settings.settings || {}) : {};
    const storedTheme = (() => { try { return localStorage.getItem('bonsai-theme'); } catch (e) { return null; } })();
    applyTheme(storedTheme || state.settings.theme || 'graphite', false);
    fillModels($('#model'), state.settings.model || '');
    await loadThinking(state.settings.model || '', state.settings.thinking || 'default');
    bindEvents();
    // Memory is a desktop side panel by default, but an opt-in drawer on a phone;
    // otherwise a first-run inspector would cover the empty conversation.
    let inspectorPreference = null;
    try { inspectorPreference = localStorage.getItem('bonsai.inspector'); } catch (e) { /* private mode */ }
    state.inspectorOpen = inspectorPreference ? inspectorPreference === 'open' : window.innerWidth > 1240;
    setInspector(state.inspectorOpen);
    if (isMobile()) closeSidebar();
    await loadSessions();
    if (state.sessions.length) await openSession(state.sessions[0].id);
    else { renderMessages([]); renderMemory(null); updateTopbar(); }
    if (!state.models.length) toast('No model is configured yet. Add one in main Tacit Settings, then choose it in Runtime.', 'info', 7000);
    autosize();
  }

  document.addEventListener('DOMContentLoaded', boot);
})();
