/*
 * Brain Surgeon: the wire transcript, visible and editable.
 *
 * Everything else in this interface shows the conversation as the person experienced
 * it - their message, the agent's reply, a tool card. That is the wrong view for the
 * question "why did it do that", because what the model answered was a different
 * document: the standing prompt, the project block, a per-step guidance block the
 * harness added for that step only, the memory listing, the raw tool results, and the
 * tool schemas beside it. This panel shows that document, one row per message, and lets
 * it be edited.
 *
 * Two rules shape how an edit is applied, and both exist so the panel cannot lie:
 *
 *   A row that came from the session record is written back to it. That is why an edit
 *   here is visible in the main window and is what the next turn is rebuilt from: the
 *   record is the source of truth, not this view.
 *
 *   A row the harness injects is pinned, not stored. The standing prompt and the
 *   guidance blocks are regenerated every turn from settings, so an edit that only
 *   lived in one request would silently disappear next time. A pin replaces the
 *   generated text; deleting the row mutes that block for the session.
 *
 * New rows are turn-scoped. Adding a message to what the model is about to see is a
 * legitimate thing to want; inventing a transcript row that no turn ever produced is
 * not, and a person who wants it in history can send it as an ordinary message.
 *
 * Language detection is per row rather than per panel, because the transcript genuinely
 * mixes them: markdown in the standing prompt, JSON in a tool's result, XML in a feed a
 * command printed, code in the file the agent is writing. A row is offered a preview that
 * renders what it holds and a textarea that edits it, and a JSON or XML row says plainly
 * whether it parses, since "the AI wrote broken JSON" is exactly the kind of thing this
 * panel exists to catch.
 */
(function () {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  const KIND_LABEL = {
    standing: 'standing prompt', instructions: 'project instructions',
    guidance: 'harness guidance', narration: 'harness narration',
    tasks: 'task list', late: 'wall clock', stored: 'session record',
    injected: 'generated', new: 'added here',
  };
  const PINNABLE = { standing: 1, instructions: 1, guidance: 1, narration: 1, tasks: 1, late: 1 };

  let snapshot = null;      // the review awaiting an answer
  let viewing = null;       // what is on screen (may be an older logged call)
  let mode = 'off';
  let open = false;
  let editing = {};         // row index -> edited text
  let removed = {};         // row index -> true
  let pendingReply = false;

  const toast = (t, e) => window.Tacit && window.Tacit.toast && window.Tacit.toast(t, e);
  const send = (obj) => window.Tacit && window.Tacit.sendMessage && window.Tacit.sendMessage(obj);
  const sid = () => (window.Tacit && window.Tacit.getSid ? window.Tacit.getSid() : '');

  async function api(path, opts) {
    try {
      const r = await fetch(path, Object.assign(
        { headers: { 'Content-Type': 'application/json' } }, opts || {}));
      return await r.json();
    } catch (e) { return { ok: false, error: 'could not reach Tacit' }; }
  }

  function tok(n) {
    n = Math.max(0, Math.round(n || 0));
    if (n < 1000) return String(n);
    if (n < 1e6) return (n / 1000).toFixed(1).replace('.0', '') + 'k';
    return (n / 1e6).toFixed(1).replace('.0', '') + 'm';
  }

  // ── what a row actually holds ───────────────────────────────────────────
  function detect(text, role, kind) {
    const s = String(text == null ? '' : text).trim();
    if (!s) return 'empty';
    if (/^<<[A-Za-z_]/.test(s) || /<\/[A-Za-z][\w:.-]*>/.test(s) && /<[A-Za-z][\w:.-]*[ >]/.test(s)) {
      if (/^\s*<\?xml|^\s*<[A-Za-z][\w:.-]*[\s>]/.test(s)) return 'xml';
    }
    if (kind === 'stored' && role === 'tool') {
      // A tool result is whatever the command printed, so the content decides.
      return detectContent(s);
    }
    return detectContent(s);
  }

  function detectContent(s) {
    const head = s.slice(0, 1);
    if (head === '{' || head === '[') {
      try { JSON.parse(s); return 'json'; } catch (e) { return looksJsonish(s) ? 'json-broken' : 'markdown'; }
    }
    if (head === '<' && /<\/[\w:.-]+>/.test(s)) return 'xml';
    if (/^```\s*[a-z0-9+#-]*\s*$/im.test(s) || /^#{1,6}\s/m.test(s)
        || /^\s*[-*]\s+/m.test(s) || /^\s*\|.*\|\s*$/m.test(s)) return 'markdown';
    if (/^(import |from \S+ import|def |class |fn |func |pub |let |const |var |use |#include|@\w)/m.test(s)
        || /^\s*[{;]\s*$/m.test(s)) return 'code';
    return 'markdown';
  }

  function looksJsonish(s) {
    return /["{}\[\]:,]/.test(s) && (s.startsWith('{') || s.startsWith('['));
  }

  // A broken JSON row is shown as what it is, with the parse error: the point of
  // the panel is to see the truth about the stream, not to hide a failure behind
  // a pretty printer that refuses to run.
  function format(text, lang) {
    if (lang === 'json') {
      try { return JSON.stringify(JSON.parse(text), null, 2); } catch (e) { return text; }
    }
    if (lang === 'xml') {
      return text.replace(/> *\n? *</g, '>\n<').split('\n').map((l, i) => {
        const depth = (l.match(/^ */)[0] || '').length ? 0 : 0;
        return l.trim();
      }).filter((l) => l).join('\n');
    }
    return text;
  }

  function validate(text, lang) {
    if (lang === 'json') {
      const s = String(text || '').trim();
      if (!s) return '';
      try { JSON.parse(s); return 'valid JSON'; } catch (e) { return 'JSON: ' + String(e.message || e).slice(0, 90); }
    }
    if (lang === 'xml') {
      const opens = (String(text || '').match(/<([A-Za-z][\w:.-]*)(\s[^>]*)?>/g) || []).length;
      const closes = (String(text || '').match(/<\/[A-Za-z][\w:.-]*>/g) || []).length;
      const self = (String(text || '').match(/\/>/g) || []).length;
      return (opens - self === closes) ? 'balanced tags' : `unbalanced: ${opens - self} open vs ${closes} close`;
    }
    return '';
  }

  // ── rendering ───────────────────────────────────────────────────────────
  function rowHtml(row, i) {
    const edited = Object.prototype.hasOwnProperty.call(editing, i);
    const text = edited ? editing[i] : row.content;
    const gone = !!removed[i];
    const kind = row.kind || 'stored';
    const lang = detect(text, row.role, kind);
    const note = validate(text, lang);
    const dirty = edited && text !== row.content;
    const chips = [];
    chips.push(`<span class="br-role br-${esc(row.role)}">${esc(row.role)}</span>`);
    chips.push(`<span class="br-kind${PINNABLE[kind] ? ' br-pinnable' : ''}" ` +
      `      title="${kind === 'stored' ? 'this row is in the session record; an edit writes back to it'
        : (kind === 'injected' || kind === 'new') ? 'built for this step only'
        : 'generated by the harness from your settings; editing it pins your text, so the '
          + 'next turn uses it instead of regenerating it'}">` +
      `${esc(KIND_LABEL[kind] || kind)}</span>`);
    if (row.src) chips.push(`<span class="br-kind" title="record row ${esc(row.src)}: an edit writes back to it">${esc(String(row.src).slice(0, 6))}</span>`);
    chips.push(`<span class="br-tok">${tok(row.tokens)} tk</span>`);
    if (lang !== 'markdown' && lang !== 'empty') chips.push(`<span class="br-lang">${esc(lang)}</span>`);
    if (dirty) chips.push('<span class="br-dirty">edited</span>');

    let body = '';
    if (!gone) {
      if (editing[i + ':view'] === 'code' || lang === 'json-broken') {
        body = `<textarea class="br-edit" rows="${Math.min(18, Math.max(3, text.split('\n').length + 1))}"
 data-i="${i}" spellcheck="false">${esc(text)}</textarea>`;
      } else if (editing[i + ':view'] === 'edit') {
        body = `<textarea class="br-edit" rows="${Math.min(18, Math.max(3, text.split('\n').length + 1))}"
 data-i="${i}" spellcheck="false">${esc(text)}</textarea>`;
      } else {
        body = renderBody(text, lang, row);
      }
      if (note) body += `<div class="br-check${note.startsWith('JSON:') || note.startsWith('unbalanced') ? ' br-bad' : ''}">${esc(note)}</div>`;
    }

    const tools = (row.tool_calls || []).length
      ? `<div class="br-calls">${row.tool_calls.map((c) =>
          `<span class="br-call" title="${esc(c.arguments)}">${esc(c.name || c.id)}()</span>`).join('')}</div>` : '';

    return `<div class="br-row${gone ? ' br-gone' : ''}" data-i="${i}">
      <div class="br-bar">${chips.join('')}
        <span class="br-sp"></span>
        <button class="ho-btn tiny" data-br="edit" data-i="${i}">${editing[i + ':view'] === 'edit' ? 'preview' : 'edit'}</button>
        <button class="ho-btn tiny" data-br="del" data-i="${i}">${gone ? 'restore' : 'drop'}</button>
      </div>
      ${tools}
      ${body}
    </div>`;
  }

  function renderBody(text, lang, row) {
    if (!String(text || '').trim()) return '<div class="br-empty">(empty row &mdash; the model sees an empty string here)</div>';
    if (lang === 'json' || lang === 'json-broken' || lang === 'xml' || lang === 'code') {
      return `<pre class="br-code br-${esc(lang)}">${esc(format(text, lang))}</pre>`;
    }
    const md = window.TacitMarkdown && window.TacitMarkdown.md;
    return `<div class="br-md">${md ? md(text) : esc(text)}</div>`;
  }

  function render() {
    const list = $('#brainList');
    if (!list) return;
    const show = viewing || snapshot;
    $('#brainSub').textContent = mode === 'off' ? 'off'
      : mode === 'log' ? 'logging every call' : 'reviewing every call';
    const sub = $('#brainMode');
    if (sub) sub.textContent = mode;

    if (!show || !show.rows) {
      list.innerHTML = '<div class="br-none">Nothing captured yet. In <b>review</b> the turn stops before '
        + 'each model call and waits here; in <b>log</b> it records each call without stopping. Either way '
        + 'this is the exact document the model is sent, including the blocks the harness injects.</div>';
      $('#brainCount').textContent = '';
      $('#brainNote').textContent = snapshot ? 'A review is waiting: the turn is paused until you answer it.' : '';
      return;
    }

    list.innerHTML = show.rows.map((r, i) => rowHtml(r, i)).join('') + toolsBlock(show);
    const total = (show.messages_tokens || 0) + (show.tools_tokens || 0);
    $('#brainCount').textContent = `${show.count} rows · ${tok(total)} tk`
      + (show.budget ? ` of ${tok(show.budget)} budget` : '');
    $('#brainNote').textContent = snapshot
      ? 'Waiting on you: the model has NOT been sent this call yet. Editing a record row rewrites the '
        + 'session; editing a harness block pins it so the next step uses your text.'
      : (mode === 'review' ? 'Showing the last logged call. The next one will pause for you.' : '');
    const foot = document.querySelector('.brain-foot');
    if (foot) foot.classList.toggle('br-live', !!snapshot);
  }

  function toolsBlock(show) {
    const tools = show.tools || [];
    if (!tools.length) return '';
    return `<div class="br-tools"><div class="br-tools-h">Tool schemas in this call · ${tools.length} · ${tok(show.tools_tokens)} tk</div>
      <div class="br-tools-list">${tools.map((t) =>
        `<span class="br-call" title="${tok(t.tokens)} tokens">${esc(t.name)}</span>`).join('')}</div></div>`;
  }

  // ── the one delegated handler on this panel's surface ───────────────────
  function wire() {
    const panel = $('#brainPanel');
    if (!panel || panel.dataset.wired) return;
    panel.dataset.wired = '1';
    panel.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-br]');
      if (!btn) return;
      const i = Number(btn.dataset.i);
      if (btn.dataset.br === 'edit') {
        const key = i + ':view';
        editing[key] = editing[key] === 'edit' ? undefined : 'edit';
        render();
      } else if (btn.dataset.br === 'del') {
        removed[i] = !removed[i];
        render();
      }
    });
    panel.addEventListener('input', (e) => {
      const ta = e.target.closest('.br-edit');
      if (!ta) return;
      editing[Number(ta.dataset.i)] = ta.value;
      render();
      const again = document.querySelector(`.br-edit[data-i="${ta.dataset.i}"]`);
      if (again) { again.focus(); const n = again.value.length; again.setSelectionRange(n, n); }
    });
    $('#brainToggle').addEventListener('click', () => toggle());
    $('#brainClose').addEventListener('click', () => setOpen(false));
    $('#brainMode').addEventListener('click', cycleMode);
    $('#brainReload').addEventListener('click', () => loadLog());
    $('#brainSend').addEventListener('click', () => answer(true));
    $('#brainPass').addEventListener('click', () => answer(false));
  }

  function toggle() { setOpen(!open); }

  function setOpen(on) {
    open = !!on;
    const panel = $('#brainPanel');
    if (panel) panel.classList.toggle('open', open);
    if (open) { render(); if (!viewing) loadLog(); }
  }

  async function cycleMode() {
    const next = mode === 'off' ? 'review' : mode === 'review' ? 'log' : 'off';
    const r = await api('/api/brain/' + encodeURIComponent(sid() || ''),
      { method: 'POST', body: JSON.stringify({ mode: next }) });
    if (!r.ok) { toast(r.error || 'could not set the mode', true); return; }
    mode = r.mode;
    if (mode === 'off') { viewing = null; snapshot = null; }
    toast('Brain Surgeon: ' + mode);
    render();
  }

  async function loadLog() {
    if (!sid()) return;
    const r = await api('/api/brain/' + encodeURIComponent(sid()));
    if (!r || !r.ok) return;
    mode = r.mode || 'off';
    if (!viewing && r.log && r.log.length) viewing = r.log[0];
    render();
  }

  function editedList() {
    const show = snapshot || viewing;
    const rows = ((show && show.rows) || []).filter((r) => !removed[r.i]);
    return rows.map((r) => {
      const text = Object.prototype.hasOwnProperty.call(editing, r.i) ? editing[r.i] : r.content;
      const out = { i: r.i, role: r.role, content: text };
      if (r.tool_call_id) out.tool_call_id = r.tool_call_id;
      return out;
    });
  }

  function answer(applyEdits) {
    if (!snapshot) { toast('Nothing is waiting on a review right now', true); return; }
    if (pendingReply) return;
    const payload = { type: 'brain', call: snapshot.call };
    if (applyEdits) payload.messages = editedList();
    pendingReply = true;
    send(payload);
    // The turn resumes as soon as the worker reads the line; the panel clears its
    // waiting state on the acknowledgement, so a lost socket shows up as the note
    // staying put rather than as a silent no-op.
    setTimeout(() => { pendingReply = false; }, 4000);
    if (!applyEdits) editing = {}; removed = {};
  }

  function handle(m) {
    wire();
    if (m.type === 'brain_review') {
      snapshot = m.snapshot || null;
      viewing = snapshot;
      editing = {}; removed = {};
      pendingReply = false;
      setOpen(true);
      render();
      return;
    }
    if (m.type === 'brain_stored') {
      snapshot = null;
      pendingReply = false;
      editing = {}; removed = {};
      const bits = [];
      if (m.writes) bits.push(m.writes + ' record row' + (m.writes === 1 ? '' : 's'));
      if (m.pins && m.pins.length) bits.push('pinned ' + m.pins.join(', '));
      if (m.muted && m.muted.length) bits.push('muted ' + m.muted.join(', '));
      toast('Applied: ' + (bits.length ? bits.join(' · ') : 'the turn continues'));
      // The main window follows the record, because the record is the source.
      if (window.Tacit && window.Tacit.reloadTranscript) window.Tacit.reloadTranscript(m.messages);
      render();
      return;
    }
    if (m.type === 'brain_state') {
      pendingReply = false;
      if (!m.ok) { toast(m.error || 'the edit did not reach a turn', true); return; }
      if (m.mode) { mode = m.mode; render(); }
    }
  }

  function sessionChanged() {
    snapshot = null; viewing = null; editing = {}; removed = {};
    loadLog();
  }

  function boot() {
    wire();
    loadLog();
  }

  window.TacitBrain = { handle, sessionChanged, open: setOpen, boot };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
