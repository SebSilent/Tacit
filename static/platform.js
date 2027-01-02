/* Tacit platform panels: MCP, durable memory, Plugins, Tokens.
 *
 * These extend the existing Settings overlay rather than adding another
 * framework: harness.js already toggles every `.ho-panel` by `data-tab`, so we
 * only contribute tabs, panels and renderers. No build step, no dependencies.
 */
(function () {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  async function api(path, opts) {
    const r = await fetch(path, Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts));
    try { return await r.json(); } catch (e) { return { ok: false, error: 'bad response' }; }
  }
  const post = (p, body) => api(p, { method: 'POST', body: JSON.stringify(body || {}) });
  const put = (p, body) => api(p, { method: 'PUT', body: JSON.stringify(body || {}) });
  const patch = (p, body) => api(p, { method: 'PATCH', body: JSON.stringify(body || {}) });

  function note(text, isErr) {
    const el = $('#hoNote');
    if (!el) return;
    el.textContent = text || '';
    el.classList.toggle('err', !!isErr);
  }

  // Every action handler in this file used to call toast() with no such
  // function in scope: the POST went through, then the handler threw, the
  // panel never re-rendered, and no feedback appeared, which read as
  // "the buttons do nothing". app.js's toast lives inside its closure; this
  // reaches the same one over the bridge, and falls back to the note line.
  function toast(text, isErr) {
    if (window.Tacit && window.Tacit.toast) window.Tacit.toast(text, isErr);
    else note(text, isErr);
  }

  // ── tabs + panels ──────────────────────────────────────────────────────
  // Core tabs come from index.html. These are the ones this file adds. Anything
  // that is not plain Tacit is marked advanced and stays hidden until asked for,
  // so the settings panel opens with four tabs rather than nine.
  //
  // `general` is deliberately NOT in this list. index.html already declares that
  // button (and marks it active), so listing it here appended a *second* General
  // after the core four, General / Providers / Skills & Tools / Appearance /
  // General, plus a second element with id="panel-general", a hidden twin of
  // the one the panel actually shows. It belongs in CORE instead: a tab whose
  // button the markup owns and whose content this file renders.
  const TABS = [
    { id: 'capabilities', label: 'Capabilities', advanced: true },
    { id: 'learning', label: 'Learning', advanced: true },
    { id: 'mcp', label: 'MCP', advanced: true },
    { id: 'memory', label: 'Memory', advanced: true },
    { id: 'plugins', label: 'Plugins', advanced: true },
    { id: 'prompts', label: 'Prompts', advanced: true },
    // Automation is advanced because a scheduled task is work the harness runs
    // later with nobody watching, which is exactly the kind of thing a first run
    // should not have to discover.
    { id: 'automation', label: 'Automation', advanced: true },
  ];

  // Tabs index.html owns the button for, whose panel this file still fills.
  const CORE = ['general'];

  const ADV_KEY = 'tacit.settings.advanced';

  function advancedOn() {
    try { return localStorage.getItem(ADV_KEY) === '1'; } catch (e) { return false; }
  }

  function applyAdvanced() {
    const on = advancedOn();
    document.querySelectorAll('.ho-tab').forEach((btn) => {
      const spec = TABS.find((t) => t.id === btn.dataset.tab);
      if (spec && spec.advanced) btn.hidden = !on;
    });
    const box = $('#advWrap');
    if (box) box.classList.toggle('on', on);
    // if the tab you were on just went away, land somewhere that still exists
    const active = document.querySelector('.ho-tab.active');
    if (active && active.hidden) {
      const first = [...document.querySelectorAll('.ho-tab')].find((b) => !b.hidden);
      if (first) first.click();
    }
  }

  function install() {
    const tabs = $('#hoTabs');
    // By id, not by class: the snapshots overlay also has a .ho-body, and it
    // sits earlier in the document, so a class query landed every dynamic
    // tab panel inside that hidden overlay, the tabs clicked, the renderers
    // ran, and nothing appeared from Profile to Plugins.
    const body = $('#hoBody');
    if (!tabs || !body) return;
    TABS.forEach((t) => {
      const btn = document.createElement('button');
      btn.className = 'ho-tab';
      btn.dataset.tab = t.id;
      btn.textContent = t.label;
      tabs.appendChild(btn);
      const panel = document.createElement('section');
      panel.className = 'ho-panel';
      panel.id = 'panel-' + t.id;
      panel.hidden = true;
      body.appendChild(panel);
    });
    tabs.addEventListener('click', (e) => {
      const btn = e.target.closest('.ho-tab');
      if (!btn) return;
      // harness.js already shows and hides the panels by data-tab; this only
      // renders the content, for the tabs this file knows how to draw, the
      // ones it added, and the core ones it renders (general).
      const id = btn.dataset.tab;
      if (!TABS.some((t) => t.id === id) && !CORE.includes(id)) return;
      render(id);
    });

    const adv = document.createElement('label');
    adv.className = 'chk adv-switch';
    adv.id = 'advWrap';
    adv.title = 'Show the optional systems: capabilities, MCP, memory and plugins';
    adv.innerHTML = '<input type="checkbox" id="advToggle"> advanced';
    tabs.appendChild(adv);
    const cb = $('#advToggle');
    cb.checked = advancedOn();
    cb.addEventListener('change', () => {
      try { localStorage.setItem(ADV_KEY, cb.checked ? '1' : '0'); } catch (e) { /* ignore */ }
      applyAdvanced();
    });
    applyAdvanced();

    // the per-session snapshots overlay, reached from the top bar
    const btn = $('#snapBtn');
    if (btn) btn.addEventListener('click', openSnapshots);
    const close = $('#snapClose');
    if (close) close.addEventListener('click', closeSnapshots);
    const ov = $('#snapOverlay');
    if (ov) ov.addEventListener('click', (e) => { if (e.target === ov) closeSnapshots(); });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && ov && !ov.hidden) closeSnapshots();
    });
  }

  function render(tab) {
    if (tab === 'general') renderGeneral();
    else if (tab === 'capabilities') renderCapabilities();
    else if (tab === 'learning') renderLearning();
    else if (tab === 'mcp') renderMcp();
    else if (tab === 'memory') renderMemory();
    else if (tab === 'plugins') renderPlugins();
    else if (tab === 'prompts') renderPrompts();
    else if (tab === 'automation') renderAutomation();
  }

  // ── Automation ───────────────────────────────────────────────────────
  // Scheduled tasks, in the person's own words: what fires, when, into which
  // session, and what happened last time it did. The store is one JSON file and
  // this panel edits that file, so a task added by the agent and a task added
  // here are the same object with the same controls.
  async function renderAutomation() {
    const panel = $('#panel-automation');
    if (!panel) return;
    panel.innerHTML = '<div class="ho-loading">Loading tasks…</div>';
    const d = await api('/api/schedule');
    const rows = d.tasks || [];
    const row = (t) => `
      <div class="tool-row ${t.active ? '' : 'off'} sched-row" data-id="${esc(t.id)}">
        <span class="tool-name">${esc(t.title)}</span>
        <span class="tool-desc">${esc(t.prompt)}
          <br><span class="ho-sub sm">${esc(t.next ? 'next ' + t.next : 'finished')}
            · ${esc(t.runs || 0)} run(s)${t.last_status ? ' · last ' + esc(t.last_status) : ''}
            · target ${esc(t.target === 'new' ? 'a new session' : (t.target === 'this' ? 'this session' : t.target))}</span></span>
        <span class="badge">${t.active ? 'active' : 'paused'}</span>
        <button class="ho-btn small" data-act="sched-run">${icon('play')}Run now</button>
        <button class="ho-btn small" data-act="sched-pause">${t.active ? 'Pause' : 'Resume'}</button>
        <button class="ho-btn small danger" data-act="sched-del">Delete</button>
      </div>`;
    panel.innerHTML = `
      <div class="ho-toolbar">
        <span class="ho-sub">Instructions the harness delivers at a time you set.
          Off by default; nothing runs and nothing is offered until it is on.</span>
        ${d.pinned
          ? `<span class="badge">pinned ${d.enabled ? 'on' : 'off'} by TACIT_SCHEDULE</span>`
          : `<button class="tgl ${d.enabled ? 'on' : ''}" id="schedToggle" role="switch" aria-checked="${!!d.enabled}"
               title="${d.enabled ? 'Turn scheduled tasks off' : 'Turn scheduled tasks on'}"><span class="tgl-knob"></span></button>
             <span class="ho-sub sm">${d.enabled ? 'running' : 'off'}</span>`}
        <span class="badge ${d.consent ? 'on' : ''}">agent may schedule: ${d.consent ? 'yes' : 'no'}</span>
        <button class="ho-btn small" id="schedConsentBtn">${d.consent ? 'Revoke' : 'Allow'} the agent</button>
      </div>
      <div class="ho-sub sm">The agent asks once before its first task; ${esc(d.path || '')} is the file either way.</div>
      <div class="mcp-add">
        <input class="mcp-in" id="schedTitle" placeholder="Standup note" spellcheck="false">
        <input class="mcp-in" id="schedPrompt" placeholder="what to deliver" spellcheck="false">
        <input class="mcp-in" id="schedStart" placeholder="2026-01-05T09:00" spellcheck="false">
        <input class="mcp-in" id="schedRule" placeholder="RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR" spellcheck="false">
        <select class="git-select" id="schedTarget" style="max-width:12rem">
          <option value="new">a new session</option>
          <option value="this">this session</option>
        </select>
        <button class="ho-btn small primary" id="schedAdd">Add task</button>
      </div>
      ${rows.length ? `<div class="tool-list">${rows.map(row).join('')}</div>`
        : '<div class="ho-sub sm">No tasks yet.</div>'}`;

    const toggle = $('#schedToggle');
    if (toggle) toggle.addEventListener('click', async () => {
      const on = !toggle.classList.contains('on');
      const r = await post('/api/schedule/enabled', { enabled: on });
      if (!r.ok) { note(r.error || 'could not change the setting', true); renderAutomation(); return; }
      note(`scheduled tasks ${on ? 'on' : 'off'}`);
      renderAutomation();
    });
    const consent = $('#schedConsentBtn');
    if (consent) consent.addEventListener('click', async () => {
      const r = await post('/api/schedule/consent', { granted: !d.consent });
      if (!r.ok) { note(r.error || 'could not change consent', true); return; }
      note(r.consent ? 'the agent may create scheduled tasks' : 'consent revoked');
      renderAutomation();
    });
    const add = $('#schedAdd');
    if (add) add.addEventListener('click', async () => {
      const body = { title: $('#schedTitle').value.trim(), prompt: $('#schedPrompt').value.trim(),
                     dtstart: $('#schedStart').value.trim(), rrule: $('#schedRule').value.trim(),
                     target: $('#schedTarget').value };
      if (!body.title || !body.prompt || !body.dtstart) {
        note('a title, an instruction and a start time are all needed', true); return;
      }
      const r = await post('/api/schedule/create', body);
      if (!r.ok) { note(r.error || 'could not create the task', true); return; }
      note(`scheduled ${r.task.id}: next ${r.task.next}`);
      renderAutomation();
    });
    panel.querySelectorAll('[data-act]').forEach((btn) => btn.addEventListener('click', async (e) => {
      const id = e.target.closest('.sched-row').dataset.id;
      const act = btn.dataset.act;
      if (act === 'sched-del') {
        const ok = await window.Tacit.confirm({
          title: 'Delete this scheduled task?',
          body: 'It stops delivering. Nothing already sent is undone.',
          okLabel: 'Delete', danger: true });
        if (!ok) return;
        const r = await post('/api/schedule/remove', { id });
        if (!r.ok) { note(r.error || 'could not delete', true); return; }
        note('task deleted'); renderAutomation(); return;
      }
      if (act === 'sched-run') {
        const r = await post('/api/schedule/run', { id });
        note(r.ok ? 'delivered now' : (r.error || r.reason || 'could not deliver'), !r.ok);
        renderAutomation(); return;
      }
      const row = e.target.closest('.sched-row');
      const paused = row.querySelector('.badge').textContent === 'paused';
      const r = await post('/api/schedule/edit', { id, active: paused });
      if (!r.ok) { note(r.error || 'could not change the task', true); return; }
      note(paused ? 'resumed' : 'paused'); renderAutomation();
    }));
  }

  // ── Prompts ──────────────────────────────────────────────────────────
  // Title and text, nothing else. The inventory comes from /api/prompts, which
  // reads the constants that send them, so this file holds no copy of any prompt
  // and cannot drift from one. `<details>` needs no click handler.
  async function renderPrompts() {
    const panel = $('#panel-prompts');
    panel.innerHTML = '<div class="ho-loading">Loading…</div>';
    // The standing prefix is rebuilt from the session's folder, so ask about it.
    const T = window.Tacit || {};
    const q = '?sid=' + encodeURIComponent(T.getSid ? T.getSid() : '')
      + '&project=' + encodeURIComponent(T.getWorkdir ? T.getWorkdir() : '');
    const [res, per] = await Promise.all([
      api('/api/prompts' + q),
      api('/api/persona').catch(() => null),
    ]);
    if (!res || !res.ok || !res.groups) {
      panel.innerHTML = `<p class="hint err">${esc((res || {}).error
        || 'could not read the prompt inventory')}</p>`;
      return;
    }
    const personaHtml = (per && per.ok) ? personaCard(per) : '';
    const item = (name, text) => `<div class="pc-item"><div class="pc-name">${esc(name)}</div>`
      + `<pre class="pc-text">${esc(text)}</pre></div>`;
    const live = res.live || {};
    const mode = { agent: 'Agent mode', subagent: 'Sub-agent mode',
                   readonly: 'Read-only mode', chat: 'Chat mode' };
    const now = ['agent', 'subagent', 'readonly', 'chat']
      .filter((k) => live[k]).map((k) => item(mode[k], live[k])).join('');
    const extra = (live.blocks || []).map((b) => item(b.name, b.text)).join('');
    panel.innerHTML = personaHtml + (now || extra
      ? `<details class="pc-group" open><summary>${icon('chevron', 'pc-ic')}Current prompt</summary>${now}${extra}</details>`
      : '')
      + (res.groups || []).map((g) => `<details class="pc-group"><summary>${icon('chevron', 'pc-ic')}${esc(g.label)}</summary>`
        + g.items.map((i) => item(i.name, i.text)).join('') + `</details>`).join('');

    if (per && per.ok) wirePersona(panel);
  }

  function personaCard(p) {
    const mode = p.mode || 'off';
    const seg = (p.modes || ['off', 'add', 'replace'])
      .map((m) => `<button type="button" class="seg-btn${m === mode ? ' active' : ''}" data-pmode="${m}">${m}</button>`)
      .join('');
    const warn = mode === 'replace'
      ? `<p class="hint err persona-warn">Replace swaps the harness identity for your persona and can break the operating rules the tools rely on. Use Add unless you know exactly why.</p>`
      : '';
    return `<div class="pc-group persona"><div class="persona-head">
        <span class="pc-name">Persona</span>
        <span class="seg" id="personaSeg">${seg}</span></div>
        <p class="ho-sub sm persona-hint">off = nothing added. add = harness prompt, then the persona. replace = the persona takes the place of the identity block only.</p>
        <div id="personaWarnSlot">${warn}</div>
        <textarea id="personaText" class="persona-text" rows="5" spellcheck="false"
          placeholder="Optional. e.g. Terse. No preamble. Give the command to run, not a paragraph about it.">${esc(p.text || '')}</textarea>
        <button class="ho-btn small primary" id="personaSave">Save persona</button>
        <span class="ho-sub sm" id="personaNote"></span>
      </div>`;
  }

  function wirePersona(panel) {
    const seg = panel.querySelector('#personaSeg');
    const text = panel.querySelector('#personaText');
    const note = panel.querySelector('#personaNote');
    let mode = panel.querySelector('.seg-btn.active') ? panel.querySelector('.seg-btn.active').dataset.pmode : 'off';
    if (seg) seg.addEventListener('click', (e) => {
      const b = e.target.closest('[data-pmode]');
      if (!b) return;
      mode = b.dataset.pmode;
      seg.querySelectorAll('.seg-btn').forEach((x) => x.classList.toggle('active', x === b));
      panel.querySelector('#personaWarnSlot').innerHTML = mode === 'replace'
        ? '<p class="hint err persona-warn">Replace swaps the harness identity for your persona and can break the operating rules the tools rely on. Use Add unless you know exactly why.</p>'
        : '';
      if (!text.value.trim() && mode !== 'off') note.textContent = 'persona text is empty; it stays off until you write one';
    });
    const save = panel.querySelector('#personaSave');
    if (save) save.addEventListener('click', async () => {
      const r = await post('/api/persona', { mode, text: text.value });
      if (r && r.ok) { note.textContent = `saved (${r.mode})`; renderPrompts(); }
      else { note.textContent = (r && r.error) || 'could not save'; }
    });
  }

  // ── General ────────────────────────────────────────────────────────────
  // Was "Profile": the selector and nothing else. Item 6 moves the sections
  // that lived in the harness's Skills & Tools tab into it, Permissions,
  // Server, Auto-Updater, so each setting has one home. The token tables
  // that once sat under this tab were removed at the operator's request: the
  // numbers live in the backend's own accounting, and the tab's job is to
  // choose a bundle, not to report on it.
  // Deleted sessions and the two limits that bound the trash. The confirm dialogs
  // raised from here go through the app's in-app frontend overlay, not a native
  // window.confirm, so a destructive choice is made inside the interface's context.
  function trSection(t) {
    if (!t || !t.ok) return '';
    const MB = 1024 * 1024;
    const mb = t.max ? (Math.round(t.max / MB * 100) / 100) : 0;
    const items = (t.items || []).slice(0, 40);
    const age = (ts) => {
      const d = Math.floor((Date.now() / 1000 - ts) / 86400);
      return d <= 0 ? 'today' : d + 'd ago';
    };
    const rows = items.map((i) =>
      '<div class="tok-row"><span class="tok-label">' + esc(i.title) + '</span>'
      + '<span class="tok-value">' + esc(fmt(i.bytes)) + ' B</span>'
      + '<span class="tok-hint">' + esc(age(i.deleted_at)) + ' \u00b7 ' + i.messages + ' msg</span>'
      + '<button class="ho-btn small" data-restore="' + esc(i.sid) + '">Restore</button>'
      + '<button class="ho-btn small danger" data-purge="' + esc(i.sid) + '">Delete forever</button></div>'
    ).join('');
    return `<div class="ho-section">Deleted sessions <span class="ho-count">${t.count}</span></div>
      <div class="tool-row" data-perm="trash">
        <span class="tool-name">Trash limits</span>
        <span class="tool-desc">A deleted session's conversation is kept here for the set number of days, or until the size limit fills (oldest deletion evicted first). Its snapshots are removed at delete time.</span>
        <label class="ho-sub sm">MB<input class="mcp-in sm" id="trMax" type="number" min="0" step="10" value="${mb}"></label>
        <label class="ho-sub sm">days<input class="mcp-in sm" id="trDays" type="number" min="0" value="${t.days}"></label>
        <button class="ho-btn small" id="trSave">Save</button>
        <button class="ho-btn small danger" id="trEmpty">Empty</button>
      </div>
      ${items.length ? `<div class="tok-table">${rows}</div>` : '<div class="ho-empty sm">Nothing in the trash.</div>'}`;
  }

  async function renderGeneral() {
    const panel = $('#panel-general');
    panel.innerHTML = '<div class="ho-loading">Loading…</div>';
    // Tools are managed on the Skills & Tools tab only (one home per setting);
    // General fetches the server status, which now also reports the MCP
    // helper gate so the automatic on/off is visible where it is configured.
    const [pf, vcs, dg, snd, au, srv, procs, lim, fb, sm, sdo, tr] = await Promise.all([
      api('/api/profiles'),
      api('/api/harness/version-control'),
      api('/api/harness/deliver-guarantee'),
      api('/api/harness/sound'),
      api('/api/autoupdater/status'),
      api('/api/server/status').catch(() => null),
      api('/api/processes').catch(() => ({ processes: [] })),
      api('/api/harness/limits').catch(() => null),
      api('/api/harness/fallback-model').catch(() => null),
      api('/api/harness/summariser-model').catch(() => null),
      api('/api/harness/sudo').catch(() => null),
      api('/api/trash').catch(() => null),
    ]);

    // The caps one turn pays, with the bounds the server clamps to, so the form
    // cannot offer a number the route would refuse.
    const L = (lim && lim.ok ? lim.limits : null) || {};
    const B = (lim && lim.ok ? lim.bounds : null) || {};
    const budgetField = (key, label, hint) => {
      const b = B[key] || { min: 0, max: 9999 };
      return `<label class="ho-sub sm" title="${esc(hint)}">${label}`
        + `<input class="mcp-in sm" id="lim-${key}" type="number" `
        + `min="${b.min}" max="${b.max}" value="${L[key] != null ? L[key] : ''}"></label>`;
    };
    const budgetHtml = !(lim && lim.ok) ? '' : `
      <div class="ho-section">Turn budget</div>
      ${lim.pinned && lim.pinned.length
        ? `<p class="hint sm err">Pinned by the environment: <code>${esc(lim.pinned.join(', '))}</code>. `
          + 'Those variables outrank what is saved here, so these are the numbers the next turn pays.</p>'
        : ''}
      <div class="mcp-add">
        ${budgetField('max_steps', 'Steps per turn',
          'Tool calls one turn may take before it is asked to wrap up.')}
        ${budgetField('subagent_steps', 'Steps per sub-agent',
          'The same cap, applied to one delegated task.')}
        ${budgetField('research_steps', 'Steps per research aspect',
          'The same cap, applied to one aspect of a research sweep.')}
        ${budgetField('assistant_steps', 'Steps per Assistant reply',
          'Reads the side pane may take with its tools armed, before it is asked to answer without them.')}
        ${budgetField('turn_token_budget', 'Token cap per turn',
          'Tokens one turn may bill before it stops and reports. 0 means no cap.')}
        <button class="ho-btn small" id="limSave">Save</button>
      </div>`;

    // A session pointed at a model this machine no longer has used to be run on the
    // first row of the registry, silently, at that model's cost and context window.
    // The two honest answers are a backup a person chose and a turn that stops and
    // says so, so the choice belongs here rather than in an environment variable.
    const fbOk = !!(fb && fb.ok);
    const fbList = fbOk ? (fb.models || []) : [];
    const fbRef = fbOk ? String(fb.fallback_model || '') : '';
    const smOk = !!(sm && sm.ok);
    const smList = smOk ? (sm.models || []) : [];
    const smRef = smOk ? String(sm.summariser_model || '') : '';
    // The two selects of one picker row, shared by the fallback and summariser
    // rows: provider first, then that provider's models. A ref saved by hand, or
    // set in the environment, that the registry no longer lists is shown as
    // itself — the picker must report what is stored, not what would resolve, or
    // the broken value stays invisible.
    const pickerRow = (id, list, ref, emptyLabel) => {
      const chosen = list.find((m) => m.id === ref) || null;
      const providers = [];
      list.forEach((m) => { if (providers.indexOf(m.provider) < 0) providers.push(m.provider); });
      const stale = !!(ref && !chosen);
      const provider = (chosen && chosen.provider) || (stale ? ref.split('/')[0] : '');
      if (stale && providers.indexOf(provider) < 0) providers.push(provider);
      const models = list.filter((m) => m.provider === provider);
      const opt = (v, label, on) =>
        `<option value="${esc(v)}"${on ? ' selected' : ''}>${esc(label)}</option>`;
      return `
          <select class="ctl-select as-sel" id="${id}Provider" aria-label="Provider">
            ${opt('', emptyLabel, !ref)}
            ${providers.map((p) => opt(p, p, p === provider && !!ref)).join('')}
          </select>
          <select class="ctl-select as-sel" id="${id}Model" aria-label="Model">
            ${opt('', emptyLabel, !ref)}
            ${stale ? opt(ref, ref + ' · not in the registry', true) : ''}
            ${models.map((m) => opt(m.id, m.name || m.id, m.id === ref)).join('')}
          </select>`;
    };
    const fallbackHtml = !fbOk ? '' : `
      <div class="tool-row" data-perm="fallback-model">
        <span class="tool-name">Fallback model</span>
        <span class="tool-desc">No fallback by default. A session whose model is gone runs on this one
          instead; with no fallback the turn stops and says which model it could not find, instead of
          quietly paying for a different one. <code>TACIT_FALLBACK_MODEL</code> outranks what is saved
          here.</span>
        <div class="as-row as-pickers">${pickerRow('fb', fbList, fbRef, '(no fallback)')}
        </div>
      </div>`;
    // The model that writes compaction notes. Empty means the session's own model,
    // which is the honest default — but a fold on a large thinking model is minutes
    // of latency a person waits on with nothing else happening, and a small fast
    // model nominated here is how that wait is bought down. The note's author is
    // named in every notice that reports a summary, so the choice stays visible.
    const summariserHtml = !smOk ? '' : `
      <div class="tool-row" data-perm="summariser-model">
        <span class="tool-name">Summariser model</span>
        <span class="tool-desc">The session's own model by default. Compaction runs on this one instead;
          a small fast model keeps a fold to seconds where a thinking model spends minutes. If the
          session's model is gone, the fallback model writes the note instead. The note's author is
          named in the notice that reports it.</span>
        <div class="as-row as-pickers">${pickerRow('sm', smList, smRef, '(the session\'s own)')}
        </div>
      </div>`;

    // A restart that failed leaves no server standing to report it, so the watcher
    // writes the outcome to disk and whichever server comes back, including one a
    // person started by hand, hands it over. the deleted plan item 4: failure has to surface
    // here, not only in a restart.log nobody opens.
    const lr = (srv || {}).last_restart;
    const byHand = lr && lr.cmd && lr.cmd.length
      ? esc(lr.cmd.join(' '))
      : ((navigator.userAgent || '').includes('Windows') ? 'run.bat' : './run.sh');
    const restartWarn = lr && lr.state === 'failed'
      ? `<p class="hint err">restart failed (${esc(lr.stage || 'unknown stage')}), `
        + `${esc(lr.detail || 'the replacement server never came up')}. Start Tacit by hand with `
        + `<code>${byHand}</code>, then read <code>~/.tacit/restart.log</code>.</p>`
      : '';

    const profileRow = (p) => `
      <div class="prof-row ${p.active ? 'on' : ''}" data-name="${esc(p.name)}">
        <span class="prof-name">${esc(p.label)}</span>
        <span class="badge">${esc(p.cost_display)} tokens</span>
        ${p.active ? '<span class="badge on">active</span>' : `<button class="ho-btn small" data-act="apply">Apply</button>`}
        <span class="prof-desc">${esc(p.description)}</span>
        ${p.builtin ? '' : '<button class="ho-btn small danger icon-only" data-act="del" title="Remove" aria-label="Remove">' + icon('close') + '</button>'}
      </div>`;
    const profiles = (pf.profiles || []).map(profileRow).join('');

    const vcsOn = !!(vcs || {}).allow_version_control;
    // Sudo is a Linux and macOS capability, and where the binary does not exist there is
    // nothing to switch: the row is not rendered at all, rather than rendered to explain
    // its own absence to every Windows install. Where it does exist the row has to keep
    // two states apart, on with nothing saved and armed, because a plain switch would
    // read "on" for a machine with the toggle up and no password to feed anything to.
    const sd = sdo || {};
    const sudoSaved = sd.saved_at ? new Date(sd.saved_at * 1000).toLocaleString() : 'never';
    const sudoForm = (!sdo || !sd.available || !sd.enabled) ? '' : `
      <div class="mcp-add">
        <input class="mcp-in" id="sudoPass" type="password" spellcheck="false"
               autocomplete="new-password"
               placeholder="${sd.has_password ? 'replace the saved password' : 'sudo password'}">
        <button class="ho-btn small" id="sudoSave">Save</button>
        ${sd.has_password ? '<button class="ho-btn small danger" id="sudoClear">Forget</button>' : ''}
        <span class="ho-sub sm">saved ${esc(sudoSaved)}</span>
      </div>
      <p class="hint sm">${esc(sd.protection || '')}</p>`;
    const sudoRow = !sd.available ? '' : `
      <div class="tool-row ${sd.enabled ? '' : 'off'}" data-perm="sudo">
        <span class="tool-name">Sudo</span>
        <span class="tool-desc">Off by default. When it is on and a password is saved, a
          <code>sudo</code> command the agent runs is given that password, so a turn can
          install a package or restart a service without anyone typing into a terminal the
          agent does not have. That is root on this machine for the length of a turn, which
          is why it starts off and why the password is not kept in the same file as the
          sound switches.</span>
        <button class="tgl ${sd.enabled ? 'on' : ''}" data-act="toggle-sudo" role="switch"
                aria-checked="${sd.enabled ? 'true' : 'false'}" title="${sd.enabled ? 'Disable' : 'Enable'}">
          <span class="tgl-knob"></span>
        </button>
      </div>${sudoForm}`;
    const dgOn = !!(dg || {}).deliver_guarantee;
    const sndOn = (snd || {}).turn_sound !== false;
    const alertOn = (snd || {}).alert_sound === true;
    const auOn = !!(au || {}).enabled;
    const lastCheck = (au || {}).last_check ? new Date(au.last_check * 1000).toLocaleString() : 'never';
    const lastUpdate = (au || {}).last_update ? new Date(au.last_update * 1000).toLocaleString() : 'never';
    const version = (au || {}).last_version ? String(au.last_version) : '';
    // The checkout's own version, from the same VERSION file the updater reads.
    // It belongs beside the remote comparison: "Up to date, version X" means
    // nothing until you can see which X it is talking about.
    const localVersion = (au || {}).local_version ? String(au.local_version) : '';

    panel.innerHTML = `
      <div class="ho-section">Profile <span class="ho-sub sm">a named bundle of cost and containment</span></div>
      <div class="prof-list">${profiles}</div>
      <div class="mcp-add">
        <input class="mcp-in" id="profName" placeholder="save current setup as…" spellcheck="false">
        <button class="ho-btn small" id="profSave">Save profile</button>
        <span class="ho-sub sm">Switching a profile applies immediately.</span>
      </div>

      <div class="ho-section">Permissions <span class="ho-sub sm">what the agent may do on its own</span></div>
      <div class="tool-row ${vcsOn ? '' : 'off'}" data-perm="version-control">
        <span class="tool-name">Version control</span>
        <span class="tool-desc">Off by default. Left to itself a model commits and pushes far more than
          anyone asked for. The Git panel is the deliberate route; turn this on to let the agent run
          git commands on its own.</span>
        <button class="tgl ${vcsOn ? 'on' : ''}" data-act="toggle-vcs" role="switch" aria-checked="${vcsOn}" title="${vcsOn ? 'Disable' : 'Enable'}">
          <span class="tgl-knob"></span>
        </button>
      </div>
      ${sudoRow}
      <div class="tool-row ${dgOn ? '' : 'off'}" data-perm="deliver-guarantee">
        <span class="tool-name">Delivery guarantee</span>
        <span class="tool-desc">On by default. When a turn would end without the file the task names,
          the harness orders it written, makes it run, and spends the last rounds landing the
          artifact instead of dying with one in hand. Off is the raw mode: no forcing, no
          verification rounds, and the turn ends when the agent ends it.</span>
        <button class="tgl ${dgOn ? 'on' : ''}" data-act="toggle-dg" role="switch" aria-checked="${dgOn}" title="${dgOn ? 'Disable' : 'Enable'}">
          <span class="tgl-knob"></span>
        </button>
      </div>

      ${fallbackHtml}

      ${summariserHtml}

      <div class="ho-section">Interface</div>
      <div class="tool-row ${sndOn ? '' : 'off'}" data-perm="turn-sound">
        <span class="tool-name">Turn-end sound</span>
        <span class="tool-desc">On by default. A short two-note chime when a turn finishes, a
          rising pair for a finished turn, a lower one for a turn that ended on an error. It
          plays whether or not this tab is in front of you, which is the whole point. Stored
          on the server, so every device pointed at this install agrees.</span>
        <button class="tgl ${sndOn ? 'on' : ''}" data-act="toggle-sound" role="switch" aria-checked="${sndOn}" title="${sndOn ? 'Disable' : 'Enable'}">
          <span class="tgl-knob"></span>
        </button>
      </div>
      <div class="tool-row ${alertOn ? '' : 'off'}" data-perm="alert-sound">
        <span class="tool-name">Mid-turn sounds</span>
        <span class="tool-desc">Off by default. Two chimes that fire while work is still
          running: a drop in pitch when the token budget warning triggers, and one soft tick
          each time an autonomous cycle starts. Separate from the turn-end chime because these
          repeat on their own - a loop left running for hours would otherwise make a noise every
          cycle whether or not anyone is listening. Also stored on the server.</span>
        <button class="tgl ${alertOn ? 'on' : ''}" data-act="toggle-alert-sound" role="switch" aria-checked="${alertOn}" title="${alertOn ? 'Disable' : 'Enable'}">
          <span class="tgl-knob"></span>
        </button>
      </div>

      <div class="tool-row" data-perm="chime-audition">
        <span class="tool-name">Chime audition</span>
        <span class="tool-desc">Plays all four (finished, error, budget warning, cycle tick) past
          both switches, so you hear what the two toggles above actually control. The pitches were
          separated by contour and register rather than by ear, and nobody has listened since.</span>
        <button class="ho-btn small" id="chimePreviewBtn">Hear them</button>
      </div>

      <div class="tool-row" data-perm="density">
        <span class="tool-name">Transcript density</span>
        <span class="tool-desc">How much vertical room the transcript gives its rows.
          Compact fits more of a turn on screen; roomy is easier to read for long.
          Applies to this browser only - it is a view preference, not part of the session,
          so a fork or reload of the same session keeps your choice and nothing about the
          transcript changes.</span>
        <!-- The order matches the Bonsai console's control, same three states, so the
             two settings pages read as one platform and a hand that learned one knows the other. -->
        <div class="seg" id="densitySeg">
          <button data-dens="compact">Compact</button>
          <button data-dens="default">Default</button>
          <button data-dens="roomy">Roomy</button>
        </div>
      </div>

      <div class="ho-section">Server</div>
      <div class="tool-row" data-perm="restart">
        <span class="tool-name">Restart</span>
        <span class="tool-desc">${srv ? `listening on ${esc(srv.host)}:${esc(srv.port)} · pid ${esc(srv.pid)}` : `status unavailable, if a restart did not bring the server back, start it by hand with <code>${byHand}</code>`}.
          Stop this process and start a fresh one on the same port. The browser reconnects on its own;
          a turn that is running is cut off.</span>
        <button class="ho-btn small danger" id="srvRestartBtn">Restart</button>
      </div>
      ${restartWarn}
      <div class="tool-row" data-perm="mcp-helpers">
        <span class="tool-name">MCP helper tools</span>
        <span class="tool-desc">${(srv || {}).mcp_servers
          ? `offered to the agent - ${esc(srv.mcp_servers)} server(s) configured. With none configured the four helper schemas are hidden from the model automatically.`
          : 'hidden - no MCP server configured. The four helper schemas (mcp_list_servers, mcp_search_tools, mcp_activate_tools, mcp_call) cost nothing and appear automatically the moment a server is added in the MCP tab.'}</span>
        <span class="badge ${(srv || {}).mcp_servers ? 'on' : ''}">${(srv || {}).mcp_servers ? 'on' : 'off'}</span>
      </div>
      ${trSection(tr)}
      ${budgetHtml}
      <div class="ho-section">Tacit processes <span class="ho-count">${(procs.processes || []).length}</span></div>
      ${(procs.processes || []).length ? `<div class="tok-table">${(procs.processes || []).map((p) =>
        `<div class="tok-row"><span class="tok-label">${esc(p.role)}${p.session ? ' · ' + esc(p.session) : ''}</span>` +
        `<span class="tok-value">pid ${esc(p.pid)}</span>` +
        `<span class="tok-hint">started ${esc(new Date((p.started || 0) * 1000).toLocaleString())}</span></div>`).join('')}</div>`
      : '<div class="ho-empty sm">No Tacit child processes running.</div>'}

      <div class="ho-section">Auto-Updater</div>
      <div class="tool-row ${auOn ? '' : 'off'}" data-perm="autoupdater-enabled">
        <span class="tool-name">Auto-updater</span>
        <span class="tool-desc">On by default. Checks GitHub for new commits every hour and can pull
          changed files automatically. Tacit has no releases - every push is an update.
          ${localVersion ? `This checkout: <code>${esc(localVersion)}</code>.`
            : 'This install has no VERSION file, so it predates version tracking.'}</span>
        <button class="tgl ${auOn ? 'on' : ''}" data-act="toggle-au" role="switch" aria-checked="${auOn}" title="${auOn ? 'Disable' : 'Enable'}">
          <span class="tgl-knob"></span>
        </button>
      </div>
      <div class="tool-row" data-perm="autoupdater-check" id="auCheckRow">
        <span class="tool-name">Check for updates</span>
        <span class="tool-desc">Manually check GitHub for new commits and changed files.</span>
        <button class="ho-btn small" id="auCheckBtn">Check now</button>
      </div>
      <div class="tool-row" data-perm="autoupdater-pull" id="auPullRow" hidden>
        <span class="tool-name">Pull updates</span>
        <span class="tool-desc">Download and apply the available updates from GitHub.</span>
        <button class="ho-btn small primary" id="auPullBtn">Pull updates</button>
      </div>
      <div class="tool-row" data-perm="autoupdater-status" id="auStatusRow" hidden>
        <span class="tool-name">Status</span>
        <span class="tool-desc" id="auStatusText"></span>
        <span class="tool-spacer"></span>
      </div>`;

    panel.querySelectorAll('.prof-row').forEach((row) => {
      const name = row.dataset.name;
      const apply = row.querySelector('[data-act="apply"]');
      if (apply) apply.addEventListener('click', async () => {
        note(`applying ${name}…`);
        const r = await post(`/api/profiles/${encodeURIComponent(name)}/apply`);
        note(r.ok ? `${name} applied (${esc(fmt((r.cost || {}).total))} tokens of extras)`
                  : (r.error || 'failed'), !r.ok);
        renderGeneral();
      });
      const del = row.querySelector('[data-act="del"]');
      if (del) del.addEventListener('click', async () => {
        const T = window.Tacit || {};
        const ok = await T.confirm({
          title: `Delete profile "${name}"?`,
          body: 'Sessions pointed at it fall back to the default profile.',
          okLabel: 'Delete', danger: true,
        });
        if (!ok) return;
        await api('/api/profiles/' + encodeURIComponent(name), { method: 'DELETE' });
        renderGeneral();
      });
    });
    $('#profSave').addEventListener('click', async () => {
      const name = $('#profName').value.trim();
      if (!name) { note('give the profile a name', true); return; }
      const r = await post('/api/profiles', { name });
      note(r.ok ? `saved profile "${r.name}"` : (r.error || 'failed'), !r.ok);
      if (r.ok) renderGeneral();
    });

    const limSave = panel.querySelector('#limSave');
    if (limSave) limSave.addEventListener('click', async () => {
      const body = {};
      for (const key of ['max_steps', 'subagent_steps', 'research_steps',
                         'assistant_steps', 'turn_token_budget']) {
        const el = panel.querySelector('#lim-' + key);
        if (el) body[key] = el.value;
      }
      limSave.disabled = true;
      const r = await post('/api/harness/limits', body);
      limSave.disabled = false;
      if (!r.ok) { note(r.error || 'could not save the budgets', true); return; }
      note('turn budgets saved: the next turn pays them');
      renderGeneral();
    });

    panel.querySelector('[data-act="toggle-vcs"]').addEventListener('click', async e => {
      const btn = e.target.closest('[data-act="toggle-vcs"]');
      const enable = !btn.classList.contains('on');
      const r = await post('/api/harness/version-control', { allow: enable });
      if (!r.ok) { note(r.error || 'Could not change that setting', true); return; }
      btn.classList.toggle('on', enable);
      btn.setAttribute('aria-checked', enable);
      btn.closest('.tool-row').classList.toggle('off', !enable);
      note(enable ? 'the agent may now run version-control commands'
                  : 'version control is off for the agent');
    });

    // Both of these re-render the panel instead of updating the button in place,
    // because the row's shape changes with its state: turning sudo on reveals the
    // password field, and saving a password reveals the Forget button.
    const sudoBtn = panel.querySelector('[data-act="toggle-sudo"]');
    if (sudoBtn) sudoBtn.addEventListener('click', async () => {
      const enable = !sudoBtn.classList.contains('on');
      const r = await post('/api/harness/sudo', { enabled: enable });
      if (!r.ok) { note(r.error || 'could not change that', true); return; }
      note(r.armed ? 'sudo is armed: a sudo command gets the saved password'
                   : (enable ? 'sudo is on and nothing is saved to feed it yet'
                             : 'sudo is off: the agent gets no password'));
      renderGeneral();
    });

    const saveSudoPassword = async () => {
      const field = panel.querySelector('#sudoPass');
      const pw = field ? field.value : '';
      if (!pw) { note('type the password first', true); return; }
      const r = await post('/api/harness/sudo', { password: pw });
      // Wiped before anything is reported: a save that fails on a newline still put
      // the secret in the DOM, and the panel is re-rendered either way.
      if (field) field.value = '';
      if (!r.ok) { note(r.error || 'could not save that', true); return; }
      note(r.armed ? 'sudo password saved and encrypted: the switch is armed'
                   : 'sudo password saved and encrypted');
      renderGeneral();
    };
    const sudoSave = panel.querySelector('#sudoSave');
    if (sudoSave) sudoSave.addEventListener('click', saveSudoPassword);
    const sudoPass = panel.querySelector('#sudoPass');
    if (sudoPass) sudoPass.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') saveSudoPassword();
    });
    const sudoForget = panel.querySelector('#sudoClear');
    if (sudoForget) sudoForget.addEventListener('click', async () => {
      const r = await post('/api/harness/sudo', { clear_password: true });
      if (!r.ok) { note(r.error || 'could not clear that', true); return; }
      note('sudo password forgotten; the switch itself is unchanged');
      renderGeneral();
    });

    panel.querySelector('[data-act="toggle-dg"]').addEventListener('click', async e => {
      const btn = e.target.closest('[data-act="toggle-dg"]');
      const enable = !btn.classList.contains('on');
      const r = await post('/api/harness/deliver-guarantee', { deliver_guarantee: enable });
      if (!r.ok) { note(r.error || 'Could not change that setting', true); return; }
      btn.classList.toggle('on', enable);
      btn.setAttribute('aria-checked', enable);
      btn.closest('.tool-row').classList.toggle('off', !enable);
      note(enable ? 'the delivery guarantee is on: the turn lands the file it names'
                  : 'the delivery guarantee is off: the turn ends when the agent ends it');
    });

    // Two selects, one value: the provider picks its first model, exactly the way
    // the delegation picker does, so the two behave alike.
    const fbProv = panel.querySelector('#fbProvider');
    const fbSel = panel.querySelector('#fbModel');
    const saveFallback = async (ref) => {
      const r = await post('/api/harness/fallback-model', { fallback_model: ref });
      if (!r.ok) { note(r.error || 'could not save that', true); return; }
      note(r.fallback_model
           ? `fallback model: ${esc(r.fallback_model)}`
           : 'no fallback: a session whose model is gone will say so and stop');
      renderGeneral();
    };
    if (fbProv && fbSel) {
      fbProv.addEventListener('change', async () => {
        if (!fbProv.value) { await saveFallback(''); return; }
        const first = fbList.find((m) => m.provider === fbProv.value);
        await saveFallback(first ? first.id : '');
      });
      fbSel.addEventListener('change', async () => { await saveFallback(fbSel.value); });
    }

    // The summariser picker, wired the same way: the provider picks its first
    // model, and an empty choice means the session's own model writes the notes.
    const smProv = panel.querySelector('#smProvider');
    const smSel = panel.querySelector('#smModel');
    const saveSummariser = async (ref) => {
      const r = await post('/api/harness/summariser-model', { summariser_model: ref });
      if (!r.ok) { note(r.error || 'could not save that', true); return; }
      note(r.summariser_model
           ? `summariser model: ${esc(r.summariser_model)}`
           : 'no summariser: compaction notes are written by the session\'s own model');
      renderGeneral();
    };
    if (smProv && smSel) {
      smProv.addEventListener('change', async () => {
        if (!smProv.value) { await saveSummariser(''); return; }
        const first = smList.find((m) => m.provider === smProv.value);
        await saveSummariser(first ? first.id : '');
      });
      smSel.addEventListener('change', async () => { await saveSummariser(smSel.value); });
    }

    panel.querySelector('[data-act="toggle-sound"]').addEventListener('click', async e => {
      const btn = e.target.closest('[data-act="toggle-sound"]');
      const enable = !btn.classList.contains('on');
      const r = await post('/api/harness/sound', { turn_sound: enable });
      if (!r.ok) { note(r.error || 'Could not change that setting', true); return; }
      btn.classList.toggle('on', enable);
      btn.setAttribute('aria-checked', enable);
      btn.closest('.tool-row').classList.toggle('off', !enable);
      // Tell the running client immediately: the chat keeps its own copy of
      // the preference, and a toggle should take effect without a reload.
      if (window.Tacit && window.Tacit.refreshSoundPref) window.Tacit.refreshSoundPref();
      note(enable ? 'the turn-end chime is on' : 'the turn-end chime is off');
    });

    panel.querySelector('[data-act="toggle-alert-sound"]').addEventListener('click', async e => {
      const btn = e.target.closest('[data-act="toggle-alert-sound"]');
      const enable = !btn.classList.contains('on');
      const r = await post('/api/harness/sound', { alert_sound: enable });
      if (!r.ok) { note(r.error || 'Could not change that setting', true); return; }
      btn.classList.toggle('on', enable);
      btn.setAttribute('aria-checked', enable);
      btn.closest('.tool-row').classList.toggle('off', !enable);
      // Same live refresh as the master switch: the chat holds its own copy of
      // both, and a toggle that needs a reload is a toggle that looks broken.
      if (window.Tacit && window.Tacit.refreshSoundPref) window.Tacit.refreshSoundPref();
      note(enable ? 'the budget and autonomous chimes are on'
                  : 'the budget and autonomous chimes are off');
    });

    // The audition plays past both switches on purpose: you clicked to hear the
    // sound, so answering the click with silence would be the one useless result.
    // It also needs a gesture, a page that has never been clicked starts its
    // AudioContext suspended, and this button is that first click.
    const chimeBtn = panel.querySelector('#chimePreviewBtn');
    if (chimeBtn) chimeBtn.addEventListener('click', () => {
      if (!(window.Tacit && window.Tacit.previewChimes)) {
        note('the chat client is not loaded, so there is nothing to play', true);
        return;
      }
      window.Tacit.previewChimes();
      note('playing: finished · error · warning · tick');
    });

    // Density: the current value is read off the document rather than through a second
    // exported getter, so the panel does not need its own idea of what is set.
    const dseg = panel.querySelector('#densitySeg');
    if (dseg) dseg.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
      if (!(window.Tacit && window.Tacit.setDensity)) {
        note('the chat client is not loaded, so density cannot be set', true);
        return;
      }
      const now = window.Tacit.setDensity(b.dataset.dens);
      note('density: ' + now);
    }));

    const trSave = panel.querySelector('#trSave');
    if (trSave) trSave.addEventListener('click', async () => {
      const mb = parseFloat(panel.querySelector('#trMax').value);
      const days = parseInt(panel.querySelector('#trDays').value, 10);
      const r = await post('/api/trash/settings', {
        max_bytes: Math.round((Number.isFinite(mb) ? mb : 200) * 1024 * 1024),
        days: Number.isFinite(days) ? days : 30,
      });
      if (r && r.ok) { note('Trash limits saved'); renderGeneral(); }
      else note((r && r.error) || 'could not save', true);
    });
    const trEmpty = panel.querySelector('#trEmpty');
    if (trEmpty) trEmpty.addEventListener('click', async () => {
      const T = window.Tacit || {};
      // The bridge is implemented (app.js confirmFrontier), so the native
      // fallback ternary is gone: T.confirm always answers.
      const go = await T.confirm({ title: 'Empty the trash?', body: 'Every recoverable session is deleted for good.', okLabel: 'Empty', danger: true });
      if (!go) return;
      const r = await post('/api/trash/empty', {});
      if (r && r.ok) { note('Emptied ' + (r.removed || 0) + ' item(s)'); renderGeneral(); }
    });
    panel.querySelectorAll('[data-restore]').forEach((b) => b.addEventListener('click', async () => {
      const r = await post('/api/trash/restore', { sid: b.dataset.restore });
      if (r && r.ok) {
        note('Session restored'); renderGeneral();
        if (window.Tacit && window.Tacit.refreshInfo) window.Tacit.refreshInfo();
      } else note((r && r.error) || 'could not restore', true);
    }));
    panel.querySelectorAll('[data-purge]').forEach((b) => b.addEventListener('click', async () => {
      const T = window.Tacit || {};
      const go = await T.confirm({ title: 'Delete forever?', body: 'This session cannot be recovered afterwards.', okLabel: 'Delete', danger: true });
      if (!go) return;
      const r = await post('/api/trash/purge', { sid: b.dataset.purge });
      if (r && r.ok) { note('Deleted for good'); renderGeneral(); }
    }));

    panel.querySelector('#srvRestartBtn').addEventListener('click', async () => {
      const T = window.Tacit || {};
      const ok = await T.confirm({
        title: 'Restart the server?',
        body: 'Any turn that is running is cut off. This page reconnects on its own.',
        okLabel: 'Restart', danger: true,
      });
      if (!ok) return;
      note('restarting the server…');
      // Set before the request: the socket can drop the instant the server starts
      // exiting, and the reload belongs to the reconnect that follows, not to this
      // click. Cleared on failure so a refused restart leaves the page alone.
      window.__tacitReloadOnReconnect = true;
      const r = await post('/api/server/restart', {});
      if (!r.ok) { window.__tacitReloadOnReconnect = false; note(r.error || 'restart failed', true); return; }
      note('server is restarting, reconnecting…');
    });

    panel.querySelector('[data-act="toggle-au"]').addEventListener('click', async e => {
      const btn = e.target.closest('[data-act="toggle-au"]');
      const enable = !btn.classList.contains('on');
      const r = await post('/api/autoupdater/toggle', { enabled: enable });
      if (!r.ok) { note(r.error || 'Could not change that setting', true); return; }
      btn.classList.toggle('on', enable);
      btn.setAttribute('aria-checked', enable);
      btn.closest('.tool-row').classList.toggle('off', !enable);
      note(enable ? 'auto-updater enabled' : 'auto-updater disabled');
    });

    panel.querySelector('#auCheckBtn').addEventListener('click', async () => {
      const btn = panel.querySelector('#auCheckBtn');
      const pullRow = panel.querySelector('#auPullRow');
      const statusRow = panel.querySelector('#auStatusRow');
      const statusText = panel.querySelector('#auStatusText');
      btn.disabled = true;
      btn.textContent = 'Checking…';
      note('checking for updates…');
      const r = await post('/api/autoupdater/check', {});
      btn.disabled = false;
      btn.textContent = 'Check now';
      if (!r.ok) { note(r.error || 'Check failed', true); return; }
      // Both sides of the comparison, or the sentence is unfalsifiable: "Up to
      // date, version 2026-10-09" told you nothing about what this checkout is.
      const local = localVersion || 'unknown';
      if (r.update_available) {
        note(`Update available: ${r.changed_count} changed, ${r.new_count} new file(s), ${r.note}`);
        pullRow.hidden = false;
        statusRow.hidden = false;
        statusText.textContent = `Local ${local}, behind by ${r.changed_count + r.new_count} file(s), remote version ${r.latest_version}`;
      } else {
        note('Already up to date');
        pullRow.hidden = true;
        statusRow.hidden = false;
        statusText.textContent = `Local ${local}, up to date, remote version ${r.latest_version}`;
      }
    });

    panel.querySelector('#auPullBtn').addEventListener('click', async () => {
      const btn = panel.querySelector('#auPullBtn');
      const pullRow = panel.querySelector('#auPullRow');
      const statusRow = panel.querySelector('#auStatusRow');
      const statusText = panel.querySelector('#auStatusText');
      const T = window.Tacit || {};
      const pullOk = await T.confirm({
        title: 'Pull updates from GitHub?',
        body: 'Local changes to tracked files in the install are overwritten.',
        okLabel: 'Pull updates', danger: true,
      });
      if (!pullOk) return;
      btn.disabled = true;
      btn.textContent = 'Pulling…';
      note('pulling updates…');
      const r = await post('/api/autoupdater/pull', {});
      btn.disabled = false;
      btn.textContent = 'Pull updates';
      if (!r.ok) { note(r.error || 'Pull failed', true); return; }
      if (r.updated) {
        note(r.message + ', restart the server to apply');
        pullRow.hidden = true;
        statusRow.hidden = false;
        statusText.textContent = `Updated to ${r.version}, restart to apply`;
      } else {
        note(r.message);
        pullRow.hidden = true;
        statusRow.hidden = false;
        statusText.textContent = `Up to date, version ${r.version}`;
      }
    });

    // The status row starts hidden and only shows once a check has run; the
    // last-check/last-update line is still worth showing on open.
    const statusRow = panel.querySelector('#auStatusRow');
    const statusText = panel.querySelector('#auStatusText');
    if ((au || {}).last_version) {
      statusRow.hidden = false;
      statusText.textContent = `Last check: ${lastCheck} · Last update: ${lastUpdate} · Version: ${version}`;
    }
  }

  // ── Capabilities ───────────────────────────────────────────────────────
  // Sandbox, memory and learning in one place, each option stating whether it
  // is usable and why not when it is not. A heavy mode that is on is marked in
  // the header so it cannot be forgotten.
  async function renderCapabilities() {
    const panel = $('#panel-capabilities');
    panel.innerHTML = '<div class="ho-loading">Loading capabilities…</div>';
    const c = await api('/api/capabilities');
    const a = await api('/api/audit?limit=40');
    const gw = await api('/api/gateways');
    const lg = await api('/api/learning');
    const an = await api('/api/analyzer').catch(() => ({ enabled: false }));
    const gu = await api('/api/guidance').catch(() => ({ enabled: true, prompt_chars: 979 }));
    const dp = await api('/api/deps');
    const mg = await api('/api/migrate/hint');
    const sm = c.sandbox_mode || {};
    const cfg = (c.config || {});
    const rep = c.memory_report || {};

    const optionFor = (row, chosen) => {
      const usable = row.available && row.implemented;
      const why = !row.available ? (row.reason || 'unavailable')
        : (!row.implemented ? 'no adapter yet' : '');
      return `<option value="${esc(row.id)}"${row.id === chosen ? ' selected' : ''}` +
        `${usable ? '' : ' disabled'}>${esc(row.name)}${usable ? '' : ' - ' + esc(why)}</option>`;
    };
    const kind = (k) => (c.providers || []).filter((p) => p.kind === k);

    const sandboxOn = sm.backend && sm.backend !== 'none';
    const memoryOn = (c.memory || {}).id && c.memory.id !== 'off';
    const flags = [];
    if (sandboxOn) flags.push('sandbox ' + sm.backend);
    if (memoryOn) flags.push('memory ' + c.memory.id);
    if ((c.learning || {}).id && c.learning.id !== 'learn-off') flags.push('learning ' + c.learning.id);

    const en = sm.will_enforce || {};
    const yn = (v) => (v ? 'yes' : 'no');

    panel.innerHTML = `
      <div class="ho-toolbar">
        ${flags.length ? `<span class="badge on">${esc(flags.join(' · '))}</span>` : '<span class="badge">all optional systems off</span>'}
      </div>

      <div class="ho-section">Sandbox <span class="ho-sub sm">how commands are isolated</span></div>
      <div class="mcp-add">
        <select class="git-select" id="capSandbox">${kind('sandbox').map((r) => optionFor(r, sm.backend)).join('')}</select>
        <label class="chk"><input type="checkbox" id="capNet" ${cfg.sandbox && cfg.sandbox.network ? 'checked' : ''}> allow network</label>
        <input class="mcp-in sm" id="capTimeout" type="number" min="1" max="600" value="${(cfg.sandbox && cfg.sandbox.timeout) || 180}">
        <span class="ho-sub sm">seconds</span>
        <button class="ho-btn small" id="capSandboxSave">Save</button>
      </div>
      <div class="tok-table">
        <div class="tok-row"><span class="tok-label">Will enforce</span><span class="tok-value">timeout ${yn(en.timeout)} · cpu ${yn(en.cpu_limit)} · memory ${yn(en.memory_limit)} · network ${yn(en.network)} · read-only ${yn(en.readonly_project)}</span></div>
        <div class="tok-row"><span class="tok-label">Platform</span><span class="tok-value">${esc(sm.platform || '')}</span><span class="tok-hint">what this OS can do at all</span></div>
      </div>

      <div class="ho-section">Memory <span class="ho-sub sm">what the agent may remember</span></div>
      <div class="mcp-add">
        <select class="git-select" id="capMemory">${kind('memory').map((r) => optionFor(r, (c.memory || {}).id)).join('')}</select>
        <input class="mcp-in sm" id="capBudget" type="number" min="0" max="2000" value="${rep.budget || 0}">
        <span class="ho-sub sm">token budget</span>
        <button class="ho-btn small" id="capMemorySave">Save</button>
      </div>
      <div class="tok-table">
        <div class="tok-row"><span class="tok-label">Injected now</span><span class="tok-value">${esc(rep.display || '0')}</span><span class="tok-hint">${rep.used || 0} of ${rep.budget || 0} tokens, ${rep.held_back || 0} held back</span></div>
      </div>
      ${(rep.injected || []).length ? `<div class="mem-list">${rep.injected.map((i) =>
        `<div class="mem-row"><span class="mem-type badge">${esc(i.type)}</span>` +
        `<span class="mem-text">${esc((i.content || '').slice(0, 160))}</span>` +
        `<span class="badge">${esc(i.why)}</span>` +
        `<span class="badge">${i.tokens} tok</span>` +
        `<span class="badge">${esc(i.source_session || i.source || '')}</span></div>`).join('')}</div>`
        : '<div class="ho-sub sm">Nothing is being injected.</div>'}

      <div class="mcp-add">
        <label class="ho-sub sm"><input type="checkbox" id="capGuidance"${gu.enabled ? ' checked' : ''}> Guide the agent mid-turn</label>
      </div>
      <div class="ho-sub sm">Adds a short note on the step that needs one: after a tool fails, when the same call comes again, as the step budget runs out, and when a step plans instead of acting. Standing prompt ${gu.prompt_chars || 979} chars, unchanged by this.</div>

      <div class="ho-section">Gateways <span class="ho-sub sm">hand a task to another program</span></div>
      <div class="mcp-add">
        <select class="git-select" id="capGateway">
          ${(gw.gateways || []).map((g) => `<option value="${esc(g.id)}"${g.id === gw.selected ? ' selected' : ''}${g.available ? '' : ' disabled'}>${esc(g.name)}${g.available ? '' : ', unavailable'}</option>`).join('')}
        </select>
        <button class="ho-btn small primary" id="capGatewaySelect">Select</button>
      </div>
      <div class="tok-table">
        ${(gw.gateways || []).filter((g) => g.command).map((g) =>
          `<div class="tok-row"><span class="tok-label">${esc(g.name)}</span><span class="tok-value">${esc(g.command)}</span></div>`).join('')
          || '<div class="tok-row"><span class="tok-label">No command configured</span></div>'}
      </div>
      <div id="capGwList">${(gw.gateways || []).filter((g) => g.status === 'optional').map((g) =>
        `<div class="prof-row" data-gw="${esc(g.id)}"><span class="prof-name">${esc(g.name)}</span>` +
        `<span class="prof-desc">${esc(g.command)}</span>` +
        `<button class="ho-btn small danger icon-only" data-act="gwdel" title="Remove" aria-label="Remove">${icon('close')}</button></div>`).join('')}</div>
      <div class="mcp-add">
        <input class="mcp-in" id="capGwId" placeholder="id" spellcheck="false">
        <input class="mcp-in" id="capGwCmd" placeholder="command" spellcheck="false">
        <input class="mcp-in" id="capGwArgs" placeholder="args, use {task}" spellcheck="false">
        <button class="ho-btn small" id="capGwAdd">Add gateway</button>
      </div>
      <div class="mcp-add"${gw.selected === 'none' ? ' hidden' : ''} id="capGwRunRow">
        <input class="mcp-in" id="capGwTask" placeholder="task to hand over" spellcheck="false">
        <button class="ho-btn small" id="capGwRun">Run</button>
      </div>
      <div id="capGwOut"></div>

      <div class="ho-section">Optional dependencies <span class="ho-sub sm">checked on this machine, now</span></div>
      <div class="tok-table">
        ${(dp.groups || []).map((g) => {
          // A group can fail its probe with nothing missing from the binary
          // list (node present, playwright never installed) so "needs" with
          // an empty list and a missing[0] that is undefined both have to go.
          const need = (g.missing || []).map((m) => m.binary).join(', ');
          const hint = g.satisfied ? (g.probe || g.note)
            : (((g.missing || [])[0] || {}).install || g.probe || '');
          return `<div class="tok-row">
          <span class="tok-label">${esc(g.label)}</span>
          <span class="tok-value">${g.satisfied ? 'ready' : (need ? 'needs ' + esc(need) : 'not ready')}</span>
          <span class="tok-hint">${esc(hint)}</span>
        </div>`;
        }).join('')}
      </div>

      <div class="ho-section">Import from another tool <span class="ho-sub sm">one time, only if you ask</span></div>
      <div class="mcp-add">
        <input class="mcp-in" id="capMigPath" placeholder="path to a file or folder you exported" spellcheck="false">
        <button class="ho-btn small" id="capMigPreview">Preview</button>
      </div>
      <div class="ho-sub sm">${esc(mg.hint || '')}</div>
      <div id="capMigOut"></div>

      <div class="ho-section">Audit <span class="ho-count">${(a.entries || []).length} recent</span></div>
      <div class="mcp-audit">${(a.entries || []).map((e) =>
        `<div class="audit-row"><span class="audit-event">${esc(e.event)}</span>` +
        `<span class="audit-detail">${esc(e.backend || '')} ${esc(e.tool || '')} ${esc(e.status || '')} ${e.changed ? '· ' + e.changed + ' changed' : ''}</span></div>`).join('')
        || '<div class="ho-empty sm">Nothing recorded yet.</div>'}</div>`;

    const setSandbox = async () => {
      const r = await post('/api/capabilities/sandbox', {
        backend: $('#capSandbox').value, network: $('#capNet').checked,
        timeout: parseInt($('#capTimeout').value, 10) || 180,
      });
      if (!r.ok) { toast(r.error || 'could not save', true); return; }
      toast('sandbox set to ' + r.sandbox.id);
      renderCapabilities();
    };
    $('#capSandboxSave').addEventListener('click', setSandbox);

    $('#capMemorySave').addEventListener('click', async () => {
      const r = await post('/api/capabilities/memory', {
        mode: $('#capMemory').value, budget: parseInt($('#capBudget').value, 10) || 0,
      });
      if (!r.ok) { toast(r.error || 'could not save', true); return; }
      toast('memory set to ' + r.memory.id);
      renderCapabilities();
    });

    // ── per-turn guidance ──
    const guBox = $('#capGuidance');
    if (guBox) guBox.addEventListener('change', async () => {
      const r = await post('/api/guidance', { enabled: guBox.checked });
      if (!r.ok) { toast(r.error || 'could not save', true); return; }
      toast('mid-turn guidance ' + (r.enabled ? 'on' : 'off'));
    });

    // ── gateways ──
    const gwOut = () => $('#capGwOut');
    $('#capGatewaySelect').addEventListener('click', async () => {
      const id = $('#capGateway').value;
      const r = await post(`/api/gateways/${encodeURIComponent(id)}/select`);
      toast(r.ok ? (id === 'none' ? 'gateways off' : id + ' selected') : (r.error || 'failed'), !r.ok);
      if (r.ok) renderCapabilities();
    });
    $('#capGwAdd').addEventListener('click', async () => {
      const id = ($('#capGwId').value || '').trim();
      const command = ($('#capGwCmd').value || '').trim();
      const args = ($('#capGwArgs').value || '').trim();
      if (!id || !command) { toast('an id and a command are required', true); return; }
      const r = await post('/api/gateways',
        { id, command, args: args ? args.split(/\s+/) : [], enabled: true });
      if (!r.ok) { toast(r.error || 'could not add it', true); return; }
      toast('added ' + id + '. Select it before it can run.');
      renderCapabilities();
    });
    panel.querySelectorAll('[data-gw]').forEach((row) => {
      row.querySelector('[data-act="gwdel"]').addEventListener('click', async () => {
        const T = window.Tacit || {};
        const gwOk = await T.confirm({
          title: `Remove gateway "${row.dataset.gw}"?`,
          body: 'Its tools stop being offered at the next turn.',
          okLabel: 'Remove', danger: true,
        });
        if (!gwOk) return;
        const r = await api('/api/gateways/' + encodeURIComponent(row.dataset.gw),
                            { method: 'DELETE' });
        toast(r.ok ? 'removed' : (r.error || 'could not remove it'), !r.ok);
        if (r.ok) renderCapabilities();
      });
    });
    const runBtn = $('#capGwRun');
    if (runBtn) runBtn.addEventListener('click', async () => {
      const task = ($('#capGwTask').value || '').trim();
      if (!task) { toast('a task is required', true); return; }
      gwOut().innerHTML = '<div class="ho-sub sm">running…</div>';
      const r = await post(`/api/gateways/${encodeURIComponent(gw.selected)}/run`, { task });
      gwOut().innerHTML = r.ok
        ? `<pre class="mem-preview">${esc(r.output || '(no output)')}</pre>`
        : `<div class="ho-err">${esc(r.error || 'the gateway did not answer')}</div>`;
    });

    // ── migration: nothing happens until you point and confirm ──
    const migOut = () => $('#capMigOut');
    $('#capMigPreview').addEventListener('click', async () => {
      const path = ($('#capMigPath').value || '').trim();
      if (!path) { toast('point at a file or folder', true); return; }
      migOut().innerHTML = '<div class="ho-sub sm">reading…</div>';
      const r = await post('/api/migrate/preview', { path });
      if (!r.ok) { migOut().innerHTML = `<div class="ho-err">${esc(r.error || 'nothing found')}</div>`; return; }
      migOut().innerHTML = `
        <div class="tok-table">
          <div class="tok-row"><span class="tok-label">Found</span><span class="tok-value">${r.count} item(s)</span><span class="tok-hint">${esc(r.display)} tokens</span></div>
          <div class="tok-row"><span class="tok-label">Refused</span><span class="tok-value">${r.refused_count}</span><span class="tok-hint">looked like credentials</span></div>
        </div>
        <div class="mcp-add">
          <button class="ho-btn small primary" id="capMigDo">Import these</button>
        </div>`;
      $('#capMigDo').addEventListener('click', async () => {
        const done = await post('/api/migrate/import', { path });
        migOut().innerHTML = done.ok
          ? `<div class="ho-sub sm">imported ${done.added_count}, skipped ${done.skipped_count}. ${esc(done.note || '')}</div>`
          : `<div class="ho-err">${esc(done.error || 'import failed')}</div>`;
      });
    });
  }

  // ── MCP ────────────────────────────────────────────────────────────────
  async function renderMcp() {
    const panel = $('#panel-mcp');
    panel.innerHTML = '<div class="ho-loading">Loading MCP…</div>';
    const d = await api('/api/mcp/servers');
    const tools = await api('/api/mcp/tools');
    const audit = await api('/api/mcp/audit?limit=40');
    const servers = d.servers || [];
    const inj = d.injection || {};

    const allTools = tools.tools || [];
    const toolsOf = (sid) => allTools.filter((t) => t.server_id === sid);

    // A tool belongs to exactly one server, so it is drawn inside that server's
    // card and nowhere else. One flat list with a badge on each row was the old
    // shape, and with two servers it read as if `alpha`'s tools were `beta`'s
    // neighbours: the pin, the cost and the on/off switch all belong to the pair
    // (server, tool), not to the tool name.
    const toolRow = (t) => `
      <div class="mcp-tool" data-key="${esc(t.key)}" data-server="${esc(t.server_id)}">
        <label class="chk"><input type="checkbox" class="pin" ${t.pinned ? 'checked' : ''}
          title="pin: put this schema in every request"></label>
        <span class="mcp-tool-name">${esc(t.name)}</span>
        <span class="badge danger-${esc(t.danger)}">${esc(t.danger)}</span>
        <span class="badge">${esc(fmt(t.tokens))} tok</span>
        <span class="mcp-tool-desc">${esc((t.description || '').slice(0, 140))}</span>
      </div>`;

    const serverCard = (s) => {
      const ts = toolsOf(s.id);
      return `
      <div class="card mcp-card" data-id="${esc(s.id)}">
        <div class="card-head mcp-head">
          <span class="mcp-name">${esc(s.name)}</span>
          <span class="badge ${s.enabled ? 'on' : ''}">${s.enabled ? 'enabled' : 'disabled'}</span>
          <span class="badge state-${esc(s.state)}">${esc(s.state)}</span>
          <span class="badge">${s.tool_count} tools · ${esc(fmt(s.tools_tokens))} tok</span>
        </div>
        <div class="mcp-meta"><code>${esc(s.command)} ${esc((s.args || []).join(' '))}</code></div>
        ${s.error ? `<div class="ho-err">${esc(s.error)}</div>` : ''}
        <div class="card-actions mcp-actions">
          <button class="ho-btn small" data-act="toggle">${s.enabled ? 'Disable' : 'Enable'}</button>
          <button class="ho-btn small" data-act="start">Start</button>
          <button class="ho-btn small" data-act="stop">Stop</button>
          <button class="ho-btn small" data-act="discover">Re-scan</button>
          <button class="ho-btn small danger" data-act="remove">Remove</button>
          ${ts.length ? `<button class="ho-btn small" data-act="unpin_all"
            title="drop every pin on this server in one go">Unpin all</button>` : ''}
        </div>
        <div class="ho-section sm">Tools <span class="ho-count">${ts.length}</span></div>
        <div class="mcp-tools">${ts.map(toolRow).join('')
          || '<div class="ho-empty sm">Nothing discovered yet. Enable, then Re-scan.</div>'}</div>
      </div>`;
    };

    panel.innerHTML = `
      <div class="ho-toolbar">
        <span class="ho-sub">Tools are discovered but stay out of the prompt until activated or pinned.</span>
        <label class="chk"><input type="checkbox" id="mcpDirect" ${inj.direct_mode ? 'checked' : ''}> Direct MCP mode</label>
      </div>
      <div class="tok-table">
        <div class="tok-row"><span class="tok-label">Discovered schemas</span><span class="tok-value">${esc(fmt(inj.discovered_tokens))}</span></div>
        <div class="tok-row"><span class="tok-label">Actually injected</span><span class="tok-value">${esc(fmt(inj.injected_tokens))}</span></div>
        <div class="tok-row"><span class="tok-label">Saved by lazy activation</span><span class="tok-value">${esc(fmt(inj.saved_tokens))}</span></div>
      </div>
      <div class="ho-section">Servers <span class="ho-count">${servers.length}</span></div>
      <div class="mcp-list">${servers.map(serverCard).join('') || '<div class="ho-empty sm">No MCP servers yet.</div>'}</div>
      <div class="ho-section">Add a server</div>
      <div class="mcp-add">
        <input class="mcp-in" id="mcpName" placeholder="name (e.g. filesystem)" spellcheck="false">
        <input class="mcp-in" id="mcpCmd" placeholder="command (e.g. npx)" spellcheck="false">
        <input class="mcp-in" id="mcpArgs" placeholder="args, space separated (e.g. -y @modelcontextprotocol/server-filesystem C:\\work)" spellcheck="false">
        <input class="mcp-in" id="mcpEnv" placeholder="env KEY=VALUE, space separated (optional)" spellcheck="false">
        <button class="ho-btn primary" id="mcpAdd">Add</button>
      </div>
      <div class="ho-sub sm">Nothing is installed or launched by adding a server, it starts disabled.</div>
      <div class="mcp-add">
        <input class="mcp-in" id="mcpHttpUrl" placeholder="…or an HTTP endpoint (https://host/mcp)" spellcheck="false">
        <button class="ho-btn" id="mcpAddHttp">Add HTTP server</button>
      </div>
      <div class="ho-section">Recent activity</div>
      <div class="mcp-audit">${(audit.events || []).slice().reverse().map((e) =>
        `<div class="audit-row"><span class="audit-event">${esc(e.event)}</span>` +
        `<span class="audit-detail">${esc(e.server || '')} ${esc(e.tool || '')} ${esc(e.error || e.reason || '')}</span></div>`
      ).join('') || '<div class="ho-empty sm">No activity yet.</div>'}</div>`;

    panel.querySelectorAll('.mcp-card').forEach((card) => {
      const id = card.dataset.id;
      card.querySelector('[data-act="toggle"]').addEventListener('click', async () => {
        const on = card.querySelector('.badge').classList.contains('on');
        const r = await patch('/api/mcp/servers/' + encodeURIComponent(id), { enabled: !on });
        note(r.ok ? `${id} ${!on ? 'enabled' : 'disabled'}` : r.error, !r.ok);
        renderMcp();
      });
      card.querySelector('[data-act="start"]').addEventListener('click', async () => {
        note(`starting ${id}…`);
        const r = await post(`/api/mcp/servers/${encodeURIComponent(id)}/start`);
        note(r.ok ? `${id} running (${(r.tools || []).length || r.tools || 0} tools)` : (r.error || 'start failed'), !r.ok);
        renderMcp();
      });
      card.querySelector('[data-act="stop"]').addEventListener('click', async () => {
        await post(`/api/mcp/servers/${encodeURIComponent(id)}/stop`);
        note(`${id} stopped`);
        renderMcp();
      });
      card.querySelector('[data-act="discover"]').addEventListener('click', async () => {
        const r = await post(`/api/mcp/servers/${encodeURIComponent(id)}/discover`);
        note(r.ok ? `${id}: ${(r.tools || []).length} tool(s) discovered` : (r.error || 'scan failed'), !r.ok);
        renderMcp();
      });
      card.querySelector('[data-act="remove"]').addEventListener('click', async () => {
        const T = window.Tacit || {};
        const mcpOk = await T.confirm({
          title: `Remove MCP server "${id}"?`,
          body: 'The entry and its tools are withdrawn from the registry.',
          okLabel: 'Remove', danger: true,
        });
        if (!mcpOk) return;
        await api('/api/mcp/servers/' + encodeURIComponent(id), { method: 'DELETE' });
        note(`${id} removed`);
        renderMcp();
      });
      const unpin = card.querySelector('[data-act="unpin_all"]');
      if (unpin) {
        unpin.addEventListener('click', async () => {
          const r = await post(`/api/mcp/servers/${encodeURIComponent(id)}/unpin_all`);
          note(r.ok ? `${id}: ${r.unpinned} pin(s) dropped, ${fmt(r.tokens_freed)} tokens freed`
                    : (r.error || 'unpin_all failed'), !r.ok);
          renderMcp();
        });
      }
    });

    panel.querySelectorAll('.mcp-tool').forEach((row) => {
      row.querySelector('.pin').addEventListener('change', async (e) => {
        const key = row.dataset.key;
        const [sid, name] = key.split(':');
        const r = await post(`/api/mcp/tools/${encodeURIComponent(sid)}/${encodeURIComponent(name)}/pin`,
          { pinned: e.target.checked });
        note(r.ok ? `${name} ${e.target.checked ? 'pinned' : 'unpinned'} (${fmt(r.token_cost)} tokens)` : r.error, !r.ok);
        renderMcp();
      });
    });

    $('#mcpDirect').addEventListener('change', async (e) => {
      const r = await put('/api/mcp/settings', { direct_mode: e.target.checked });
      note(r.ok ? `Direct MCP mode ${e.target.checked ? 'on' : 'off'}` : (r.error || 'failed'), !r.ok);
      renderMcp();
    });

    $('#mcpAdd').addEventListener('click', async () => {
      const name = $('#mcpName').value.trim();
      const command = $('#mcpCmd').value.trim();
      if (!command) { note('a command is required', true); return; }
      const args = $('#mcpArgs').value.trim() ? $('#mcpArgs').value.trim().split(/\s+/) : [];
      const env = {};
      $('#mcpEnv').value.trim().split(/\s+/).filter(Boolean).forEach((pair) => {
        const i = pair.indexOf('=');
        if (i > 0) env[pair.slice(0, i)] = pair.slice(i + 1);
      });
      const r = await post('/api/mcp/servers', { name: name || command, command, args, env });
      note(r.ok ? `added "${r.server.id}" (disabled), enable and Re-scan to discover tools` : (r.error || 'add failed'), !r.ok);
      if (r.ok) renderMcp();
    });

    $('#mcpAddHttp').addEventListener('click', async () => {
      const url = $('#mcpHttpUrl').value.trim();
      if (!url) { note('an endpoint URL is required', true); return; }
      const r = await post('/api/mcp/servers', { name: url, command: url, transport: 'http' });
      note(r.ok ? `added "${r.server.id}" over HTTP (disabled)` : (r.error || 'add failed'), !r.ok);
      if (r.ok) renderMcp();
    });
  }

  // ── Learning ──────────────────────────────────────────────────────────
  // Moved out of Capabilities: the mode selector, the analyzer, and the
  // proposals with their actions. The buttons were wired correctly all along
  //, the missing toast() above them is what made every action look dead.
  async function renderLearning() {
    const panel = $('#panel-learning');
    panel.innerHTML = '<div class="ho-loading">Loading learning…</div>';
    const c = await api('/api/capabilities');
    const lg = await api('/api/learning');
    const an = await api('/api/analyzer').catch(() => ({ enabled: false }));
    const kind = (k) => (c.providers || []).filter((p) => p.kind === k);
    const optionFor = (row, chosen) => {
      const usable = row.available && row.implemented;
      const why = !row.available ? (row.reason || 'unavailable')
        : (!row.implemented ? 'no adapter yet' : '');
      return `<option value="${esc(row.id)}"${row.id === chosen ? ' selected' : ''}` +
        `${usable ? '' : ' disabled'}>${esc(row.name)}${usable ? '' : ' - ' + esc(why)}</option>`;
    };

    // A proposal is only judgeable if the person can check it against the turns
    // it claims to come from, so new artifacts carry that evidence and the queue
    // shows it. Proposals written before this change carry only the older
    // snippet/turn pair, which still renders, as one quote, labelled as less.
    const propEvidence = (p) => {
      const pr = p.provenance || {};
      const ev = (pr.evidence || []).filter((e) => e && e.quote);
      if (ev.length) {
        return `<span class="ho-sub sm prop-ev">` +
          ev.slice(0, 4).map((e) => `<b>[${esc(e.turn)}] ${esc(e.role || '')}</b> ` +
            `“${esc(String(e.quote).slice(0, 140))}”`).join('<br>') +
          (ev.length > 4 ? `<br>+${ev.length - 4} more turn${ev.length > 5 ? 's' : ''}` : '') +
          `</span>`;
      }
      if (pr.snippet) {
        return `<span class="ho-sub sm prop-ev">you said: “${esc(String(pr.snippet).slice(0, 100))}”` +
          `${pr.turn === undefined ? '' : ` (turn ${esc(pr.turn)})`} - ` +
          `no turn evidence stored for this one</span>`;
      }
      return '';
    };

    panel.innerHTML = `
      <div class="ho-section">Learning <span class="ho-sub sm">whether Tacit may learn</span></div>
      <div class="mcp-add">
        <select class="git-select" id="capLearning">${kind('learning').map((r) => optionFor(r, (c.learning || {}).id)).join('')}</select>
        <button class="ho-btn small" id="capLearningSave">Save</button>
      </div>
      <div class="mcp-add">
        <label class="ho-sub sm"><input type="checkbox" id="capAnalyzer"${an.enabled ? ' checked' : ''}> Auto-analyze finished sessions</label>
        <button class="ho-btn small" id="capAnalyzerRun">Analyze now</button>
      </div>
      <div class="ho-sub sm">Runs on a timer over finished transcripts and leaves proposals behind. It adds no tool to the agent, makes no model call, and cannot apply anything.</div>
      <div class="tok-table">
        <div class="tok-row"><span class="tok-label">Sessions read</span><span class="tok-value">${an.sessions_read || 0}</span></div>
        <div class="tok-row"><span class="tok-label">Proposals made</span><span class="tok-value">${an.proposals_made || 0}</span></div>
        <div class="tok-row"><span class="tok-label">Rules seen before</span><span class="tok-value">${an.rules_seen || 0}</span></div>
      </div>

      <div class="ho-section">Proposals <span class="ho-count">${(lg.artifacts || []).length}</span></div>
      <div class="mem-list">${(lg.artifacts || []).map((p) =>
        `<div class="mem-row" data-art="${esc(p.id)}">` +
        `<span class="mem-type badge">${esc(p.kind)}</span>` +
        `<span class="badge${p.risk === 'high' ? ' danger-high' : ''}">${esc(p.risk)}</span>` +
        `<span class="badge${p.state === 'approved' ? ' on' : ''}">${esc(p.state)}</span>` +
        `<span class="mem-text">${esc((p.title || p.body || '').slice(0, 110))}` +
        (p.provenance
          ? `<span class="ho-sub sm">because ${esc(p.provenance.why || p.provenance.rule || 'it matched a pattern')}` +
            ` ${esc(p.provenance.engine === 'model' ? '(model pass)' : '(patterns)')}</span>` + propEvidence(p)
          : '') +
        `</span>` +
        `<span class="badge">${esc(p.display)}</span>` +
        `<span class="mem-actions">` +
        (p.state === 'approved'
          ? '<button class="ho-btn small" data-act="pdisable">disable</button>'
          : '<button class="ho-btn small primary" data-act="papprove">approve</button>') +
        `<button class="ho-btn small" data-act="preject">reject</button>` +
        `<button class="ho-btn small" data-act="pedit">edit</button>` +
        `<button class="ho-btn small danger icon-only" data-act="pdel" title="Remove" aria-label="Remove">${icon('close')}</button>` +
        `</span></div>`).join('') || '<div class="ho-empty sm">Nothing proposed yet.</div>'}</div>
      <div class="mcp-add">
        <input class="mcp-in" id="capPropTitle" placeholder="title" spellcheck="false">
        <input class="mcp-in" id="capPropBody" placeholder="what should be remembered" spellcheck="false">
        <select class="git-select" id="capPropKind">${['rule', 'preference', 'correction', 'skill'].map((k) => `<option value="${k}">${k}</option>`).join('')}</select>
        <button class="ho-btn small" id="capPropAdd">Propose</button>
      </div>
      <div class="ho-sub sm">A proposal changes nothing until you approve it. Approving a skill writes a skill file; anything else goes to memory, under the memory budget.</div>`;

    $('#capLearningSave').addEventListener('click', async () => {
      const r = await post('/api/capabilities/learning', { mode: $('#capLearning').value });
      if (!r.ok) { toast(r.error || 'could not save', true); return; }
      toast('learning set to ' + r.learning.id);
      renderLearning();
    });
    const anBox = $('#capAnalyzer');
    if (anBox) anBox.addEventListener('change', async () => {
      const r = await post('/api/analyzer', { enabled: anBox.checked });
      if (!r.ok) { toast(r.error || 'could not save', true); return; }
      toast('session analysis ' + (r.enabled ? 'on' : 'off'));
    });
    const anRun = $('#capAnalyzerRun');
    if (anRun) anRun.addEventListener('click', async () => {
      anRun.disabled = true;
      toast('reading finished sessions…');
      const r = await post('/api/analyzer/run', {});
      anRun.disabled = false;
      if (!r.ok) { toast(r.error || 'could not run', true); return; }
      toast(`${r.sessions_read} session(s) read, ${r.proposals} proposal(s) added`);
      renderLearning();
    });

    panel.querySelectorAll('[data-art]').forEach((row) => {
      const id = row.dataset.art;
      // The stored artifact, not the rendered row: the row's text now carries the
      // provenance and citations under the rule, and editing must never prefill
      // the body with any of that.
      const art = (lg.artifacts || []).find((a) => a.id === id) || {};
      const act = async (what) => {
        const r = await post(`/api/learning/${encodeURIComponent(id)}/${what}`);
        if (!r.ok) { toast(r.error || 'could not do that', true); return; }
        toast(what === 'approve' ? ('approved, wrote ' + (r.wrote || 'nothing')) : what);
        renderLearning();
      };
      const on = (name, fn) => {
        const b = row.querySelector(`[data-act="${name}"]`);
        if (b) b.addEventListener('click', fn);
      };
      on('papprove', () => act('approve'));
      on('pdisable', () => act('disable'));
      on('preject', () => act('reject'));
      on('pedit', async () => {
        // Prefill from the stored artifact, never from the rendered row: the row's
        // text carries the title plus the provenance and citations under it, and
        // editing that would write the evidence into the rule.
        const next = prompt('Edit the proposal body', art.body || art.title || '');
        if (next == null) return;
        const r = await api('/api/learning/' + encodeURIComponent(id),
          { method: 'PATCH', body: JSON.stringify({ body: next }) });
        toast(r.ok ? 'edited' : (r.error || 'could not edit'), !r.ok);
        if (r.ok) renderLearning();
      });
      on('pdel', async () => {
        const T = window.Tacit || {};
        const propOk = await T.confirm({
          title: 'Delete this proposal?',
          body: 'Anything the rule wrote when it fired is removed with it.',
          okLabel: 'Delete', danger: true,
        });
        if (!propOk) return;
        const r = await api('/api/learning/' + encodeURIComponent(id), { method: 'DELETE' });
        toast(r.ok ? 'deleted' : (r.error || 'could not delete'), !r.ok);
        if (r.ok) renderLearning();
      });
    });
    $('#capPropAdd').addEventListener('click', async () => {
      const body = $('#capPropBody').value.trim();
      if (!body) { toast('say what should be remembered', true); return; }
      const r = await post('/api/learning/propose', {
        kind: $('#capPropKind').value, title: $('#capPropTitle').value.trim(), body,
      });
      if (!r.ok) { toast(r.error || 'could not propose', true); return; }
      toast(r.auto_applied ? 'proposed and applied by the current mode' : 'proposed');
      renderLearning();
    });
  }

  // ── Snapshots (per session) ────────────────────────────────────────────
  // Moved out of Settings: snapshots belong to the session that took them,
  // so the panel is reached from the top bar and lists only this session's.
  // The backend marks each snapshot with the session that took it; snapshots
  // from before that change carry no marker and are counted in the note line
  // rather than silently vanishing.
  // ── snapshot storage ───────────────────────────────────────────────────
  // Undo points are worth disk, but not all the disk. This says where they are,
  // what they cost, and lets a person allocate a ceiling the collector enforces.
  // The default is 5 GB; 0 is unlimited, and only by saying so.
  const GB = 1024 ** 3;

  function fmtStore(n) {
    n = Number(n) || 0;
    const u = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i === 0 ? String(Math.round(n)) : String(parseFloat(n.toFixed(2)))) + ' ' + u[i];
  }

  let snapLocal = { bytes: 0, count: 0 };

  async function renderSnapshotStorage() {
    const box = $('#snapStorage');
    if (!box) return;
    const u = await api('/api/snapshots/usage');
    if (!u || u.ok === false) { box.innerHTML = ''; return; }
    const gb = u.budget ? parseFloat((u.budget / GB).toFixed(2)) : 0;
    const say = (t, err) => {
      const el = $('#snapStoreNote');
      if (el) { el.textContent = t || ''; el.classList.toggle('err', !!err); }
    };
    box.innerHTML = `
      <div class="snap-store" title="${esc(u.dir)}">
        <div class="snap-scope">
          <span class="scope-tag">global</span>
          <span class="snap-used">${esc(fmtStore(u.bytes))}</span>
          <span class="ho-sub">${u.budget ? '/ ' + esc(fmtStore(u.budget)) : '/ unlimited'} · ${u.count} snapshots</span>
          ${u.over ? `<span class="badge warn">${esc(fmtStore(u.over))} over</span>` : ''}
        </div>
        <div class="snap-store-line">
          <input id="snapBudget" class="mcp-in snap-budget" type="number" min="0" step="0.5" value="${gb}" title="GB, 0 = unlimited">
          <span class="ho-sub sm">GB</span>
          <button class="ho-btn small" id="snapBudgetSave">Set limit</button>
          <button class="ho-btn small" id="snapClean">Clean now</button>
        </div>
        <div class="snap-scope">
          <span class="scope-tag local">this session</span>
          <span class="snap-used">${esc(fmtStore(snapLocal.bytes))}</span>
          <span class="ho-sub">${snapLocal.count} snapshots</span>
        </div>
        <div class="ho-sub sm" id="snapStoreNote"></div>
      </div>`;

    $('#snapBudgetSave').addEventListener('click', async () => {
      const v = parseFloat($('#snapBudget').value);
      if (!Number.isFinite(v) || v < 0) { say('enter a number of GB, 0 or more', true); return; }
      const r = await put('/api/snapshots/budget', { bytes: Math.round(v * GB) });
      if (!r || r.ok === false) { say((r && r.error) || 'could not set the limit', true); return; }
      const c = r.collected || {};
      say(`limit ${fmtStore(r.budget)}` + (c.removed && c.removed.length
        ? ` · collected ${c.removed.length} oldest, freed ${fmtStore(c.freed)}`
        : ' · nothing to collect'));
      renderSnapshotStorage();
      renderSnapshots();
    });
    $('#snapClean').addEventListener('click', async () => {
      const r = await post('/api/snapshots/gc');
      if (!r || r.ok === false) { say((r && r.error) || 'could not collect', true); return; }
      say(r.removed && r.removed.length
        ? `collected ${r.removed.length} oldest, freed ${fmtStore(r.freed)}`
        : (r.over ? 'the newest snapshot alone is over the limit; it is kept'
                  : 'already inside the limit'));
      renderSnapshotStorage();
      renderSnapshots();
    });
  }

  async function renderSnapshots() {
    const box = $('#snapList');
    if (!box) return;
    const sid = (window.Tacit && window.Tacit.getSid && window.Tacit.getSid()) || '';
    const project = (window.Tacit && window.Tacit.getWorkdir && window.Tacit.getWorkdir()) || '';
    box.innerHTML = '<div class="ho-loading">Loading snapshots…</div>';
    const d = await api('/api/snapshots?session=' + encodeURIComponent(sid));
    const rows = d.snapshots || [];
    snapLocal = { bytes: d.bytes || 0, count: rows.length };
    let unfiled = 0;
    if (rows.length === 0) {
      const all = await api('/api/snapshots');
      unfiled = (all.snapshots || []).filter((s) => !s.session).length;
    }
    const snapNote = (t, isErr) => {
      const el = $('#snapNote');
      if (el) { el.textContent = t || ''; el.classList.toggle('err', !!isErr); }
    };

    box.innerHTML = `
      <div class="ho-toolbar">
        <span class="ho-sub">${rows.length} snapshot(s) · ${esc(fmt(d.bytes))} bytes · target workspace: <code>${esc(project || '(none selected)')}</code></span>
        <button class="ho-btn small" id="snRefresh">Refresh</button>
      </div>
      <div id="snapStorage"></div>
      ${project ? '' : '<div class="ho-err">Pick a workspace first, restoring needs a target.</div>'}
      ${rows.length === 0 && unfiled ? `<div class="ho-sub sm">${unfiled} earlier snapshot(s) predate per-session tracking and are not listed here.</div>` : ''}
      <div class="snap-list">
        ${rows.map((s) => `
          <div class="card snap-card" data-name="${esc(s.name)}">
            <div class="card-head mcp-head">
              <span class="snap-time">${esc(s.created || s.name)}</span>
              ${s.label ? `<span class="badge">${esc(s.label)}</span>` : ''}
              <span class="badge">${s.file_count} file(s)</span>
              <span class="badge">${esc(fmt(s.bytes))} B</span>
            </div>
            <div class="snap-files">${(s.files || []).slice(0, 12).map(esc).join(' · ')}${s.file_count > 12 ? ' …' : ''}</div>
            <div class="card-actions mcp-actions">
              <button class="ho-btn small" data-act="compare">Compare</button>
              <button class="ho-btn small" data-act="restore">Restore</button>
              <button class="ho-btn small" data-act="delete">Delete</button>
            </div>
            <div class="snap-extra" hidden></div>
          </div>`).join('') || '<div class="ho-empty sm">No snapshots in this session yet, the agent takes one automatically before its first edit of a turn.</div>'}
      </div>`;

    $('#snRefresh').addEventListener('click', renderSnapshots);
    renderSnapshotStorage();

    box.querySelectorAll('.snap-card').forEach((card) => {
      const name = card.dataset.name;
      const extra = card.querySelector('.snap-extra');
      card.querySelector('[data-act="compare"]').addEventListener('click', async () => {
        if (!project) { snapNote('pick a workspace first', true); return; }
        const r = await post('/api/snapshots/compare', { name, project });
        extra.hidden = false;
        if (!r.ok) { extra.innerHTML = `<div class="ho-err">${esc(r.error || 'failed')}</div>`; return; }
        const list = (label, items, cls) => items.length
          ? `<div class="compare-group ${cls}"><span class="compare-label">${label} (${items.length})</span>` +
            items.slice(0, 40).map((f) => `<div class="compare-file">${esc(f)}</div>`).join('') + '</div>'
          : '';
        extra.innerHTML = r.count
          ? list('changed in your workspace', r.changed, 'chg') +
            list('added since', r.added, 'add') +
            list('removed since', r.removed, 'del')
          : '<div class="ho-sub">Identical to the snapshot.</div>';
      });
      card.querySelector('[data-act="restore"]').addEventListener('click', async () => {
        if (!project) { snapNote('pick a workspace first', true); return; }
        const T = window.Tacit || {};
        const restoreOk = await T.confirm({
          title: `Restore ${name}?`,
          body: `Files in ${project} are overwritten with the snapshot copies.`,
          okLabel: 'Restore', danger: true,
        });
        if (!restoreOk) return;
        const r = await post('/api/snapshots/restore', { name, project });
        snapNote(r.ok ? (r.message || 'restored') : (r.error || 'restore failed'), !r.ok);
        if (r.ok) renderSnapshots();
      });
      card.querySelector('[data-act="delete"]').addEventListener('click', async () => {
        const T = window.Tacit || {};
        const snapOk = await T.confirm({
          title: `Delete snapshot ${name}?`,
          body: 'This undo point is gone for good. Files in your workspace are untouched.',
          okLabel: 'Delete', danger: true,
        });
        if (!snapOk) return;
        const r = await api('/api/snapshots/' + encodeURIComponent(name), { method: 'DELETE' });
        snapNote(r.ok ? `deleted, freed ${fmtStore(r.freed)}` : (r.error || 'delete failed'), !r.ok);
        if (r.ok) { renderSnapshotStorage(); renderSnapshots(); }
      });
    });
  }

  function openSnapshots() {
    const ov = $('#snapOverlay');
    if (!ov) return;
    ov.hidden = false;
    renderSnapshots();
  }

  // Reached from the transcript: the control on the message that caused a snapshot
  // opens this session's overlay, scrolls to that card and runs its Compare, so
  // "what did that turn nearly break" is one click instead of a hunt through a
  // list. The card is matched by its dataset rather than by a selector built from
  // the name, so a snapshot name can never become markup.
  async function openSnapshot(name) {
    const ov = $('#snapOverlay');
    if (!ov) return;
    ov.hidden = false;
    await renderSnapshots();
    const box = $('#snapList');
    if (!box) return;
    const want = String(name || '');
    const card = Array.from(box.querySelectorAll('.snap-card'))
      .find((c) => c.dataset.name === want);
    if (!card) return;
    card.scrollIntoView({ block: 'center' });
    const btn = card.querySelector('[data-act="compare"]');
    if (btn) btn.click();
  }
  function closeSnapshots() {
    const ov = $('#snapOverlay');
    if (ov) ov.hidden = true;
  }

  // ── Durable memory ─────────────────────────────────────────────────────
  async function renderMemory() {
    const panel = $('#panel-memory');
    panel.innerHTML = '<div class="ho-loading">Loading memories…</div>';
    // One switch for the whole feature: the mode in Settings > Capabilities
    // decides what is injected, what the agent may call and what this preview
    // shows. There is no vault plugin to enable on top of it, so this panel
    // reads and writes that mode directly.
    const c = await api('/api/capabilities');
    const d = await api('/api/memory');
    const st = d.stats || {};
    const startup = await api('/api/memory/startup');
    const rows = d.memories || [];
    const rep = c.memory_report || {};
    // resolve() returns the selection's id and the registry row under
    // `provider`, the human name lives on the row, not on the selection.
    const memId = (c.memory || {}).id || 'off';
    const memName = ((c.memory || {}).provider || {}).name || memId;
    const memOptions = (c.providers || []).filter((p) => p.kind === 'memory');
    const memOpt = (r) => `<option value="${esc(r.id)}"${r.id === memId ? ' selected' : ''}>` +
      `${esc(r.name)}</option>`;

    const memRow = (m) => `
      <div class="mem-row ${m.enabled ? '' : 'off'}" data-id="${m.id}">
        <span class="mem-type badge">${esc(m.type)}</span>
        <span class="mem-scope badge">${esc(m.scope)}</span>
        <span class="mem-conf badge conf-${esc(m.confidence)}">${esc(m.confidence)}</span>
        <span class="mem-text">${esc((m.content || '').slice(0, 220))}</span>
        <span class="badge">${esc(fmt(m.token_estimate))} tok</span>
        <span class="badge">used ${m.use_count}×</span>
        <span class="mem-actions">
          <button class="ho-btn small icon-only" data-act="pin" title="${m.pinned ? 'Unpin' : 'Pin'}" aria-label="${m.pinned ? 'Unpin this memory' : 'Pin this memory'}">${icon('pin')}</button>
          <button class="ho-btn small" data-act="toggle">${m.enabled ? 'on' : 'off'}</button>
          <button class="ho-btn small" data-act="edit">edit</button>
          <button class="ho-btn small danger icon-only" data-act="del" title="Remove" aria-label="Remove">${icon('close')}</button>
        </span>
      </div>`;

    panel.innerHTML = `
      <div class="ho-toolbar">
        <span class="ho-sub">Memory is <strong>${esc(memName)}</strong>.</span>
        <select class="git-select" id="memMode">${memOptions.map(memOpt).join('')}</select>
        <label class="chk">Budget <input id="memBudget" class="mcp-in sm" type="number" min="0" max="2000" value="${rep.budget || 0}"> tokens</label>
        <button class="ho-btn small primary" id="memSave">Save</button>
        <button class="ho-btn small" id="mvExtract">Extract from session</button>
        <button class="ho-btn small" id="mvSummarise">Summarise session</button>
        <button class="ho-btn small" id="mvCompress">Compress startup set</button>
      </div>
      <div class="ho-sub sm">One switch decides everything: the mode sets what is injected at the
        start of a turn, whether the agent gets its recall and add tools, and what the preview
        below shows. <em>Off</em> injects nothing and offers no tools; <em>Explicit</em> injects
        only what you wrote or approved, with no mid-turn retrieval; <em>JIT</em> and
        <em>Everything</em> also let the agent search the vault during a turn.</div>
      <div class="tok-table">
        <div class="tok-row"><span class="tok-label">Memories</span><span class="tok-value">${st.count || 0}</span><span class="tok-hint">${st.enabled || 0} enabled, ${st.pinned || 0} pinned</span></div>
        <div class="tok-row"><span class="tok-label">Injected at startup</span><span class="tok-value">${esc(startup.display || fmt(startup.tokens))}</span><span class="tok-hint">of ${rep.budget || 0}-token budget, ${startup.count || 0} note(s)</span></div>
        <div class="tok-row"><span class="tok-label">Held back by budget</span><span class="tok-value">${startup.held_back || 0}</span></div>
        <div class="tok-row"><span class="tok-label">All memories if injected</span><span class="tok-value">${esc(fmt(st.total_tokens))}</span><span class="tok-hint">the cost the budget avoids</span></div>
      </div>
      <div class="ho-section">Startup block preview</div>
      <pre class="mem-preview">${esc(startup.text || (startup.mode === 'off' ? 'Memory is off, nothing is injected.' : '(nothing fits the budget yet)'))}</pre>
      <div class="ho-section">Add a memory</div>
      <div class="mcp-add">
        <input class="mcp-in" id="memContent" placeholder="a durable fact, preference or decision" spellcheck="false">
        <select id="memType" class="git-select">${['preference', 'project_fact', 'decision', 'lesson', 'pattern', 'contact', 'other'].map((t) => `<option>${t}</option>`).join('')}</select>
        <select id="memConf" class="git-select">${['low', 'medium', 'high'].map((t) => `<option${t === 'medium' ? ' selected' : ''}>${t}</option>`).join('')}</select>
        <label class="chk"><input type="checkbox" id="memPin"> pin</label>
        <button class="ho-btn primary" id="memAdd">Add</button>
      </div>
      <div class="ho-section">Memories <span class="ho-count">${rows.length}</span></div>
      <div class="mem-list">${rows.map(memRow).join('') || '<div class="ho-empty sm">Nothing stored yet.</div>'}</div>`;

    $('#memSave').addEventListener('click', async () => {
      // mode and budget travel together: they are one setting, and saving them
      // separately is how the two came to disagree about what memory costs.
      const r = await post('/api/capabilities/memory', {
        mode: $('#memMode').value, budget: parseInt($('#memBudget').value, 10) || 0,
      });
      if (!r.ok) { note(r.error || 'could not save that', true); return; }
      const savedBudget = parseInt($('#memBudget').value, 10) || 0;
      note(`memory set to ${r.memory.id}` +
           (r.memory.id === 'off' ? ', nothing is injected and the agent gets no memory tools'
            : ` · ${savedBudget}-token budget`));
      renderMemory();
    });

    $('#memAdd').addEventListener('click', async () => {
      const content = $('#memContent').value.trim();
      if (!content) { note('content is required', true); return; }
      const r = await post('/api/memory', {
        content, type: $('#memType').value, confidence: $('#memConf').value,
        pinned: $('#memPin').checked, source: 'user',
      });
      note(r.ok ? 'memory added' : (r.error || 'failed'), !r.ok);
      if (r.ok) renderMemory();
    });

    $('#mvExtract').addEventListener('click', async () => {
      const sid = (window.Tacit && window.Tacit.getSid && window.Tacit.getSid()) || '';
      note('asking the model for candidate memories…');
      const r = await post('/api/memory/extract', { sid });
      if (!r.ok) { note(r.error || 'extract failed', true); return; }
      if (!r.candidates.length) { note('no candidates proposed'); return; }
      const box = document.createElement('div');
      box.className = 'mem-candidates';
      box.innerHTML = '<div class="ho-section">Proposed, approve or skip</div>' +
        r.candidates.map((c, i) => `
          <div class="mem-cand" data-i="${i}">
            <span class="badge">${esc(c.type)}</span>
            <span class="badge conf-${esc(c.confidence)}">${esc(c.confidence)}</span>
            <span class="badge">${esc(c.token_display || fmt(c.token_estimate))}</span>
            <input class="mcp-in" value="${esc(c.content)}">
            <button class="ho-btn small primary" data-act="ok">Approve</button>
            <button class="ho-btn small" data-act="no">Skip</button>
          </div>`).join('');
      panel.insertBefore(box, panel.querySelector('.ho-section'));
      box.querySelectorAll('.mem-cand').forEach((row) => {
        const c = r.candidates[parseInt(row.dataset.i, 10)];
        row.querySelector('[data-act="ok"]').addEventListener('click', async () => {
          const content = row.querySelector('input').value;
          const res = await post('/api/memory', { content, type: c.type, confidence: c.confidence,
            source: 'session_extract' });
          row.remove();
          note(res.ok ? 'approved' : (res.error || 'failed'), !res.ok);
          if (res.ok) renderMemory();
        });
        row.querySelector('[data-act="no"]').addEventListener('click', () => row.remove());
      });
    });

    $('#mvSummarise').addEventListener('click', async () => {
      const sid = (window.Tacit && window.Tacit.getSid && window.Tacit.getSid()) || '';
      if (!sid) { note('no session is open', true); return; }
      note('summarising this session…');
      const preview = await post('/api/memory/summarise', { sid });
      if (!preview.ok) { note(preview.error || 'could not summarise', true); return; }
      const box = document.createElement('div');
      box.className = 'mem-candidates';
      box.innerHTML =
        `<div class="ho-section">Session summary, ${esc(preview.display)} tokens</div>` +
        `<pre class="mem-preview">${esc(preview.summary)}</pre>` +
        `<div class="mcp-add">
           <input class="mcp-in sm" id="mvSumTtl" type="number" min="0" placeholder="ttl days">
           <button class="ho-btn small primary" id="mvSumSave">Save to memory</button>
           <button class="ho-btn small" id="mvSumCancel">Cancel</button>
         </div>`;
      panel.insertBefore(box, panel.querySelector('.ho-section'));
      $('#mvSumCancel').addEventListener('click', () => box.remove());
      $('#mvSumSave').addEventListener('click', async () => {
        const ttl = parseInt($('#mvSumTtl').value, 10) || 0;
        const saved = await post('/api/memory/summarise',
          { sid, text: preview.summary, save: true, ttl_days: ttl });
        note(saved.ok ? 'saved as a session summary' : (saved.error || 'could not save'), !saved.ok);
        box.remove();
        if (saved.ok) renderMemory();
      });
    });

    $('#mvCompress').addEventListener('click', async () => {
      note('compressing the startup set…');
      const preview = await post('/api/memory/compress', { apply: false });
      if (!preview.ok) { note(preview.error || 'compress failed', true); return; }
      const html = `
        <div class="ho-section">Compression preview, ${esc(preview.before_display)} to ${esc(preview.after_display)} (saves ${esc(preview.saved_display)})</div>
        <pre class="mem-preview">${esc(preview.after)}</pre>
        <div class="ho-toolbar">
          <span class="ho-sub">Nothing is changed until you apply it.</span>
          <button class="ho-btn primary" id="memApply">Apply (disables the originals)</button>
          <button class="ho-btn" id="memCancel">Cancel</button>
        </div>`;
      const box = document.createElement('div');
      box.className = 'mem-candidates';
      box.innerHTML = html;
      panel.insertBefore(box, panel.querySelector('.ho-section'));
      $('#memCancel').addEventListener('click', () => box.remove());
      $('#memApply').addEventListener('click', async () => {
        const applied = await post('/api/memory/compress', { apply: true });
        note(applied.ok ? `applied, saved ${applied.saved_display}` : (applied.error || 'failed'), !applied.ok);
        box.remove();
        renderMemory();
      });
    });

    panel.querySelectorAll('.mem-row').forEach((row) => {
      const id = row.dataset.id;
      const m = rows.find((x) => String(x.id) === String(id));
      row.querySelector('[data-act="pin"]').addEventListener('click', async () => {
        await patch('/api/memory/' + id, { pinned: !m.pinned });
        renderMemory();
      });
      row.querySelector('[data-act="toggle"]').addEventListener('click', async () => {
        await patch('/api/memory/' + id, { enabled: !m.enabled, pinned: m.enabled ? false : m.pinned });
        renderMemory();
      });
      row.querySelector('[data-act="edit"]').addEventListener('click', async () => {
        const next = prompt('Edit memory', m.content);
        if (next == null) return;
        const r = await patch('/api/memory/' + id, { content: next });
        note(r.ok ? 'updated' : (r.error || 'failed'), !r.ok);
        renderMemory();
      });
      row.querySelector('[data-act="del"]').addEventListener('click', async () => {
        const T = window.Tacit || {};
        const memOk = await T.confirm({
          title: 'Delete this memory?',
          body: 'The record is gone at once. The transcript it came from is untouched.',
          okLabel: 'Delete', danger: true,
        });
        if (!memOk) return;
        await api('/api/memory/' + id, { method: 'DELETE' });
        renderMemory();
      });
    });
  }

  // ── Plugins ────────────────────────────────────────────────────────────
  async function renderPlugins() {
    const panel = $('#panel-plugins');
    panel.innerHTML = '<div class="ho-loading">Loading plugins…</div>';
    const d = await api('/api/plugins');
    const rows = d.plugins || [];
    const impact = d.impact || { total: 0 };
    const mounts = d.mounts || [];
    panel.innerHTML = `
      <div class="ho-toolbar">
        <span class="ho-sub">Disabled by default. A plugin contributes nothing until you enable it.</span>
        <button class="ho-btn small primary" id="pluginInstallBtn">Install .zip / .rar</button>
        <input id="pluginArchive" type="file" accept=".zip,.rar" hidden>
        <span class="badge">startup impact: ${esc(fmt(impact.total))} tokens</span>
        ${mounts.map((m) => `<a class="ho-btn small primary" href="${esc(m)}/" target="_blank" rel="noopener">Open ${esc(m)}</a>`).join('')}
      </div>
      ${rows.map((p) => `
        <div class="card plug-card" data-id="${esc(p.id)}">
          <div class="card-head mcp-head">
            <span class="mcp-name">${esc(p.name)}</span>
            <span class="badge">v${esc(p.version)}</span>
            <span class="badge ${p.enabled ? 'on' : ''}">${p.enabled ? 'enabled' : 'disabled'}</span>
            <span class="badge">${esc(fmt(p.token_budget))} tok</span>
            <span class="badge">${esc(p.source)}</span>
            ${(p.provides || []).map((x) => `<span class="badge">${esc(x)}</span>`).join('')}
          </div>
          <div class="mcp-meta">${esc(p.description)}</div>
          ${(p.permissions || []).length ? `<div class="mcp-meta"><span class="ho-sub">permissions: ${esc(p.permissions.join(', '))}</span></div>` : ''}
          ${p.error ? `<div class="ho-err">${esc(p.error)}</div>` : ''}
          <div class="card-actions mcp-actions">
            <button class="ho-btn small ${p.enabled ? '' : 'primary'}" data-act="toggle">${p.enabled ? 'Disable' : 'Enable'}</button>
            ${(p.settings || []).length ? '<button class="ho-btn small" data-act="settings">Settings</button>' : ''}
            <button class="ho-btn small" data-act="logs">Logs</button>
          </div>
          <div class="plug-extra" hidden></div>
        </div>`).join('')}`;

    $('#pluginInstallBtn').addEventListener('click', () => $('#pluginArchive').click());
    $('#pluginArchive').addEventListener('change', async (ev) => {
      const file = ev.target.files && ev.target.files[0];
      if (!file) return;
      note(`Installing ${file.name}…`);
      const r = await api('/api/plugins/install', {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream', 'X-Tacit-Filename': file.name },
        body: file,
      });
      note(r.ok ? `${r.name} installed; enable it when you are ready` : (r.error || 'Install failed'), !r.ok);
      ev.target.value = '';
      renderPlugins();
    });

    panel.querySelectorAll('.plug-card').forEach((card) => {
      const id = card.dataset.id;
      const p = rows.find((x) => x.id === id);
      const extra = card.querySelector('.plug-extra');
      card.querySelector('[data-act="toggle"]').addEventListener('click', async () => {
        const act = p.enabled ? 'disable' : 'enable';
        const r = await post(`/api/plugins/${encodeURIComponent(id)}/${act}`);
        const profileNote = r.profile ? `; ${r.profile} profile active` : '';
        note(r.ok ? `${p.name} ${act}d${profileNote}` : (r.error || 'failed'), !r.ok);
        renderPlugins();
      });
      card.querySelector('[data-act="logs"]').addEventListener('click', async () => {
        const r = await api(`/api/plugins/${encodeURIComponent(id)}/logs`);
        extra.hidden = false;
        extra.innerHTML = '<pre class="mem-preview">' +
          esc((r.logs || []).map((l) => `${l.level}  ${l.message}`).join('\n') || 'no log entries') + '</pre>';
      });
      const setBtn = card.querySelector('[data-act="settings"]');
      if (setBtn) setBtn.addEventListener('click', async () => {
        const r = await api(`/api/plugins/${encodeURIComponent(id)}/settings`);
        extra.hidden = false;
        extra.innerHTML = (r.schema || []).map((s) => {
          const v = r.values[s.key];
          const input = s.type === 'bool'
            ? `<input type="checkbox" class="plug-set" data-key="${esc(s.key)}" ${v ? 'checked' : ''}>`
            : `<input class="mcp-in sm plug-set" data-key="${esc(s.key)}" value="${esc(v)}">`;
          return `<label class="chk">${esc(s.label || s.key)} ${input}</label>`;
        }).join('') + '<button class="ho-btn small primary" data-act="save">Save</button>';
        extra.querySelector('[data-act="save"]').addEventListener('click', async () => {
          const values = {};
          extra.querySelectorAll('.plug-set').forEach((el) => {
            values[el.dataset.key] = el.type === 'checkbox' ? el.checked : el.value;
          });
          const saved = await put(`/api/plugins/${encodeURIComponent(id)}/settings`, values);
          note(saved.ok ? 'settings saved' : (saved.error || 'failed'), !saved.ok);
        });
      });
    });
  }

  function fmt(n) {
    n = Number(n) || 0;
    if (n < 1000) return String(n);
    if (n < 1e6) return (n / 1000).toFixed(1).replace('.0', '') + 'k';
    return (n / 1e6).toFixed(1).replace('.0', '') + 'M';
  }

  install();
  // Open Settings on one specific tab, from outside the overlay. The MCP panel's
  // "add a server" and "the tools themselves" actions both land here, and a tab
  // that is `advanced` is hidden until the advanced switch is on: clicking a hidden
  // button selects nothing and the overlay opens on whatever was last visited, so
  // the switch has to be turned on first rather than assumed already on.
  function openTab(id) {
    if (window.TacitHarness) window.TacitHarness.open();
    const btn = document.querySelector('.ho-tab[data-tab="' + id + '"]');
    if (!btn) return;
    if (btn.hidden) {
      const cb = $('#advToggle');
      if (cb) { cb.checked = true; cb.dispatchEvent(new Event('change')); }
    }
    btn.click();
  }

  window.TacitPlatform = { render, openSnapshots, openSnapshot, openTab };
})();
