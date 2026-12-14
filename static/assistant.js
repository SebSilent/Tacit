/* The Assistant: a per-session side conversation.
 *
 * It reads the session and helps the person direct it. The main agent never
 * sees it. Everything travels over the socket app.js already owns, so this
 * panel adds no second connection.
 */
(function () {
  'use strict';

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  let sid = '';
  let messages = [];
  let settings = null;
  let preview = null;
  let models = [];
  let thinkingLevels = [];
  let thinkingInfo = {};
  let sessionModel = '';
  let sessionThinking = 'medium';
  let streaming = null;      // { el, text, raf }
  // The assistant's tool calls for the turn in progress. Kept as data and not only
  // as DOM, because the thread re-renders from `messages` on every save and a card
  // that lived only in the DOM would vanish the moment the answer was stored.
  let turnTools = [];
  let busy = false;
  // The run state is the server's, never typed here: it survives a reload, a
  // second tab and a browser that closed mid-run. A budget shown from a local
  // guess would be a lie the moment the harness spent a cycle elsewhere.
  let goal = '';
  let autonomy = { enabled: false, cycles: 0, max_cycles: 20,
                   work_seconds: 0, max_hours: 5, reason: '' };

  async function api(path, opts) {
    const r = await fetch(path, Object.assign({ headers: { 'Content-Type': 'application/json' } }, opts));
    try { return await r.json(); } catch (e) { return { ok: false, error: 'bad response' }; }
  }
  const post = (p, body) => api(p, { method: 'POST', body: JSON.stringify(body || {}) });
  const send = (obj) => window.Tacit && window.Tacit.sendMessage && window.Tacit.sendMessage(obj);

  function toast(text, isErr) {
    if (window.Tacit && window.Tacit.toast) window.Tacit.toast(text, isErr);
  }

  // ── markdown ───────────────────────────────────────────────────────────
  // The assistant answers in markdown, rendered by the same renderer the main
  // chat uses (shared over window.Tacit.md), so a drafted prompt arrives as a
  // fenced code block with a one-click copy button. If that bridge is missing
  // (an older cached app.js) the fallback is plain escaped text, never
  // nothing and never raw HTML.
  function renderMd(text) {
    if (window.Tacit && typeof window.Tacit.md === 'function') {
      try { return window.Tacit.md(text); } catch (e) { return esc(text); }
    }
    // The `md` class sets white-space: normal, so a plain-text fallback has to
    // carry its own line breaks or a no-bridge reply reads as one long line.
    return esc(text).replace(/\n/g, '<br>');
  }

  // Copy buttons arrive inside rendered markdown, so one delegated handler per
  // container covers every block, streamed or re-rendered.
  function bindCopy(box) {
    if (!box || box._copyBound) return;
    box._copyBound = true;
    box.addEventListener('click', (e) => {
      const btn = e.target.closest('.copy-btn');
      if (!btn) return;
      const block = btn.closest('.code-block');
      if (!block) return;
      const code = block.querySelector('code').textContent;
      navigator.clipboard.writeText(code).then(() => {
        btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = 'Copy'; }, 1500);
      });
    });
  }

  // ── rendering ──────────────────────────────────────────────────────────
  function asToolsHtml() {
    if (!turnTools.length) return '';
    return '<div class="as-tools">' + turnTools.map(t => `
      <div class="tool-card${t.open ? ' open' : ''}${t.err ? ' err' : ''}">
        <div class="tool-head">
          <span class="tool-badge">${esc(t.name)}</span>
          <span class="tool-args">${esc(t.args)}</span>
        </div>
        <div class="tool-body"><pre>${esc(
          t.result == null ? (t.running ? 'running\u2026' : '') : t.result)}</pre></div>
      </div>`).join('') + '</div>';
  }

  // One delegated toggle for the whole list, bound once: the thread re-renders on
  // every save, so a listener per card would have to be re-attached each time.
  function bindToolToggles(box) {
    if (!box || box._toolsBound) return;
    box._toolsBound = true;
    box.addEventListener('click', e => {
      const head = e.target.closest('.as-tools .tool-head');
      if (!head) return;
      const card = head.closest('.tool-card');
      const i = Array.prototype.indexOf.call(
        box.querySelectorAll('.as-tools .tool-card'), card);
      if (turnTools[i]) turnTools[i].open = !turnTools[i].open;
      card.classList.toggle('open');
    });
  }

  function renderMessages() {
    const box = $('#asMessages');
    if (!box) return;
    // Tools belong to the answer that follows the last prompt. When the thread ends
    // on a user message there is no answer to attach them to yet, so a new turn
    // starts clean without anything having to know when a turn begins.
    if (messages.length && messages[messages.length - 1].role === 'user') turnTools = [];
    if (!messages.length) {
      box.innerHTML = '<div class="as-empty">Ask about this session. Draft a prompt, think an ' +
        'approach through, or ask what the agent just did.<br><br>' +
        '<span class="as-note">The agent cannot see this conversation.</span></div>';
      return;
    }
    // Your own prompts stay plain text; the assistant's answers render as
    // markdown. The `md` class switches pre-wrap off, which plain text needs
    // and rendered HTML must not have.
    box.innerHTML = messages.map((m, i) => {
      const mine = m.role === 'user';
      const text = m.content || '';
      // Only an answer that actually offers a prompt can be handed over. A
      // button that sends prose the agent will misread as an instruction is
      // worse than no button, so it appears on fenced blocks and nowhere else.
      const offers = /```[\s\S]*?\S[\s\S]*?```/.test(text);
      const acts = mine ? '' : `
        <div class="as-acts">
          ${offers ? `<button class="ho-btn small" data-send="${i}" title="Hand this prompt to the agent now">Send to agent</button>` : ''}
          <button class="ho-btn small" data-del="${i}" title="Remove this message from the assistant's memory">delete</button>
        </div>`;
      const tools = (!mine && i === messages.length - 1) ? asToolsHtml() : '';
      return `
      <div class="as-msg ${mine ? 'me' : 'them'}">
        ${tools}<div class="as-body${mine ? '' : ' md'}">${
          mine ? esc(text) : renderMd(text)}</div>${acts}
      </div>`;
    }).join('');
    bindCopy(box);
    bindActions(box);
    bindToolToggles(box);
    box.scrollTop = box.scrollHeight;
  }

  // One delegated handler, like the copy buttons: the thread re-renders on
  // every save and a listener per row would either leak or have to be
  // re-attached each time.
  function bindActions(box) {
    if (!box || box._actsBound) return;
    box._actsBound = true;
    box.addEventListener('click', (e) => {
      const del = e.target.closest('[data-del]');
      if (del) { send({ type: 'assistant_delete', index: +del.dataset.del }); return; }
      const sendBtn = e.target.closest('[data-send]');
      if (sendBtn) {
        // The index travels, not the text: the server pulls the fenced block
        // out of the stored message, so what the agent gets is exactly what is
        // on disk rather than what this render happened to show.
        send({ type: 'assistant_send', index: +sendBtn.dataset.send });
      }
    });
  }

  function renderContext() {
    const box = $('#asContext');
    if (!box || !preview) return;
    const t = preview.tokens;
    box.innerHTML = `
      <div class="as-cost">
        <span class="as-cost-num">${esc(preview.display)}</span>
        <span class="as-cost-label">tokens of session context</span>
      </div>
      <div class="as-break">
        <span>you ${t.session}</span><span>instructions ${t.persona}</span>
        <span>history ${t.history}</span><span>tools ${t.tools}</span>
      </div>`;
  }

  function renderControls() {
    const box = $('#asControls');
    if (!box || !settings) return;
    const chk = (key, label, hint) => `
      <label class="chk as-chk" title="${esc(hint || '')}">
        <input type="checkbox" data-set="${key}" ${settings[key] ? 'checked' : ''}> ${esc(label)}
      </label>`;

    // Same three pickers as the main bar: provider, model, thinking. They open
    // on whatever the session is already using, and only differ once you change
    // them.
    const ref = settings.model || sessionModel || '';
    const providers = [];
    models.forEach((m) => { if (!providers.includes(m.provider)) providers.push(m.provider); });
    const inSession = models.find((m) => m.id === ref) || null;
    const provider = (inSession && inSession.provider) || providers[0] || '';
    const providerModels = models.filter((m) => m.provider === provider);
    const modelId = (inSession && inSession.id) || (providerModels[0] || {}).id || '';
    const thinking = settings.thinking || sessionThinking || 'medium';
    const opt = (v, label, on) =>
      `<option value="${esc(v)}"${on ? ' selected' : ''}>${esc(label)}</option>`;

    box.innerHTML = `
      <div class="as-group">What it can read</div>
      <div class="as-row">
        ${chk('include_user', 'Your prompts')}
        ${chk('include_assistant', 'Agent replies')}
        ${chk('include_meta', 'Session info')}
        ${chk('include_tools', 'Tool calls', 'A one-line digest of the tools behind each answer. Off by default: it is the expensive part of the transcript.')}
        ${chk('tools', 'Read-only tools', 'Lets the assistant read files. Off by default: schemas are expensive.')}
      </div>
      <label class="chk as-turns">Last <input type="number" min="1" max="200" value="${settings.turns}" data-set="turns"> turns</label>
      <div class="as-group">Run budget</div>
      <label class="chk as-turns">Stop after <input type="number" min="1" max="200" value="${autonomy.max_cycles || 0}" data-aut="max_cycles"> turns, or <input type="number" min="0" max="24" step="0.5" value="${autonomy.max_hours || 0}" data-aut="max_hours"> hours (0 means no cap)</label>
      <div class="as-group">Provider · Model · Thinking</div>
      <div class="as-row as-pickers">
        <select class="ctl-select as-sel" data-set="provider">
          ${providers.map((p) => opt(p, p, p === provider)).join('')}
        </select>
        <select class="ctl-select as-sel" data-set="model">
          ${providerModels.map((m) => opt(m.id, m.name || m.id, m.id === modelId)).join('')}
        </select>
        <select class="ctl-select as-sel" data-set="thinking">
          ${thinkingLevels.map((l) => opt(l, l, l === thinking)).join('')}
        </select>
      </div>`;

    box.querySelectorAll('[data-set]').forEach((el) => {
      el.addEventListener('change', () => {
        const key = el.dataset.set;
        if (key === 'provider') {
          const first = models.find((m) => m.provider === el.value);
          if (first) save({ model: first.id });
          return;
        }
        if (key === 'turns') { save({ turns: parseInt(el.value, 10) || 1 }); return; }
        // A checkbox's .value is "on" whether it is ticked or not, so sending it
        // made every switch sticky: bool("on") is True, and there was no way to
        // turn anything back off.
        if (el.type === 'checkbox') { save({ [key]: el.checked }); return; }
        save({ [key]: el.value });
      });
    });
    // The two run caps live on the autonomy record, not the settings record, so
    // they go to a different endpoint. `enabled` rides along as whatever it
    // already is: changing a cap must not silently start or stop a run.
    box.querySelectorAll('[data-aut]').forEach((el) => {
      el.addEventListener('change', () => {
        const patch = { enabled: !!autonomy.enabled };
        patch[el.dataset.aut] = parseFloat(el.value) || 0;
        send(Object.assign({ type: 'assistant_autonomy' }, patch));
      });
    });
  }

  // ── the run: Goal, switch, budget ────────────────────────────────────────
  function renderRun() {
    const box = $('#asGoal');
    // Never overwrite what the person is typing: the server echoes the Goal back
    // after the write, and clobbering a focused textarea mid-sentence is how a
    // control stops feeling like yours.
    if (box && document.activeElement !== box) box.value = goal || '';
    const sw = $('#asAuto');
    if (sw) {
      sw.checked = !!autonomy.enabled;
      // A switch that can be thrown but does nothing is worse than one that is
      // missing: with no Goal the server refuses the enable, so say so on the
      // control rather than letting the click fail.
      sw.disabled = !autonomy.enabled && !(goal || '').trim();
      sw.title = sw.disabled
        ? 'set a Goal first, the run needs something to work toward'
        : 'let the assistant drive this session until the budget runs out';
    }
    const el = $('#asBudget');
    if (!el) return;
    const cyc = `${autonomy.cycles || 0}/${autonomy.max_cycles || 0} turns`;
    const mins = Math.round((autonomy.work_seconds || 0) / 60);
    const cap = Math.round((autonomy.max_hours || 0) * 60);
    const time = `${mins}/${cap} min`;
    // Enabling zeroes the reason, so a live run with one set is not "running"
    //, it is a chain that tried to continue and could not, which is the single
    // most important thing this line can say.
    el.textContent = autonomy.enabled
      ? (autonomy.reason ? `waiting · ${cyc} · ${time}` : `running · ${cyc} · ${time}`)
      : (autonomy.reason ? `stopped - ${autonomy.reason}` : `ready · ${cyc} · ${time}`);
    el.classList.toggle('on', !!autonomy.enabled);
  }

  function renderAll() {
    renderControls();
    renderContext();
    renderRun();
    renderMessages();
  }

  // ── data ───────────────────────────────────────────────────────────────
  async function load() {
    // The panel can be opened before app.js has told us which session is
    // active, so fall back to asking directly rather than rendering nothing.
    if (!sid && window.Tacit && window.Tacit.getSid) sid = window.Tacit.getSid() || '';
    if (!sid) return;
    const d = await api('/api/assistant/' + encodeURIComponent(sid));
    if (!d.ok) {
      messages = [];
      renderMessages();
      return;
    }
    messages = d.messages || [];
    settings = d.settings || settings;
    preview = d.preview || preview;
    if (d.autonomy) autonomy = d.autonomy;
    if (d.goal !== undefined) goal = d.goal || '';
    models = d.models || [];
    thinkingLevels = d.thinking_levels || [];
    thinkingInfo = d.thinking_info || {};
    sessionModel = d.session_model || '';
    sessionThinking = d.session_thinking || 'medium';
    renderAll();
    pollThinking();
  }

  // The ladder arrives late when the server-side probe is still running: this
  // endpoint reports what is already known and spawns nothing itself. A panel
  // opened during the probe used to keep the picker at "model default" until it
  // was closed and reopened. Poll briefly for the measured ladder; a model that
  // genuinely has no rungs (known, bare list) stops at once, and the cap keeps a
  // dead endpoint from being polled forever.
  let thinkingPolls = 0;
  function pollThinking() {
    if (thinkingLevels.length > 1) { thinkingPolls = 0; return; }
    if (thinkingInfo.known !== false || thinkingPolls >= 6) return;
    const ref = (settings && settings.model) || sessionModel || '';
    if (!ref) return;
    thinkingPolls++;
    setTimeout(async () => {
      // The panel may have moved to another session or model while this poll
      // waited; applying the old model's ladder now would show the wrong rungs.
      const nowRef = (settings && settings.model) || sessionModel || '';
      if (nowRef !== ref) { thinkingPolls = 0; return; }
      const d = await api('/api/harness/thinking?ensure=1&ref=' + encodeURIComponent(ref));
      if (d.thinking_levels && d.thinking_levels.length > thinkingLevels.length) {
        thinkingLevels = d.thinking_levels;
        thinkingInfo = d.thinking_info || thinkingInfo;
        thinkingPolls = 0;
        renderControls();
      } else {
        thinkingInfo = d.thinking_info || thinkingInfo;
        pollThinking();
      }
    }, 4000);
  }

  async function save(patch) {
    if (!sid) return;
    const d = await post('/api/assistant/' + encodeURIComponent(sid) + '/settings', patch);
    if (!d.ok) { toast(d.error || 'could not save that', true); return; }
    settings = d.settings;
    preview = d.preview;
    renderControls();
    renderContext();
  }

  function sessionChanged(next) {
    if (next === sid) return;
    sid = next || '';
    messages = [];
    streaming = null;
    busy = false;
    setBusy(false);
    if ($('#asMessages')) $('#asMessages').innerHTML = '';
    load();
  }

  function setBusy(on) {
    const btn = $('#asSend');
    if (btn) btn.disabled = !!on;
    const box = $('#asPanel');
    if (box) box.classList.toggle('busy', !!on);
  }

  // A stream that ends must flush its last frame: the rAF throttle can
  // otherwise drop the tail between the final delta and the done event.
  function finishStream() {
    if (!streaming) return;
    if (streaming.raf) { cancelAnimationFrame(streaming.raf); streaming.raf = 0; }
    if (streaming.el) streaming.el.innerHTML = renderMd(streaming.text || '');
  }

  // ── the socket's assistant_* events ────────────────────────────────────
  function handle(m) {
    if (m.sid && sid && m.sid !== sid) return;   // a different session's stream
    switch (m.type) {
      case 'assistant_text': {
        if (!streaming) {
          streaming = { text: '', raf: 0 };
          const box = $('#asMessages');
          if (box) {
            const empty = box.querySelector('.as-empty');
            if (empty) empty.remove();
            const el = document.createElement('div');
            el.className = 'as-msg them';
            el.innerHTML = '<div class="as-body md"></div>';
            box.appendChild(el);
            box.scrollTop = box.scrollHeight;
          }
        }
        streaming.text += m.delta || '';
        if (streaming.el === undefined) {
          const box = $('#asMessages');
          streaming.el = box ? box.querySelector('.as-msg.them:last-child .as-body') : null;
        }
        if (streaming.el) {
          // Markdown re-renders at most once per frame, the way the main chat
          // throttles its own stream; the raw text rides on the element so a
          // pending frame never loses a delta.
          streaming.el._raw = streaming.text;
          if (!streaming.raf) {
            streaming.raf = requestAnimationFrame(() => {
              streaming.raf = 0;
              if (streaming && streaming.el) {
                streaming.el.innerHTML = renderMd(streaming.el._raw || '');
                const box = $('#asMessages');
                if (box) box.scrollTop = box.scrollHeight;
              }
            });
          }
        }
        break;
      }
      case 'assistant_tool_start': {
        // A tool call can arrive before any text, so the answer's message element
        // cannot wait for the first delta to exist.
        const box = $('#asMessages');
        if (box) {
          const empty = box.querySelector('.as-empty');
          if (empty) empty.remove();
          let el = box.querySelector('.as-msg.them:last-child');
          if (!el) {
            el = document.createElement('div');
            el.className = 'as-msg them';
            el.innerHTML = '<div class="as-body md"></div>';
            box.appendChild(el);
          }
          let wrap = el.querySelector('.as-tools');
          if (!wrap) {
            wrap = document.createElement('div');
            wrap.className = 'as-tools';
            el.insertBefore(wrap, el.firstChild);
          }
          const a = m.args || {};
          const rec = {
            id: m.id || null,
            name: m.name || 'tool',
            args: String(a.path || a.file_path || a.pattern ||
                         (Object.keys(a).length ? JSON.stringify(a) : '')).slice(0, 120),
            result: null, running: true, open: false,
          };
          turnTools.push(rec);
          const card = document.createElement('div');
          card.className = 'tool-card';
          card.innerHTML = '<div class="tool-head"><span class="tool-badge"></span>' +
            '<span class="tool-args"></span></div>' +
            '<div class="tool-body"><pre></pre></div>';
          card.querySelector('.tool-badge').textContent = rec.name;
          card.querySelector('.tool-args').textContent = rec.args;
          card.querySelector('.tool-body pre').textContent = 'running\u2026';
          wrap.appendChild(card);
          bindToolToggles(box);
          box.scrollTop = box.scrollHeight;
        }
        break;
      }
      case 'assistant_tool_end': {
        const rec = turnTools.filter(t => t.running && (!m.id || t.id === m.id)).shift() ||
                    turnTools[turnTools.length - 1];
        if (rec) {
          rec.result = m.result || (m.is_error ? 'error' : 'done');
          rec.running = false;
          // Recorded on the data, not only on the node: the thread re-renders from
          // `turnTools` on every save, and a class added straight to the DOM would
          // not survive it.
          rec.err = !!m.is_error;
        }
        const box = $('#asMessages');
        const cards = box ? box.querySelectorAll('.as-tools .tool-card') : [];
        const i = rec ? turnTools.indexOf(rec) : -1;
        if (cards[i]) {
          cards[i].querySelector('.tool-body pre').textContent = rec.result;
          if (m.is_error) cards[i].classList.add('err');
        }
        break;
      }
      case 'assistant_notify':
        // The reply's own warnings: it spent its rounds and was asked to close
        // without tools. Worth a line, because the alternative is a pane that
        // looks like it simply stopped talking.
        if (m.level === 'warn') toast(m.message || '', true);
        break;
      case 'assistant_error':
        finishStream();
        toast('Assistant: ' + (m.message || 'failed'), true);
        busy = false; setBusy(false); streaming = null;
        break;
      case 'assistant_saved':
        finishStream();
        busy = false; setBusy(false); streaming = null;
        if (m.preview) preview = m.preview;
        load();
        break;
      case 'assistant_cleared':
        messages = [];
        if (m.preview) preview = m.preview;
        renderMessages(); renderContext();
        break;
      case 'assistant_settings':
        settings = m.settings; preview = m.preview;
        renderAll();
        break;
      case 'assistant_done':
        finishStream();
        streaming = null;
        break;
      case 'assistant_goal':
        goal = m.goal || '';
        if (m.autonomy) autonomy = m.autonomy;
        renderRun();
        break;
      case 'assistant_autonomy':
        autonomy = m.autonomy || autonomy;
        renderRun();
        // The enable can be refused (no Goal, a session that vanished) and
        // the switch has already snapped back to what the server says. Say why,
        // or the click looks like it was ignored.
        if (autonomy.ok === false) toast(autonomy.error || 'could not start the run', true);
        break;
      case 'assistant_state':
        messages = m.messages || [];
        settings = m.settings || settings;
        preview = m.preview || preview;
        if (m.autonomy) autonomy = m.autonomy;
        if (m.goal !== undefined) goal = m.goal || '';
        renderAll();
        break;
      default:
        break;
    }
  }

  // ── wiring ─────────────────────────────────────────────────────────────
  function submit() {
    const box = $('#asInput');
    if (!box) return;
    const text = box.value.trim();
    if (!text || busy || !sid) return;
    messages.push({ role: 'user', content: text });
    renderMessages();
    box.value = '';
    box.style.height = 'auto';
    busy = true;
    setBusy(true);
    send({ type: 'assistant_prompt', message: text });
  }

  function install() {
    const panel = $('#asPanel');
    if (!panel) return;

    $('#asSend').addEventListener('click', submit);
    $('#asInput').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); }
    });
    $('#asInput').addEventListener('input', (e) => {
      e.target.style.height = 'auto';
      e.target.style.height = Math.min(e.target.scrollHeight, 140) + 'px';
    });
    $('#asClear').addEventListener('click', async () => {
      // The in-app confirm, not a native dialog with no theme and no context.
      const ok = await window.Tacit.confirm({
        title: 'Clear the Assistant conversation?',
        body: 'This side conversation is removed. The main agent transcript is untouched.',
        okLabel: 'Clear', danger: true,
      });
      if (!ok) return;
      send({ type: 'assistant_clear' });
    });
    $('#asToggle').addEventListener('click', togglePanel);
    $('#asClose').addEventListener('click', togglePanel);
    $('#asSettingsBtn').addEventListener('click', () => {
      const box = $('#asSettingsWrap');
      if (box) box.hidden = !box.hidden;
    });

    // The Goal saves on blur, not on every keystroke: it is a standing
    // instruction, and a write per character would hit the session record all
    // day while someone is still phrasing it.
    const gb = $('#asGoal');
    if (gb) {
      gb.addEventListener('change', () => {
        const text = gb.value.trim();
        if (text === (goal || '').trim()) return;
        goal = text;
        send({ type: 'assistant_goal', goal: text });
      });
      gb.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); gb.blur(); }
      });
    }
    const sw = $('#asAuto');
    if (sw) sw.addEventListener('change', () => {
      // No local optimistic flip. The run is the server's state and it can
      // refuse; rendering the refusal as a successful toggle is how a control
      // starts lying, and a lying switch on an autonomous harness is the worst
      // possible place for one.
      send({ type: 'assistant_autonomy', enabled: sw.checked });
    });
    const rb = $('#asReset');
    if (rb) rb.addEventListener('click', () => send({ type: 'assistant_reset' }));
  }

  function togglePanel() {
    const panel = $('#asPanel');
    if (!panel) return;
    panel.classList.toggle('open');
    const open = panel.classList.contains('open');
    try { localStorage.setItem('tacit.assistantOpen', open ? '1' : '0'); } catch (e) { /* ignore */ }
    const btn = $('#asToggle');
    if (btn) btn.classList.toggle('on', open);
    shiftMain(open);
    if (open) load();
  }

  // The panel is a flex sibling of the main column, so the layout does the work
  // and nothing has to be nudged or overlapped.
  function shiftMain() { /* layout handles it */ }

  install();
  try {
    if (localStorage.getItem('tacit.assistantOpen') === '1') {
      const panel = $('#asPanel');
      if (panel) {
        panel.classList.add('open');
        const btn = $('#asToggle');
        if (btn) btn.classList.add('on');
        shiftMain(true);
      }
    }
  } catch (e) { /* ignore */ }

  // The server's truth about this session's assistant, arriving on hello: a
  // reply that survived a reload (it is owned by the session runtime, not by
  // the socket) re-arms the pane's busy state instead of letting a second
  // prompt be refused the hard way.
  function setExternalBusy(on) {
    busy = !!on;
    setBusy(!!on);
  }

  window.TacitAssistant = { handle, sessionChanged, load, togglePanel, setExternalBusy };
})();