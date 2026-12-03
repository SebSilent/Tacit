/*
 * Brain Surgeon: the session transcript, open like a file.
 *
 * There is no switch to turn this on. The transcript is what the next call is
 * built from, so the panel is a view of the session and nothing else: it reads the
 * record, and saving writes it. Nothing is captured, armed, logged or held - there
 * is no second copy of the conversation for those words to apply to.
 *
 * Two ways to look at the same rows:
 *
 * `plain` is one textarea holding the whole conversation. `[[user m-a]]` opens a
 * message; the marker after the role is the row's identity, and it is what makes a
 * re-typed line land on the message it came from. `[[system #standing]]` is a block
 * the harness generates rather than a stored message, which is why editing it pins
 * the text instead of adding a message to the session.
 *
 * `blocks` is the rows rendered, because a transcript is full of markdown, JSON and
 * code. It is editable too - each block is its own field - since the point of the
 * panel is to change the transcript, not to admire it.
 *
 * While a turn runs, its rows stream onto the end of the list as they arrive. That
 * is not the harness showing off: the user row is in the record the moment the turn
 * starts and the assistant row lands when the step ends, so the panel is showing the
 * session and the turn is showing the same session, in that order, in real time.
 */
(function () {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  const KIND_LABEL = {
    standing: 'standing', instructions: 'project', guidance: 'guidance',
    narration: 'narration', tasks: 'tasks', late: 'clock', stored: 'record',
    injected: 'generated', new: 'new', live: 'in flight',
  };
  const MARK = /^\[\[([a-z]+)(?:\s+([A-Za-z0-9:_#\u2011-]+))?\]\]\s*$/;

  let shown = null;       // the transcript as the session holds it
  let live = [];          // the turn's rows, streamed, not in the record yet
  let running = false;
  let open = false;
  let plain = true;       // the default surface is the one you type into
  let text = '';          // the plain buffer
  let edits = {};         // block-mode edits by row key: {"m-a": "new text"}
  let dirty = false;
  let fetching = false;
  let queued = false;
  let raf = 0;

  const toast = (t, e) => window.Tacit && window.Tacit.toast && window.Tacit.toast(t, e);
  const sid = () => (window.Tacit && window.Tacit.getSid ? window.Tacit.getSid() : '');

  async function api(path, opts) {
    try {
      const r = await fetch(path, Object.assign(
        { headers: { 'Content-Type': 'application/json' } }, opts || {}));
      return await r.json();
    } catch (e) { return { ok: false, error: 'unreachable' }; }
  }

  function tok(n) {
    n = Math.max(0, Math.round(n || 0));
    return n < 1000 ? String(n) : (n / 1000).toFixed(1).replace('.0', '') + 'k';
  }

  // ── the document ────────────────────────────────────────────────────────
  function marker(r) {
    return r.key ? `[[${r.role} ${r.key}]]` : `[[${r.role}]]`;
  }

  function toText(rows) {
    return (rows || []).map((r) => {
      const calls = (r.tool_calls || []).map((c) => `\n  -> ${c.name}(${c.arguments})`).join('');
      const tool = r.tool_call_id ? `\n  <- ${r.tool_call_id}` : '';
      return `${marker(r)} ${KIND_LABEL[r.kind] || r.kind}\n${r.content || ''}${tool}${calls}`;
    }).join('\n\n');
  }

  // Strict on purpose. An unplaced marker means the text no longer describes this
  // transcript, and half-applying that would rewrite rows nobody touched.
  function fromText(body) {
    const out = [];
    let cur = null;
    for (const line of String(body || '').split('\n')) {
      const m = line.match(MARK);
      if (m) { cur = { role: m[1], key: m[2] || null, content: '' }; out.push(cur); continue; }
      if (!cur) {
        if (line.trim()) return { error: 'text before the first [[role]] marker' };
        continue;
      }
      cur.content += (cur.content ? '\n' : '') + line;
    }
    if (!out.length) return { error: 'no [[role]] markers found' };
    return { rows: out.map((r) => ({
      role: r.role, key: r.key, content: r.content.replace(/\n+$/, ''),
    })) };
  }

  // ── the rendered rows ───────────────────────────────────────────────────
  function detect(s) {
    const t = String(s || '').trim();
    if (!t) return 'empty';
    if ((t[0] === '{' || t[0] === '[')) { try { JSON.parse(t); return 'json'; } catch (e) { return 'code'; } }
    if (t[0] === '<' && /<\/[\w:.-]+>/.test(t)) return 'xml';
    return 'md';
  }

  // A field that fits its text: the transcript keeps its shape while you type in it,
  // rather than every row becoming a four-line box the moment it is touched.
  function grow(ta) {
    ta.style.height = 'auto';
    ta.style.height = Math.max(48, ta.scrollHeight) + 'px';
  }

  function renderBody(val) {
    const lang = detect(val);
    if (lang === 'json' || lang === 'xml' || lang === 'code') {
      return `<pre class="br-code br-${lang}">${esc(val)}</pre>`;
    }
    const md = window.TacitMarkdown && window.TacitMarkdown.md;
    return `<div class="br-md">${md ? md(val) : esc(val)}</div>`;
  }

  function rowValue(r, i) {
    const key = r.key || ('#' + i);
    if (Object.prototype.hasOwnProperty.call(edits, key)) return edits[key];
    return r.content || '';
  }

  function block(r, i, editable) {
    const key = r.key || ('#' + i);
    const val = rowValue(r, i);
    const lang = detect(val);
    const chips = [`<span class="br-role br-${esc(r.role)}">${esc(r.role)}</span>`,
      `<span class="br-kind${r.key && r.key[0] === '#' ? ' br-pinnable' : ''}">${esc(KIND_LABEL[r.kind] || r.kind)}</span>`,
      `<span class="br-tok">${tok(val.length / 4)} tk</span>`];
    const body = renderBody(val);
    const calls = (r.tool_calls || []).length
      ? `<div class="br-calls">${r.tool_calls.map((c) =>
        `<span class="br-call">${esc(c.name)}()</span>`).join('')}</div>` : '';
    if (!editable) {
      // A row that is still arriving has no record row to write to yet: it lands
      // when the step ends. Showing a field for it would promise a save that the
      // session would then receive twice.
      return `<div class="br-row br-live-row" data-key="${esc(key)}">
        <div class="br-bar">${chips.join('')}</div>${calls}${body}</div>`;
    }
    // One body, two faces: the rendering to read, the field to type in, the same box.
    // Clicking the block edits it where it stands; leaving it renders what was typed.
    return `<div class="br-row" data-key="${esc(key)}" data-lang="${esc(lang)}">
      <div class="br-bar">${chips.join('')}</div>${calls}
      <div class="br-view" data-edit="${esc(key)}" title="click to edit">${body}</div>
      <textarea class="br-edit" spellcheck="false" data-k="${esc(key)}">${esc(val)}</textarea>
    </div>`;
  }

  function tail() {
    return live.map((r, i) => block(Object.assign({ kind: 'live', key: null }, r), i, false)).join('');
  }

  function rows() {
    return ((shown || {}).rows || []).map((r, i) => Object.assign({ i: i }, r));
  }

  // A repaint must not steal the caret. While a turn streams, ticks arrive many times
  // a second, and rebuilding the list would destroy the field being typed in - so
  // when a field has focus the rows are left alone and only the tail moves.
  function typing() {
    const el = document.activeElement;
    return !!el && !!el.closest && !!el.closest('#brainList')
      && (el.classList.contains('br-edit') || el.classList.contains('br-doc'));
  }

  function renderTail(all) {
    const list = $('#brainList');
    if (!list) return;
    const old = list.querySelector('.br-tail');
    const html = live.length ? `<div class="br-tail">${tail()}</div>` : '';
    if (old) { old.outerHTML = html; } else if (html) { list.insertAdjacentHTML('beforeend', html); }
    $('#brainCount').textContent = (all.length || live.length)
      ? `${all.length + live.length} \u00b7 ${tok((shown || {}).messages_tokens || 0)} tk`
      : '';
  }

  function render() {
    const list = $('#brainList');
    if (!list) return;
    const all = rows();
    if (typing() && list.children.length) { renderTail(all); return; }
    $('#brainSub').textContent = running ? 'live' : 'idle';
    $('#brainCount').textContent = (all.length || live.length)
      ? `${all.length + live.length} \u00b7 ${tok((shown || {}).messages_tokens || 0)} tk`
      : '';
    const note = $('#brainNote');
    if (note) note.textContent = dirty ? 'unsaved' : (running ? 'streaming' : '');
    const vb = $('#brainView'); if (vb) vb.textContent = plain ? 'blocks' : 'plain';
    if (!all.length && !live.length) { list.innerHTML = ''; return; }
    if (plain) {
      const doc = dirty ? text : toText(all);
      // The in-flight rows sit under the document, not in it: they have no record row
      // until the step ends, and a textarea cannot tell you which half you may change.
      list.innerHTML = `<textarea class="br-doc" spellcheck="false" placeholder="[[user]]">${esc(doc)}</textarea>`
        + (live.length ? `<div class="br-tail">${tail()}</div>` : '');
      const ta = list.querySelector('.br-doc');
      ta.addEventListener('input', () => { text = ta.value; dirty = true; if (note) note.textContent = 'unsaved'; });
    } else {
      list.innerHTML = all.map((r, i) => block(r, i, true)).join('')
        + (live.length ? `<div class="br-tail">${tail()}</div>` : '');
      list.querySelectorAll('.br-view').forEach((v) => {
        v.addEventListener('click', () => {
          // Dragging to select text is reading, not editing: a click that ended in a
          // selection must not turn the block into a field under the caret.
          const sel = window.getSelection && window.getSelection();
          if (sel && String(sel).length) return;
          const row = v.closest('.br-row');
          const ta = row.querySelector('.br-edit');
          if (!ta) return;
          row.classList.add('editing');
          grow(ta);
          ta.focus();
          ta.setSelectionRange(ta.value.length, ta.value.length);
        });
      });
      list.querySelectorAll('.br-edit').forEach((ta) => {
        ta.addEventListener('input', () => {
          edits[ta.dataset.k] = ta.value;
          dirty = true;
          grow(ta);
          if (note) note.textContent = 'unsaved';
        });
        // Leaving the field renders the edit back into the block, so the row you
        // changed reads like the rows around it instead of staying a raw box.
        ta.addEventListener('blur', () => {
          const row = ta.closest('.br-row');
          const view = row.querySelector('.br-view');
          row.classList.remove('editing');
          if (view) view.innerHTML = renderBody(ta.value);
        });
      });
    }
  }

  // ── server ──────────────────────────────────────────────────────────────
  async function refresh(keep) {
    const id = sid();
    if (!id) return;
    if (fetching) { queued = true; return; }
    fetching = true;
    try {
      const r = await api('/api/brain/' + encodeURIComponent(id));
      if (!r || !r.ok) return;
      shown = r.view || null;
      running = !!r.running;
      if (!keep || !dirty) { text = toText(rows()); dirty = false; edits = {}; }
      render();
    } finally {
      fetching = false;
      if (queued) { queued = false; refresh(true); }
    }
  }

  // The turn streams into the panel through app.js, which is the only thing
  // holding the deltas. Throttled to a frame: a fast model streams hundreds of
  // chunks, and re-laying out a document per chunk would make the panel the reason
  // the browser feels slow.
  function tick() {
    if (!open) return;
    // The first streamed event of a turn means the record grew as well: the message
    // just sent is a row by then. So the start of a turn is a reload, and everything
    // after it is only the tail moving.
    if (!running) refresh(true);
    const got = (window.Tacit && window.Tacit.liveRows) ? window.Tacit.liveRows() : [];
    if (JSON.stringify(got) === JSON.stringify(live)) return;
    live = got;
    if (raf) return;
    raf = requestAnimationFrame(() => { raf = 0; render(); });
  }

  function collect() {
    if (plain) return fromText(text);
    const out = [];
    ((shown || {}).rows || []).forEach((r, i) => {
      const key = r.key || ('#' + i);
      const content = Object.prototype.hasOwnProperty.call(edits, key) ? edits[key] : r.content;
      out.push({ role: r.role, key: r.key || null, content: content || '' });
    });
    return { rows: out };
  }

  async function save() {
    const parsed = collect();
    if (parsed.error) { toast('Not saved: ' + parsed.error, true); return; }
    const id = sid();
    if (!id) return;
    const r = await api('/api/brain/' + encodeURIComponent(id), {
      method: 'PUT',
      body: JSON.stringify({ messages: parsed.rows, stamp: (shown || {}).stamp }),
    });
    if (!r.ok) { toast(r.error || 'not saved', true); if (r.stamp) refresh(false); return; }
    const bits = [];
    if (r.writes) bits.push(`${r.writes} changed`);
    if (r.pins && r.pins.length) bits.push('pinned ' + r.pins.join(','));
    if (r.muted && r.muted.length) bits.push('muted ' + r.muted.join(','));
    if (!bits.length) bits.push('no change');
    if (r.live) bits.push('in flight');
    toast('Session: ' + bits.join(' · '));
    edits = {};
    dirty = false;
    refresh(false);
    // app.js follows the same write on the session bus, so this window redraws the
    // way every other window does: no local patch, no private path.
  }

  // Switching how it reads must not lose what was typed. Both surfaces hold the same
  // rows, so the edits travel with them: text into the per-row map, the map back
  // into the text.
  function toggleView() {
    if (plain) {
      const parsed = fromText(text);
      edits = {};
      if (!parsed.error) {
        parsed.rows.forEach((r) => { if (r.key) edits[r.key] = r.content; });
      }
    } else {
      const base = rows().map((r, i) => {
        const key = r.key || ('#' + i);
        return Object.assign({}, r, {
          content: Object.prototype.hasOwnProperty.call(edits, key) ? edits[key] : r.content,
        });
      });
      text = toText(base);
      edits = {};
    }
    plain = !plain;
    render();
  }

  async function clearEdits() {
    edits = {};
    dirty = false;
    await refresh(false);
    toast('reloaded');
  }

  function setOpen(on) {
    open = !!on;
    const panel = $('#brainPanel');
    if (panel) panel.classList.toggle('open', open);
    if (open) refresh(false);
  }

  function wire() {
    const panel = $('#brainPanel');
    if (!panel || panel.dataset.wired) return;
    panel.dataset.wired = '1';
    $('#brainToggle').addEventListener('click', () => setOpen(!open));
    $('#brainClose').addEventListener('click', () => setOpen(false));
    $('#brainView').addEventListener('click', toggleView);
    $('#brainSave').addEventListener('click', save);
    $('#brainRevert').addEventListener('click', clearEdits);
  }

  function boot() { wire(); refresh(false); }
  function sessionChanged() {
    shown = null; live = []; edits = {}; dirty = false; text = '';
    if (open) refresh(false);
  }
  function turnEnded() { live = []; if (open) refresh(true); }

  window.TacitBrain = { boot, tick, turnEnded, sessionChanged, open: setOpen, refresh };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
