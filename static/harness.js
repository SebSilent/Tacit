/* Tacit Harness, providers · skills · tools manager.
 * Talks to /api/providers, /api/skills, /api/tools, /api/harness/*.
 * Edits ~/.tacit/models.json, prefs.json and skills/ on the server;
 * nothing here is injected into the LLM prompt. */
(() => {
'use strict';
const $ = s => document.querySelector(s);
const overlay = $('#harnessOverlay');
const note = $('#hoNote');

function setNote(t, err) { note.textContent = t || ''; note.classList.toggle('err', !!err); }

async function api(path, opts = {}) {
  try {
    const r = await fetch(path, opts);
    let j = {};
    try { j = await r.json(); } catch (e) {}
    if (!r.ok && !j.error) j.error = 'HTTP ' + r.status;
    return j;
  } catch (e) {
    return { ok: false, error: String(e) };
  }
}
const post = (path, body) => api(path, {
  method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body || {})
});

function esc(t) {
  return String(t ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

// ── shell: open / close / tabs ───────────────────────────────────────
$('#harnessBtn').addEventListener('click', openOverlay);
$('#hoClose').addEventListener('click', closeOverlay);
overlay.addEventListener('click', e => { if (e.target === overlay) closeOverlay(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !overlay.hidden) closeOverlay(); });

$('#hoTabs').addEventListener('click', e => {
  const btn = e.target.closest('.ho-tab'); if (!btn) return;
  document.querySelectorAll('.ho-tab').forEach(b => b.classList.toggle('active', b === btn));
  const tab = btn.dataset.tab;
  document.querySelectorAll('.ho-panel').forEach(p => p.hidden = (p.id !== 'panel-' + tab));
  loadPanel(tab);
});

function openOverlay() { overlay.hidden = false; setNote(''); loadPanel(activeTab()); }
// The theme the cursor is currently previewing, or null. Kept here rather than
// derived from the DOM because `endPreview()` needs the COMMITTED theme, which is
// exactly what the DOM attribute no longer says.
let previewing = null;
function stopThemePreview() {
  if (previewing === null) return;
  previewing = null;
  if (window.TacitTheme) window.TacitTheme.endPreview();
}
function closeOverlay() { stopThemePreview(); overlay.hidden = true; setNote(''); }
function activeTab() {
  const t = document.querySelector('.ho-tab.active');
  return t ? t.dataset.tab : 'general';
}
function loadPanel(tab) {
  // Switching tabs replaces the appearance panel's markup wholesale, which kills
  // the hovered card without a `pointerleave`. Same reason as in the renderer.
  stopThemePreview();
  if (tab === 'providers') return renderProviders();
  if (tab === 'tools') return renderSkillsAndTools();
  if (tab === 'appearance') return renderAppearancePanel();
  // Everything else belongs to platform.js: the general tab and every advanced
  // one. Reopening the overlay used to refresh only the four tabs above, so the
  // panel you were looking at kept whatever it rendered last time. Harmless for a
  // static list, wrong for Prompts, whose live half is rebuilt from the current
  // session's project: pick another folder, reopen Settings, and it still named
  // the old one. `render()` ignores a tab it does not own, so this is a refresh
  // and not a second owner of the same panel.
  if (window.TacitPlatform) return window.TacitPlatform.render(tab);
}

// ═══════════════════════ SKILLS & TOOLS (one tab) ═══════════════════════
// The two managers used to be separate tabs; they are one surface now. Each
// renderer fills its own sub-container, so neither renderer's wiring had to
// change, and a slow skills fetch cannot blank an already-drawn tools list.
async function renderSkillsAndTools() {
  const panel = $('#panel-tools');
  panel.innerHTML = '';
  const skillsBox = document.createElement('div');
  const toolsBox = document.createElement('div');
  panel.appendChild(skillsBox);
  panel.appendChild(toolsBox);
  await Promise.all([renderSkills(skillsBox), renderTools(toolsBox)]);
}

// ═══════════════════════════ APPEARANCE ═══════════════════════════
function renderAppearancePanel() {
  const panel = $('#panel-appearance');
  const T = window.TacitTheme;
  if (!T) { panel.innerHTML = '<div class="ho-empty">Theme engine unavailable.</div>'; return; }
  const cur = T.current();
  // The preview is a nested `data-theme` subtree, so every colour in it comes from the
  // theme block itself: the ground, the accent on its own badge, the accent filled with
  // its own `--on-accent`, the muted tier, the hairline. A swatch painted from a literal
  // gradient was a second, hand-copied description of the palette, and it was the only
  // reason the stylesheet was allowed to hold colour literals outside the theme blocks.
  const card = t => `
      <button class="card theme-card ${t.id === cur ? 'active' : ''}" data-theme="${esc(t.id)}"${
        t.id === cur ? ' aria-current="true"' : ''}>
        <span class="theme-prev" data-theme="${esc(t.id)}" aria-hidden="true">
          <span class="tp-row"><span class="tp-badge">read_file</span><span class="tp-dim">1.2s</span></span>
          <span class="tp-text">Runs the suite before it answers</span>
          <span class="tp-fill">Report</span>
        </span>
        <span class="theme-meta"><b>${esc(t.name)}</b><small>${esc(t.hint)}</small></span>
        <span class="theme-check">${t.id === cur ? icon('check', 'theme-check-ic') + 'Active' : ''}</span>
      </button>`;
  // Twenty cards in one undifferentiated grid is the problem: the eye has no way to
  // rule out half of them, so every scan re-reads the whole set. Grouping by tone lets
  // someone pick a light theme and then only read light themes. Unknown tones get their
  // own group rather than being silently dropped into one of the others.
  const tones = [];
  T.themes.forEach(t => { if (!tones.includes(t.tone)) tones.push(t.tone); });
  const LABEL = { dark: 'Dark', light: 'Light' };
  // The filter is the second half of the same idea. Grouping tells you which ten you are
  // looking at; filtering lets you stop looking at the other ten. It is stored per browser
  // beside the theme itself, because it is a way of using the picker rather than a property
  // of the machine, and it defaults to All so the panel never opens on an empty grid.
  let toneFilter = 'all';
  try { toneFilter = localStorage.getItem('tacit.tone') || 'all'; } catch (e) { /* private mode */ }
  if (toneFilter !== 'all' && !tones.includes(toneFilter)) toneFilter = 'all';
  const shown = toneFilter === 'all' ? tones : [toneFilter];
  // Pinned: the theme you are wearing leads its group. Reading twenty names to find out
  // which one is on the screen is the panel asking you to remember what it already knows.
  const inTone = tone => {
    const list = T.themes.filter(x => x.tone === tone);
    // `cur` is an id string, not a theme, so it has to be looked up before it can lead
    // the group; putting it in the array as-is dropped it on the floor, because a string
    // has no `.tone` to survive the filter with.
    const worn = T.themes.find(x => x.id === cur);
    return [worn, ...list.filter(x => x.id !== cur)].filter(x => x && x.tone === tone);
  };
  const R = window.TacitReport;
  const on = R ? R.enabled() : false;
  const view = R ? R.view() : 'both';
  const VIEW = {
    report: 'Only the report. The working stays in the transcript and off the screen.',
    both: 'The report on top, the working folded under it with its counts showing.',
    working: 'Today. No card, no fold, the whole reply in one column of prose.',
  };
  panel.innerHTML = `
    <div class="ho-toolbar">
      <span class="ho-sub">Applies instantly, stored in this browser (<code>tacit.theme</code>).</span>
      <span class="seg" id="toneSeg" role="group" aria-label="Show themes of one tone">
        ${['all'].concat(tones).map(k => `<button data-tone="${esc(k)}"${
          toneFilter === k ? ' class="active" aria-pressed="true"' : ''}>${
          esc(k === 'all' ? 'All' : (LABEL[k] || k))}</button>`).join('')}
      </span>
    </div>` +
    shown.map(tone => `
    <div class="theme-group">
      <div class="theme-group-label">${esc(LABEL[tone] || tone)}<span class="theme-group-count">${
        inTone(tone).length}</span></div>
      <div class="theme-cards">${inTone(tone).map(card).join('')}</div>
    </div>`).join('') + `
    <div class="ho-section">Transcript</div>
    <div class="tool-row" data-perm="density">
      <span class="tool-name">Density</span>
      <span class="tool-desc">Compact fits more of a turn on screen; roomy is easier to read
        for long. This browser only, so a fork or a reload keeps your choice.</span>
      <div class="seg" id="densitySeg">
        <button data-dens="compact">Compact</button>
        <button data-dens="default">Default</button>
        <button data-dens="roomy">Roomy</button>
      </div>
    </div>
    <div class="tool-row ${on ? '' : 'off'}" data-perm="report-mode">
      <span class="tool-name">Report mode</span>
      <span class="tool-desc">Splits a reply into the answer, shown as a card, and the working,
        folded under one control that closes itself when the turn ends. Costs 317 characters of
        standing instruction per turn; the transcript, the export and what the model re-reads
        stay as they are.</span>
      <button class="tgl ${on ? 'on' : ''}" id="reportModeTgl" role="switch" aria-checked="${on}"
        title="${on ? 'Disable' : 'Enable'}"><span class="tgl-knob"></span></button>
    </div>
    ${on ? `
    <div class="tool-row" data-perm="report-view">
      <span class="tool-name">What each reply shows</span>
      <span class="tool-desc">${esc(VIEW[view] || VIEW.both)}</span>
      <div class="seg" id="reportViewSeg">
        <button data-view="report"${view === 'report' ? ' class="active"' : ''}>Report</button>
        <button data-view="both"${view === 'both' ? ' class="active"' : ''}>Both</button>
        <button data-view="working"${view === 'working' ? ' class="active"' : ''}>Working</button>
      </div>
    </div>` : ''}`;
  // A repaint destroys the card under the cursor, so no `pointerleave` ever fires
  // for it: drop any live preview by hand first, or the committed theme never comes
  // back and the flag claims there was never a preview.
  stopThemePreview();
  panel.querySelectorAll('.theme-card').forEach(b => {
    const id = b.dataset.theme;
    b.addEventListener('click', () => {
      stopThemePreview();
      T.apply(id);
      renderAppearancePanel();
    });
    // `pointerenter`, not `mouseover`: the card holds three child spans, and
    // `mouseover` re-fires on every move between them.
    b.addEventListener('pointerenter', () => { previewing = id; T.preview(id); });
    b.addEventListener('pointerleave', () => { if (previewing === id) stopThemePreview(); });
    // Same preview for the keyboard, or the feature is mouse-only.
    b.addEventListener('focus', () => { previewing = id; T.preview(id); });
    b.addEventListener('blur', () => { if (previewing === id) stopThemePreview(); });
  });
  // Report mode repaints the panel on every change, because the second row only
  // exists while the first is on, and a row that stays on screen explaining a
  // disabled feature is a lie about what is in force.
  const rTgl = panel.querySelector('#reportModeTgl');
  if (rTgl) rTgl.addEventListener('click', () => {
    // `persist` is what makes this a machine preference rather than a mood: the
    // handler re-reads the server's answer and corrects the row if they disagree.
    R.setEnabled(!R.enabled(), { persist: true });
    renderAppearancePanel();
  });
  // The current value is read off the document rather than through a second exported
  // getter, so the panel never holds its own idea of what is set. `applyDensity` paints the
  // segment by id, and this is the only #densitySeg in the app now.
  const dens = document.documentElement.dataset.density || 'default';
  const dSeg = panel.querySelector('#densitySeg');
  if (dSeg) {
    dSeg.querySelectorAll('button').forEach(b =>
      b.classList.toggle('active', b.dataset.dens === dens));
    dSeg.addEventListener('click', e => {
      const b = e.target.closest('button[data-dens]');
      if (!b) return;
      if (!(window.Tacit && window.Tacit.setDensity)) { toast('The chat client is not loaded, so density cannot be set. Reload the page', true); return; }
      window.Tacit.setDensity(b.dataset.dens);
    });
  }
  const tSeg = panel.querySelector('#toneSeg');
  if (tSeg) tSeg.addEventListener('click', e => {
    const b = e.target.closest('button[data-tone]');
    if (!b) return;
    toneFilter = b.dataset.tone;
    try { localStorage.setItem('tacit.tone', toneFilter); } catch (e2) { /* private mode */ }
    renderAppearancePanel();
  });
  const rSeg = panel.querySelector('#reportViewSeg');
  if (rSeg) rSeg.addEventListener('click', e => {
    const b = e.target.closest('button[data-view]');
    if (!b) return;
    R.setView(b.dataset.view);
    renderAppearancePanel();
  });
}

// Keep session actions in the sidebar / command palette, not in the harness.

// ═══════════════════════════ PROVIDERS ══════════════════════════════
async function renderProviders() {
  const panel = $('#panel-providers');
  panel.innerHTML = '<div class="ho-loading">Loading providers…</div>';
  const data = await api('/api/providers');
  const providers = data.providers || {};
  const defaultModel = data.default || '';
  // The published list from models.dev: picking a provider by name fills its
  // endpoint and key variable, and each provider's known models fill the
  // numbers the blank form would otherwise leave at zero.
  const cat = await api('/api/catalog/providers').catch(() => ({ providers: [] }));
  const knownProviders = cat.providers || [];
  const knownProvider = {};
  for (const p of knownProviders) knownProvider[p.id] = p;
  const catModels = await api('/api/catalog/models').catch(() => ({ models: [] }));
  const suggested = {};
  for (const m of (catModels.models || [])) {
    (suggested[m.provider] = suggested[m.provider] || []).push(m);
  }

  let html = `
    <div class="ho-toolbar">
      <button class="ho-btn primary" id="pvAddBtn">
        ${icon('plus')}
        Add provider
      </button>
      <span class="ho-sub">Registry: <code>~/.tacit/models.json</code></span>
    </div>
    <div class="ho-form" id="pvForm" hidden>
      <datalist id="pvKnown">
        ${knownProviders.map(p => `<option value="${esc(p.id)}">${esc(p.name || p.id)}</option>`).join('')}
      </datalist>
      <div class="ho-form-grid">
        <label>Name <input id="pvName" list="pvKnown" placeholder="openai, anthropic, deepseek…" spellcheck="false"></label>
        <label>Base URL <input id="pvBase" placeholder="http://192.168.x.x:8100/v1" spellcheck="false"></label>
        <label>API key <input id="pvKey" placeholder="noop (or ENV_VAR_NAME)" spellcheck="false"></label>
        <label>API
          <select id="pvApi"><option value="openai-completions">openai-completions</option></select>
        </label>
      </div>
      <div class="ho-form-actions">
        <button class="ho-btn primary" id="pvCreate">Create</button>
        <button class="ho-btn" id="pvCancel">Cancel</button>
      </div>
    </div>
    <div class="prov-list">`;

  const names = Object.keys(providers);
  if (!names.length) {
    html += '<div class="ho-empty">No providers configured.</div>';
  }
  for (const name of names) {
    const p = providers[name];
    const keyBadge = p.apiKey.kind === 'env'
      ? `<span class="badge key">env:${esc(p.apiKey.env)}${p.apiKey.env_set ? '' : ' (unset)'}</span>`
      : (p.apiKey.kind === 'value' ? '<span class="badge key">key</span>' : '<span class="badge key">no-key</span>');
    html += `
      <div class="card prov-card" data-prov="${esc(name)}">
        <div class="card-head prov-head">
          <div class="prov-name">${esc(name)} ${keyBadge}</div>
          <div class="card-actions">
            <button class="ho-btn small" data-act="edit-prov" title="Edit name, endpoint or key">Edit</button>
            <button class="ho-btn small" data-act="probe" title="Re-scan">Re-scan</button>
            <button class="ho-btn small danger" data-act="del" title="Delete">Delete</button>
          </div>
        </div>
        <div class="prov-meta"><code>${esc(p.baseUrl || '')}</code> · ${esc(p.api || '')}</div>
        <div class="prov-edit" hidden>
          <input class="mcp-in pe-name" value="${esc(name)}" placeholder="provider id" spellcheck="false">
          <input class="mcp-in pe-base" value="${esc(p.baseUrl || '')}" placeholder="base URL" spellcheck="false">
          <input class="mcp-in pe-key" placeholder="API key (blank keeps the saved one)" spellcheck="false">
          <button class="ho-btn small primary" data-act="save-prov">Save</button>
          <button class="ho-btn small" data-act="cancel-prov">Cancel</button>
          <span class="ho-sub sm">Renaming moves the default and every session that points here.</span>
        </div>
        <div class="model-list">`;
    const models = p.models || [];
    const knownModels = suggested[name] || [];
    const modelList = knownModels.length
      ? `<datalist id="ml-${esc(name)}">${knownModels.map(m => `<option value="${esc(m.id)}">${esc(m.name || m.id)}${m.contextWindow ? ' · ' + (m.contextWindow >= 1e6 ? (Math.round(m.contextWindow / 1e5) / 10) + 'M' : Math.round(m.contextWindow / 1000) + 'k') : ''}</option>`).join('')}</datalist>`
      : '';
    if (!models.length) {
      html += '<div class="ho-empty sm">No models discovered, hit Re-scan to pull the live list from the endpoint.</div>';
    }
    for (const m of models) {
      const fullId = `${name}/${m.id}`;
      const isDefault = fullId === defaultModel;
      const think = m.reasoning ? ' <span class="badge">think</span>' : '';
      html += `
        <div class="model-row ${isDefault ? 'is-default' : ''}" data-model="${esc(m.id)}">
          <span class="model-id">${esc(m.id)}${think}</span>
          <span class="model-ctx">${m.contextWindow ? (m.contextWindow >= 1e6 ? (Math.round(m.contextWindow / 1e5) / 10) + 'M' : Math.round(m.contextWindow / 1000) + 'k') : ''}</span>
          <span class="model-spacer"></span>
          ${isDefault ? '<span class="badge default">default</span>' : `<button class="ho-btn small" data-act="set-default">Set default</button>`}
          <button class="ho-btn small" data-act="edit-model" title="Edit name, window, reasoning">Edit</button>
          <button class="ho-btn small danger icon-only" data-act="del-model" title="Remove this model" aria-label="Remove this model">${icon('close')}</button>
        </div>
        <div class="model-edit" data-edit-for="${esc(m.id)}" hidden>
          <input class="mcp-in me-name" value="${esc(m.name || m.id)}" placeholder="display name" spellcheck="false">
          <input class="mcp-in me-ctx" value="${m.contextWindow || ''}" placeholder="context window (tokens)" spellcheck="false">
          <input class="mcp-in me-max" value="${m.maxTokens || ''}" placeholder="max output tokens" spellcheck="false">
          <label class="chk"><input type="checkbox" class="me-reason"${m.reasoning ? ' checked' : ''}> reasoning</label>
          <button class="ho-btn small primary" data-act="save-model">Save</button>
          <button class="ho-btn small" data-act="cancel-model">Cancel</button>
        </div>`;
    }
    html += `</div>
        <div class="model-add">
          ${modelList}
          <input class="model-add-id" list="ml-${esc(name)}" placeholder="model id, e.g. gpt-6-sol" spellcheck="false">
          <input class="model-add-name" placeholder="display name (optional)" spellcheck="false">
          <input class="model-add-ctx" placeholder="context window (tokens)" spellcheck="false">
          <label class="chk"><input type="checkbox" class="model-add-reason" checked> reasoning</label>
          <button class="ho-btn small primary" data-act="add-model">Add model</button>
        </div>
        <div class="probe-results" hidden></div>
      </div>`;
  }
  html += '</div>';
  panel.innerHTML = html;

  // ── wiring ──
  $('#pvAddBtn').addEventListener('click', () => { $('#pvForm').hidden = false; $('#pvName').focus(); });
  $('#pvCancel').addEventListener('click', () => { $('#pvForm').hidden = true; });
  const fillProvider = () => {
    const hit = knownProvider[$('#pvName').value.trim()];
    if (!hit) return;
    if (!$('#pvBase').value.trim()) $('#pvBase').value = hit.baseUrl || '';
    if (hit.api) $('#pvApi').value = hit.api;
    if (!$('#pvKey').value.trim() && hit.env) $('#pvKey').value = hit.env;
  };
  $('#pvName').addEventListener('change', fillProvider);
  $('#pvCreate').addEventListener('click', async () => {
    const body = {
      name: $('#pvName').value.trim(),
      baseUrl: $('#pvBase').value.trim(),
      apiKey: $('#pvKey').value.trim(),
      api: $('#pvApi').value,
    };
    const r = await api('/api/providers', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (r.ok) {
      const n = (r.discovered || []).length;
      setNote(n ? `Provider "${body.name}" created - auto-discovered ${n} model(s) from the endpoint`
                : (r.probe_error
                    ? `Provider created, but auto-discovery failed: ${r.probe_error}, use Re-scan once it's reachable`
                    : `Provider "${body.name}" created`));
      $('#pvForm').hidden = true; renderProviders(); refreshSidebar();
    }
    else setNote(r.error || 'Create failed', true);
  });

  panel.querySelectorAll('.prov-card').forEach(card => {
    const prov = card.dataset.prov;

    const pe = card.querySelector('.prov-edit');
    card.querySelector('[data-act="edit-prov"]').addEventListener('click', () => {
      pe.hidden = !pe.hidden;
      if (!pe.hidden) pe.querySelector('.pe-name').focus();
    });
    card.querySelector('[data-act="cancel-prov"]').addEventListener('click', () => { pe.hidden = true; });
    card.querySelector('[data-act="save-prov"]').addEventListener('click', async () => {
      const body = { name: pe.querySelector('.pe-name').value.trim(),
                     baseUrl: pe.querySelector('.pe-base').value.trim() };
      const key = pe.querySelector('.pe-key').value.trim();
      if (key) body.apiKey = key;
      if (!body.name) { setNote('Provider name required', true); return; }
      const r = await api('/api/providers/' + encodeURIComponent(prov),
                          { method: 'PATCH', body: JSON.stringify(body) });
      if (r.ok) { setNote(`Provider saved as "${r.provider}"`); renderProviders(); refreshSidebar(); }
      else setNote(r.error || 'Save failed', true);
    });

    card.querySelector('[data-act="del"]').addEventListener('click', async () => {
      const ok = await window.Tacit.confirm({
        title: `Delete provider "${prov}"?`,
        body: 'The provider and every model registered under it are removed from the registry.',
        okLabel: 'Delete', danger: true,
      });
      if (!ok) return;
      const r = await api('/api/providers/' + encodeURIComponent(prov), { method: 'DELETE' });
      if (r.ok) { setNote(`Provider "${prov}" deleted`); renderProviders(); refreshSidebar(); }
      else setNote(r.error || 'Delete failed', true);
    });

    card.querySelector('[data-act="probe"]').addEventListener('click', async () => {
      const box = card.querySelector('.probe-results');
      box.hidden = false;
      box.innerHTML = '<span class="ho-sub">Probing…</span>';
      const r = await api(`/api/providers/${encodeURIComponent(prov)}/probe`, { method: 'POST' });
      if (!r.ok) { box.innerHTML = `<span class="ho-err">${esc(r.error)}</span>`; return; }
      const fresh = r.new || [];
      const all = r.models || [];
      if (!all.length) { box.innerHTML = '<span class="ho-sub">The endpoint exposes no models, add them manually below.</span>'; return; }
      if (!fresh.length) { box.innerHTML = `<span class="ho-sub">Endpoint reachable, ${all.length} model(s), all already added.</span>`; return; }
      box.innerHTML = `
        <div class="probe-head">Found ${fresh.length} new model(s) on the endpoint:</div>
        <div class="probe-ids">${fresh.map(id => `<label class="chk"><input type="checkbox" class="probe-pick" value="${esc(id)}" checked> ${esc(id)}</label>`).join('')}</div>
        <button class="ho-btn small primary probe-import">Import selected</button>`;
      box.querySelector('.probe-import').addEventListener('click', async () => {
        const ids = [...box.querySelectorAll('.probe-pick')].filter(c => c.checked).map(c => c.value);
        if (!ids.length) { setNote('Nothing selected', true); return; }
        const imp = await post(`/api/providers/${encodeURIComponent(prov)}/import`, { ids });
        if (imp.ok) { setNote(`Imported ${imp.added.length} model(s)`); renderProviders(); refreshSidebar(); }
        else setNote(imp.error || 'Import failed', true);
      });
    });

    card.querySelector('[data-act="add-model"]').addEventListener('click', async () => {
      const id = card.querySelector('.model-add-id').value.trim();
      const name = card.querySelector('.model-add-name').value.trim();
      const reasoning = card.querySelector('.model-add-reason').checked;
      const ctxEl = card.querySelector('.model-add-ctx');
      const contextWindow = ctxEl ? (parseInt(ctxEl.value, 10) || 0) : 0;
      if (!id) { setNote('Model id required', true); return; }
      const r = await post(`/api/providers/${encodeURIComponent(prov)}/models`, { id, name, reasoning, contextWindow });
      if (r.ok) { setNote(`Model "${id}" added to ${prov}`); renderProviders(); refreshSidebar(); }
      else setNote(r.error || 'Add failed', true);
    });

    // Picking a model whose numbers are published fills the form instead of
    // asking the person to remember them a second time.
    const idInput = card.querySelector('.model-add-id');
    const ctxInput = card.querySelector('.model-add-ctx');
    const nameInput = card.querySelector('.model-add-name');
    const reasonBox = card.querySelector('.model-add-reason');
    idInput.addEventListener('change', () => {
      const want = idInput.value.trim().toLowerCase();
      const hit = knownModels.find(m => String(m.id).toLowerCase() === want);
      if (!hit) return;
      if (ctxInput) ctxInput.value = hit.contextWindow || '';
      if (reasonBox) reasonBox.checked = !!hit.reasoning;
      if (nameInput && !nameInput.value.trim()) nameInput.value = hit.name || hit.id;
    });

    card.querySelectorAll('.model-row').forEach(row => {
      const mid = row.dataset.model;
      const setDef = row.querySelector('[data-act="set-default"]');
      if (setDef) setDef.addEventListener('click', async () => {
        const r = await post('/api/default', { model: `${prov}/${mid}` });
        if (r.ok) { setNote(`Default model is now ${r.default}`); renderProviders(); refreshSidebar(); }
        else setNote(r.error || 'Failed', true);
      });
      const me = card.querySelector(`.model-edit[data-edit-for="${CSS.escape(mid)}"]`);
      row.querySelector('[data-act="edit-model"]').addEventListener('click', () => {
        me.hidden = !me.hidden;
        if (!me.hidden) me.querySelector('.me-name').focus();
      });
      me.querySelector('[data-act="cancel-model"]').addEventListener('click', () => { me.hidden = true; });
      me.querySelector('[data-act="save-model"]').addEventListener('click', async () => {
        const body = { name: me.querySelector('.me-name').value.trim(),
                       contextWindow: parseInt(me.querySelector('.me-ctx').value, 10) || 0,
                       maxTokens: parseInt(me.querySelector('.me-max').value, 10) || 0,
                       reasoning: me.querySelector('.me-reason').checked };
        const r = await api(`/api/providers/${encodeURIComponent(prov)}/models/${encodeURIComponent(mid)}`,
                            { method: 'PATCH', body: JSON.stringify(body) });
        if (r.ok) { setNote(`Model "${mid}" updated`); renderProviders(); refreshSidebar(); }
        else setNote(r.error || 'Save failed', true);
      });
      row.querySelector('[data-act="del-model"]').addEventListener('click', async () => {
        const r = await post(`/api/providers/${encodeURIComponent(prov)}/models/remove`, { id: mid });
        if (r.ok) { setNote(`Removed ${prov}/${mid}`); renderProviders(); refreshSidebar(); }
        else setNote(r.error || 'Failed', true);
      });
    });
  });
}

// ═══════════════════════════ SKILLS ═════════════════════════════════
async function renderSkills(container) {
  const panel = container;
  panel.innerHTML = '<div class="ho-loading">Loading skills…</div>';
  const d = await api('/api/skills');

  // Visibility is a selector, not a switch: the two modes are words long and
  // stateful, and a knob only says on and off. The options name the person's
  // decision, not the flag: on demand lists it, hidden keeps it out of every
  // list the agent sees.
  const skillCard = (s) => `
    <div class="card skill-card" data-name="${esc(s.name)}">
      <div class="card-head skill-head">
        <span class="skill-name">${esc(s.name)}</span>
        <span class="badge">${esc(s.kind || 'skill')}</span>
        <select class="ctl-select vis-select" aria-label="Skill visibility">
          <option value="on-demand" title="Listed by name; the agent reads it with the skill tool"
            ${s.hidden ? '' : 'selected'}>Available on demand</option>
          <option value="hidden" title="Never listed; the agent can call it only when you name it"
            ${s.hidden ? 'selected' : ''}>Hidden (name it to use)</option>
        </select>
        <button class="ho-btn small danger skill-del" title="Delete">Delete</button>
      </div>
      <div class="skill-desc">${esc(s.description || s.topic || '')}${s.hidden
        ? '<b> Hidden from the agent\'s list; callable by name only (the person must name it).</b>'
        : ''}</div>
      <details class="skill-body"><summary>content</summary><pre>${esc(s.body || '')}</pre></details>
    </div>`;

  let html = `
    <div class="ho-toolbar">
      <button class="ho-btn primary" id="skAddBtn">
        ${icon('plus')}
        Add user skill
      </button>
      <span class="ho-sub">Skills: <code>${esc(d.user_skills_dir || '')}</code> · Knowledge: <code>${esc(d.knowledge_dir || '')}</code></span>
    </div>
    <div class="ho-form" id="skForm" hidden>
      <div class="ho-form-grid">
        <label>Name <input id="skName" placeholder="my-skill" spellcheck="false"></label>
        <label>Description <input id="skDesc" placeholder="when to use this skill" spellcheck="false"></label>
      </div>
      <label class="block-label">Body (markdown instructions)
        <textarea id="skBody" rows="6" placeholder="# Steps…"></textarea>
      </label>
      <label class="block-label">Hidden (agent cannot see it in any list; reachable only when the person names it)
        <input type="checkbox" id="skHidden">
      </label>
      <div class="ho-form-actions">
        <button class="ho-btn primary" id="skCreate">Create</button>
        <button class="ho-btn" id="skCancel">Cancel</button>
      </div>
    </div>`;

  // One list, not three sections: skills and knowledge differ only by the
  // `kind` badge, and the old split rendered two usually-empty lists as if
  // they were features. Every card is deletable, both kinds live under
  // ~/.tacit, never inside the repo.
  html += `<div class="ho-section">Skills <span class="ho-count">${(d.skills || []).length}</span></div>
    <div class="skill-grid">`;
  html += (d.skills || []).length
    ? d.skills.map(s => skillCard(s)).join('')
    : '<div class="ho-empty sm">No skills yet, add one above.</div>';
  html += '</div>';

  panel.innerHTML = html;

  $('#skAddBtn').addEventListener('click', () => { $('#skForm').hidden = false; $('#skName').focus(); });
  $('#skCancel').addEventListener('click', () => { $('#skForm').hidden = true; });
  $('#skCreate').addEventListener('click', async () => {
    const body = { name: $('#skName').value.trim(), description: $('#skDesc').value.trim(),
                   body: $('#skBody').value, hidden: $('#skHidden')?.checked || false };
    const r = await post('/api/skills/user', body);
    if (r.ok) { setNote(`Skill "${r.name}" created${r.hidden ? ' (hidden)' : ''}`); $('#skForm').hidden = true; renderSkillsAndTools(); }
    else setNote(r.error || 'Create failed', true);
  });
  panel.querySelectorAll('.vis-select').forEach(sel => sel.addEventListener('change', async e => {
    const card = e.target.closest('.skill-card');
    const name = card.dataset.name;
    const toHidden = e.target.value === 'hidden';
    const r = await post('/api/skills/user/' + encodeURIComponent(name) + '/visibility',
                         { hidden: toHidden });
    if (r.ok) { setNote(`Skill "${name}" ${toHidden ? 'hidden from the agent\'s list' : 'available on demand'}`); renderSkillsAndTools(); }
    else { setNote(r.error || 'Change failed', true); renderSkillsAndTools(); }
  }));
  panel.querySelectorAll('.skill-del').forEach(btn => btn.addEventListener('click', async e => {
    const name = e.target.closest('.skill-card').dataset.name;
    const ok = await window.Tacit.confirm({
      title: `Delete skill "${name}"?`,
      body: 'The skill folder under ~/.tacit/skills is removed.',
      okLabel: 'Delete', danger: true,
    });
    if (!ok) return;
    const r = await api('/api/skills/user/' + encodeURIComponent(name), { method: 'DELETE' });
    if (r.ok) { setNote(`Skill "${name}" deleted`); renderSkillsAndTools(); }
    else setNote(r.error || 'Delete failed', true);
  }));
}

// ── language servers ─────────────────────────────────────────────────
// The file is the config, so this section edits the same lines a text editor
// would: it reads the parsed table back from the server (which is what the
// agent will actually use, invalid entries and all) rather than keeping a copy
// of its own. A server that is configured but not switched on is shown as such,
// because "it is there and it does nothing" is the state a person needs to see.
function renderLspSection(ls) {
  if (!ls || !ls.ok) {
    return `<div class="ho-section">Language servers</div>
      <div class="ho-sub sm">Not reachable on this server.</div>`;
  }
  const st = ls.status || {};
  const langs = Object.keys(ls.servers || {});
  const row = (lang) => {
    const s = ls.servers[lang];
    const state = (st.running || []).includes(lang) ? 'running'
      : (st.failed || {})[lang] ? 'failed' : 'idle';
    return `
    <div class="tool-row ${ls.enabled ? '' : 'off'} lsp-row" data-lang="${esc(lang)}">
      <span class="tool-name">${esc(lang)}</span>
      <span class="tool-desc"><code>${esc((s.command || []).join(' '))}</code>
        · ${esc((s.extensions || []).join(', '))}${state === 'failed'
          ? ` <b>${esc((st.failed || {})[lang])}</b>` : ''}</span>
      <span class="badge">${esc(state)}</span>
      <button class="ho-btn small danger lsp-del" title="Remove this server">Remove</button>
    </div>`;
  };
  const pinned = ls.pinned
    ? `<div class="ho-sub sm"><b>Pinned by <code>TACIT_LSP</code>.</b> Unset the variable to change it here.</div>`
    : '';
  return `
    <div class="ho-section">Language servers <span class="ho-count">${langs.length}</span></div>
    <div class="tool-row ${ls.enabled ? '' : 'off'}">
      <span class="tool-name">Ask them about the code</span>
      <span class="tool-desc">Adds <code>lsp_diagnostics</code>, <code>lsp_definition</code>,
        <code>lsp_references</code> and <code>lsp_hover</code> to new agent turns, checks a written
        file against its server, and lets a turn's last answer be corrected by a verdict it has
        already received. Nothing is offered while no server is named below.</span>
      ${(ls.pinned && !ls.enabled) ? '<span class="badge">pinned off</span>'
        : `<button class="tgl ${ls.enabled ? 'on' : ''}" id="lspToggle" role="switch" aria-checked="${!!ls.enabled}"
             title="${ls.enabled ? 'Disable' : 'Enable'}"><span class="tgl-knob"></span></button>`}
    </div>
    ${pinned}
    ${langs.length ? `<div class="tool-list">${langs.map(row).join('')}</div>`
      : '<div class="ho-sub sm">None named. Add one below, or write them into the file directly.</div>'}
    <div class="mcp-add">
      <input class="mcp-in" id="lspLang" placeholder="python" spellcheck="false">
      <input class="mcp-in" id="lspCmd" placeholder="pyright-langserver --stdio" spellcheck="false">
      <input class="mcp-in" id="lspExt" placeholder=".py" spellcheck="false">
      <button class="ho-btn small" id="lspAdd">Add</button>
    </div>
    <div class="ho-sub sm">The command is what this machine can run; Tacit installs nothing.
      Saved to <code>${esc(ls.path || '')}</code>.</div>`;
}

// ═══════════════════════════ TOOLS ══════════════════════════════════
async function renderTools(container) {
  // Permissions, Server and Auto-Updater moved to the General tab (item 6):
  // each setting has one home, and this tab is back to being the tool list.
  const panel = container;
  panel.innerHTML = '<div class="ho-loading">Loading tools…</div>';
  const [d, srv, ls] = await Promise.all([
    api('/api/tools'),
    api('/api/server/status').catch(() => ({ mcp_servers: 0 })),
    api('/api/lsp').catch(() => null),
  ]);
  const mcpLive = !!(srv || {}).mcp_servers;

  const toolRow = t => {
    // The four MCP helpers are gated on a configured server: with none, the
    // toggle would lie (it does nothing the model can see), so the row says
    // so instead of offering a switch.
    const gated = t.name.startsWith('mcp_') && !mcpLive;
    // The archive reader is off by default on its own pref, and the env var
    // can pin it on. A pinned row keeps its state but loses the switch, the
    // same treatment the MCP helpers get: a toggle that cannot take effect
    // is a lie.
    const pinned = t.name === 'session_archive' && !!d.archiveToolPinned;
    const archiveHint = t.name === 'session_archive' && !t.enabled && !pinned
      ? ' <b>Off by default.</b> Turn it on to let the agent read what a compaction folded away.'
      : '';
    return `
    <div class="tool-row ${t.enabled && !gated ? '' : 'off'}" data-name="${esc(t.name)}">
      <span class="tool-name">${esc(t.name)}</span>
      <span class="tool-desc">${esc(t.description || '')}${archiveHint}${gated
        ? ' <b>Hidden from the agent - no MCP server configured.</b> Add one in the MCP tab and this turns on by itself.'
        : ''}${pinned
        ? ' <b>Pinned on by <code>TACIT_ARCHIVE_TOOL</code>.</b> Unset the variable to change it here.'
        : ''}</span>
      ${(gated || pinned)
        ? `<span class="badge">${pinned ? 'pinned' : 'gated'}</span>`
        : `<button class="tgl ${t.enabled ? 'on' : ''}" data-act="toggle" role="switch" aria-checked="${t.enabled}" title="${t.enabled ? 'Disable' : 'Enable'}">
             <span class="tgl-knob"></span>
           </button>`}
    </div>`;
  };

  // Three states, not a toggle, the same shape as Settings > Learning's mode
  // select, because a boolean cannot express "run it but tell me". The mode
  // *vocabulary* comes from the server (config.SHELL_OVERLAP_MODES); the words
  // describing each mode are presentation and stay here.
  const OVERLAP_LABEL = {
    block: 'Block, refuse the command, return the tool call',
    advise: 'Advise, run it, append one line',
    off: 'Off, no interception',
  };
  const ovModes = (d.shellOverlapModes || ['block', 'advise', 'off']);
  const ovCur = d.shellOverlap || 'block';
  // A switch that cannot take effect is a lie, so say so rather than let the
  // person save into an environment override and believe it applied.
  const ovPinned = d.shellOverlapPinned
    ? `<div class="ho-sub sm"><b>Pinned by <code>TACIT_SHELL_OVERLAP</code> to ${esc(ovCur)}.</b> ` +
      `Editing here has no effect while that variable is set.</div>`
    : '';

  panel.innerHTML = `
    <div class="ho-toolbar"><span class="ho-sub">${esc(d.note || '')}</span></div>
    <div class="ho-section">Shell overlap <span class="ho-sub sm">commands that re-implement a tool</span></div>
    <div class="mcp-add">
      <select class="git-select" id="toolOverlap">${ovModes.map(m =>
        `<option value="${esc(m)}"${m === ovCur ? ' selected' : ''}>${esc(OVERLAP_LABEL[m] || m)}</option>`).join('')}</select>
      <button class="ho-btn small" id="toolOverlapSave">Save</button>
    </div>
    <div class="ho-sub sm">When every segment of a shell command duplicates an existing tool, the command is
      refused and the tool call is returned instead. New turns only; a chain, pipe or heredoc
      is left alone.</div>
    ${ovPinned}
    <div class="ho-section">Built-in tools <span class="ho-count">${(d.builtin || []).length}</span></div>
    <div class="tool-list">${(d.builtin || []).map(toolRow).join('')}</div>
    ${renderLspSection(ls)}`;

  panel.querySelectorAll('.tool-row [data-act="toggle"]').forEach(btn => {
    btn.addEventListener('click', async e => {
      const row = e.target.closest('.tool-row');
      const name = row.dataset.name;
      const enable = !btn.classList.contains('on');
      const r = await post('/api/tools/toggle', { name, enabled: enable });
      if (r.ok) {
        btn.classList.toggle('on', enable);
        btn.setAttribute('aria-checked', enable);
        row.classList.toggle('off', !enable);
        setNote(`${name} ${enable ? 'enabled' : 'disabled'} (applies to new agent sessions)`);
      } else setNote(r.error || 'Toggle failed', true);
    });
  });

  const ovSel = panel.querySelector('#toolOverlap');
  const ovBtn = panel.querySelector('#toolOverlapSave');
  if (ovBtn && ovSel) ovBtn.addEventListener('click', async () => {
    ovBtn.disabled = true;
    const r = await post('/api/tools/toggle', { name: 'shellOverlap', mode: ovSel.value });
    ovBtn.disabled = false;
    if (!r.ok) { setNote(r.error || 'could not save the overlap mode', true); return; }
    setNote('shell overlap: ' + r.mode + ' (applies to new agent turns)');
    renderTools(panel);   // re-read, so a pinned override shows up again
  });

  // The language-server controls. Every one of them re-reads the panel, because
  // the table the server parsed is the truth and this window's form is not.
  const lspToggle = panel.querySelector('#lspToggle');
  if (lspToggle) lspToggle.addEventListener('click', async () => {
    const on = !lspToggle.classList.contains('on');
    const r = await post('/api/lsp/enabled', { enabled: on });
    if (!r.ok) { setNote(r.error || 'could not change the setting', true); renderTools(panel); return; }
    setNote(`language servers ${on ? 'on' : 'off'} (new agent turns)`);
    renderTools(panel);
  });

  const saveTable = async (servers, note) => {
    const r = await post('/api/lsp/servers', { servers });
    if (!r.ok) { setNote(r.error || 'could not save the servers', true); return; }
    setNote(note);
    renderTools(panel);
  };

  const lspAdd = panel.querySelector('#lspAdd');
  if (lspAdd) lspAdd.addEventListener('click', async () => {
    const lang = (panel.querySelector('#lspLang').value || '').trim().toLowerCase();
    const cmd = (panel.querySelector('#lspCmd').value || '').trim();
    const ext = (panel.querySelector('#lspExt').value || '').trim();
    if (!lang || !cmd) { setNote('a language and a command are both needed', true); return; }
    const servers = Object.assign({}, (ls && ls.servers) || {});
    servers[lang] = { command: cmd.split(/\s+/), extensions: ext ? ext.split(/[,\s]+/) : [],
                      languageId: lang };
    await saveTable(servers, `language server "${lang}" saved`);
  });

  panel.querySelectorAll('.lsp-del').forEach(btn => btn.addEventListener('click', async e => {
    const lang = e.target.closest('.lsp-row').dataset.lang;
    const ok = await window.Tacit.confirm({
      title: `Remove the ${lang} language server?`,
      body: 'The agent loses its lsp_* tools for those files. The command itself is untouched.',
      okLabel: 'Remove', danger: true,
    });
    if (!ok) return;
    const servers = Object.assign({}, (ls && ls.servers) || {});
    delete servers[lang];
    await saveTable(servers, `language server "${lang}" removed`);
  }));

}

// ── keep the sidebar model dropdown in sync after registry edits ────
function refreshSidebar() {
  if (window.Tacit && window.Tacit.refreshInfo) window.Tacit.refreshInfo();
}

// expose for app.js if needed
window.TacitHarness = { open: openOverlay, close: closeOverlay };
})();
