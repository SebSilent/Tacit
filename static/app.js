/* Tacit Web; the chat client, spoken to over a WebSocket */
(() => {
'use strict';

// The id generator lives in transport.js. The reason is not tidiness: a page served
// over a LAN origin (http://192.168.x.x:8550) is an insecure context, where
// crypto.randomUUID does not exist at all. Two copies of that fallback is how one
// context gets ids another context cannot make.
const uuid = () => window.TacitTransport.uuid();

const $ = s => document.querySelector(s);
const messagesEl = $('#messages');
const inputEl = $('#input');
const sendBtn = $('#sendBtn');
const stopBtn = $('#stopBtn');
const sessionListEl = $('#sessionList');
const providerSelect = $('#providerSelect');
const modelSelect = $('#modelSelect');
const thinkSelect = $('#thinkSelect');
const emptyState = $('#emptyState');
const jumpBtn = $('#jumpBtn');

// ── state ────────────────────────────────────────────────────────────
let info = { models: [], default: null, llm_online: false, llm_url: '' };
// safe load: one corrupt/quota-truncated write must never nuke the whole app
let sessions = [];
try {
  const parsed = JSON.parse(localStorage.getItem('tacit.sessions') || '[]');
  if (Array.isArray(parsed)) sessions = parsed.filter(s => s && s.id);
} catch (e) {
  try { localStorage.removeItem('tacit.sessions'); } catch (e2) {}
}
// sessions: [{id, title, model, mode, created, messages:[{role, content, tools?, reason?}]}]
let activeId = localStorage.getItem('tacit.active') || null;
// ONE SOCKET PER SESSION (stage 1b). The old single transport carried every
// session through an in-band `switch`, which is how a turn running in session
// A could be steered, stopped and saved into session B. Now a socket is born
// attached to one session and stays attached: switching sessions opens a
// different socket, and a busy session keeps streaming into its own socket
// while you sit in another one. `ws` below is always the ACTIVE session's
// socket; every send path reads it, so the rest of this file keeps working.
let ws = null;
let sockets = new Map();   // sid -> WebSocket, one per session
let streaming = null;   // {msg, el} current assistant message being streamed
// Which card the turn in flight owns: {sid, msg, el} where `el` is the `.msg`
// wrap. `streaming` is the live writer and it is cleared by a session switch,
// by a reconnect, and by any idle report the server makes, so it cannot answer
// "which bubble is this turn's" once it is null, and the answer was being taken
// from "the last assistant bubble on screen", which at the moment the server
// marks a session busy is the bubble the PREVIOUS turn finished in. That is the
// whole card-flow corruption: the new turn's deltas were written into the old
// card, and only a reload drew the transcript the way it is stored.
let openCard = null;
let busy = false;
// True while this session's transcript is being folded. It is not `busy`: a hand
// compaction runs with no turn in flight, and the composer has to shut for it
// anyway, because a prompt started against a record mid-fold races the write that
// is about to land.
let compacting = false;
let reconnectTimer = null;
let wsDead = false;
let sessionStarting = false;
let pendingSend = null;
let planModeOn = false;          // next send runs plan orchestration
let planLive = false;            // an orchestration is currently running
let planText = '';               // the draft the strip is showing, kept so the
                                 // approval card can still display what was approved
let attachments = [];            // {data(base64), mimeType, name}
let autoCompactionOn = true;
let stickToBottom = true;
let llmWarned = false;
let serverSyncTimer = null;
let serverRegistryLoaded = false;

// ── themes (apply before first paint) ────────────────────────────────
// The surviving worlds, until the overhaul authors the rest. The cut took the
// decorative set and the accessibility pair with it: a high-contrast instrument is a
// real thing to ship, and it is Phase 5's job to ship one on purpose rather than to
// keep one by default because deleting it felt like trimming.
// Each hint names the ground and the accent, because that is what you are actually
// choosing between; a hint that names a mood tells you nothing you can pick on.
// Ordered darks, then lights.
const THEMES = [
  { id: 'graphite', name: 'Graphite', tone: 'dark', hint: 'warm graphite, petrol accent' },
  { id: 'nocturne', name: 'Nocturne', tone: 'dark', hint: 'indigo-slate, one brass lamp' },
  { id: 'kinpaku-dark', name: 'Kinpaku dark', tone: 'dark', hint: 'black lacquer, gold leaf' },
  { id: 'basalt', name: 'Basalt', tone: 'dark', hint: 'basalt grey-green, sea-glass accent' },
  { id: 'umber', name: 'Umber', tone: 'dark', hint: 'burnt umber ground, ochre accent' },
  { id: 'moss', name: 'Moss', tone: 'dark', hint: 'moss black, lichen green accent' },
  { id: 'pewter', name: 'Pewter', tone: 'dark', hint: 'pewter metal, chalk silver accent' },
  { id: 'damson', name: 'Damson', tone: 'dark', hint: 'damson skin, orchid accent' },
  { id: 'olive', name: 'Olive', tone: 'dark', hint: 'olive drab, straw accent' },
  { id: 'concrete', name: 'Concrete', tone: 'dark', hint: 'concrete grey, daylight blue accent' },
  { id: 'kinpaku', name: 'Kinpaku', tone: 'light', hint: 'gold-leaf paper, patina teal' },
  { id: 'chalk', name: 'Chalk', tone: 'light', hint: 'chalk white, ultramarine accent, AAA' },
  { id: 'porcelain', name: 'Porcelain', tone: 'light', hint: 'porcelain blue-white, harbour teal accent' },
  { id: 'spruce', name: 'Spruce', tone: 'light', hint: 'spruce glaze, leaf green accent' },
  { id: 'calico', name: 'Calico', tone: 'light', hint: 'calico weave, sienna accent' },
  { id: 'newsprint', name: 'Newsprint', tone: 'light', hint: 'newsprint grey, ink blue accent' },
  { id: 'steel', name: 'Steel', tone: 'light', hint: 'steel casing, cobalt accent' },
  { id: 'kraft', name: 'Kraft', tone: 'light', hint: 'kraft card, burnt sienna accent' },
  { id: 'stone', name: 'Stone', tone: 'light', hint: 'stone dust, petrol accent' },
  { id: 'madder', name: 'Madder', tone: 'light', hint: 'madder lake, crimson accent' },
];
const DEFAULT_THEME = 'graphite';
// The appearance revamp replaced every palette the old world shipped and renamed
// most of them. A
// stored id from before that is not an invalid preference, it is a preference for
// a world that no longer exists -- so it is carried to the nearest survivor by
// temperature and lightness instead of falling through to the default, which would
// quietly move someone who had picked a light theme onto a dark one.
// Two rounds of removals live in here: the ids the appearance revamp retired, and
// the eighteen themes this cut deleted. Every one resolves by tone first and then by
// ground lightness, so a person who chose a light theme is never woken by an upgrade
// onto a dark one. The old AAA pair is carried like any other: it promised a ratio
// rather than a palette, and the nearest survivor by ground is the honest answer to
// 'which of the remaining worlds is closest to the black I was reading'.
const THEME_CARRIED = {
  midnight: 'graphite', ocean: 'graphite', daybreak: 'kinpaku',
  vapor: 'graphite', ember: 'graphite',
  verdigris: 'graphite', mono: 'graphite', absinthe: 'graphite', oxide: 'graphite',
  amethyst: 'nocturne', lagoon: 'nocturne', rosewood: 'nocturne', iris: 'nocturne',
  slate: 'nocturne', contrast: 'kinpaku-dark',
  vellum: 'kinpaku', signal: 'kinpaku', celadon: 'kinpaku', frost: 'kinpaku',
  monotype: 'kinpaku', foxglove: 'kinpaku', sorrel: 'kinpaku',
  'contrast-light': 'kinpaku',
};
// The blanket rule at the end of the stylesheet makes every transition .01ms under
// prefers-reduced-motion, which covers anything expressed as a transition. This probe is
// only for the two places where a class is *added* to start a one-shot animation, where
// the honest degradation is not to add it at all.
function prefersReducedMotion() {
  return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function resolveTheme(stored) {
  if (stored && THEMES.some(t => t.id === stored)) return stored;
  return THEME_CARRIED[stored] || DEFAULT_THEME;
}
let theme = resolveTheme(localStorage.getItem('tacit.theme'));
document.documentElement.dataset.theme = theme;

// Density is a view preference, not a property of a session: it changes no stored
// content, so it belongs in localStorage beside the theme rather than on the server.
// `default` deletes the attribute instead of writing a third value -- the common case
// then costs no override block at all.
let density = localStorage.getItem('tacit.density') || 'default';
function applyDensity(id) {
  density = (id === 'compact' || id === 'roomy') ? id : 'default';
  if (density === 'default') delete document.documentElement.dataset.density;
  else document.documentElement.dataset.density = density;
  try { localStorage.setItem('tacit.density', density); } catch (e) { /* private mode */ }
  paintDensity(density);
  return density;
}
function paintDensity(id) {
  const seg = document.getElementById('densitySeg');
  if (seg) seg.querySelectorAll('button').forEach(b =>
    b.classList.toggle('active', b.dataset.dens === id));
}
applyDensity(density);

// ── Report mode ───────────────────────────────────────────────────────────
// A reply has two halves and the transcript has always run them together: the
// part that answers, and the running commentary that says what it is about to
// read next. The commentary is not wrong. It is just in the way, and because it
// arrives in the same column of prose as the findings, the reader ends up doing
// the separation the harness could have done - or typing "too much text, explain
// it briefly", which is the same complaint wearing a different hat.
//
// With this on, an assistant reply splits at the heading the agent puts its
// deliverable under. From that heading down is the Report, drawn as a card at the
// top of the row. Everything above it is the Working, folded under one control
// beside the thinking trace and the tool cards, which already had a disclosure
// each and keep it.
//
// The marker is a markdown heading rather than a sentinel token, and that choice
// is load-bearing twice over. With the mode off, `## Report` is simply a heading:
// nothing about the stored transcript, the markdown export, or what the model
// re-reads next turn changes at all. And a reply with no marker degrades to the
// whole reply being the report, which is the failure direction you want, because a
// model that ignored the instruction still has its answer on screen rather than
// filed in a fold nobody knew to open.
//
// The split is a view choice, but the mode is not: asking the agent for a `## Report`
// heading changes what it sends, and the transcript is shared by every device pointed
// at this install. So the switch is a server preference, read at boot and written on
// click, and only the view (which half you are looking at) stays in localStorage.
// The `#` is required, and that is not pedantry. With it optional, a line that said
// nothing but "Report" anywhere in the prose - a bullet, a sentence about a bug
// report - split the reply there and filed everything after it as the deliverable.
// The prompt asks for a heading, so a heading is what counts.
// The `#` is required, and that is not pedantry. With it optional, a line that said
// nothing but "Report" anywhere in the prose - a bullet, a sentence about a bug
// report - split the reply there and filed everything after it as the deliverable.
// The prompt asks for a heading, so a heading is what counts.
// A trailing note after a separator is allowed, because models write `## Report - what
// changed` constantly and calling that "no report" would discard a real deliverable.
// The separator is what keeps it safe: `## Reporting the results` cannot match, because
// after the word the pattern demands either end-of-line or one of : ： — – -.
// Horizontal space only, and that is the whole lesson: with `\s*` here the match
// stepped over the blank line after `## Report` and read the next bullet's `-` as a
// separator, so the heading consumed the first line of the report and the card started
// one bullet short. `[^\n]` on the trailing note for the same reason.
const REPORT_HEAD =
  /^ {0,3}#{1,6}[ \t]*(?:\*\*)?(report|findings|results|summary|answer)(?:\*\*)?[ \t]*(?:[\uff1a\u2014\u2013-][ \t]*(?:\S[^\n]*)?)?$/im;

// The prompt's ceiling, quoted by the card's meter so the budget is checkable by
// eye instead of by asking again. This number and the injected instruction are one
// fact in two places; change it in both or the chip starts lying.
const REPORT_BUDGET = 180;

let reportMode = false;   // the server's answer arrives at boot; see loadReportMode()
let reportView = localStorage.getItem('tacit.reportView') || 'both';

function splitReply(text) {
  if (!text) return { working: '', report: '' };
  const m = REPORT_HEAD.exec(text);
  // No heading means there IS no report, so the whole turn belongs to the working
  // channel and the report is empty. The fallback used to be the other way round -
  // no marker meant the reply was its own report - and that is what turned every
  // ignored instruction into an amber card reading 2,483 / 180 words: a missing
  // deliverable rendered as a very long one, which is the exact confusion this
  // feature exists to remove. `paintReply` now says "no report" instead.
  if (!m) return { working: text.trim(), report: '' };
  return {
    working: text.slice(0, m.index).trim(),
    report: text.slice(m.index + m[0].length).trim(),
  };
}

// Rough, and deliberately so: it strips markdown punctuation rather than parsing
// the document, because the number is a budget check, not a billing figure. A
// fenced code block counts its words, which is wrong in spirit but honest in
// method - the alternative is silently excluding a block the reader still has to
// read, and a meter that hides things is the defect this whole feature is about.
function wordCount(text) {
  // Tokens with no letter or digit in them are markdown furniture, not prose: a
  // bullet's bare `-` was counting as a word, which put every list a report could
  // have over a budget it had not in fact exceeded. A numbered marker still
  // counts, because `1.` is something the reader reads.
  return (text || '').replace(/[#*_`>|[\]()~\u2013\u2014-]/g, ' ')
    .split(/\s+/).filter(w => /[A-Za-z0-9]/.test(w)).length;
}

// The split DOM, built once per assistant row while the mode is on. It holds the
// same three parts the plain layout does, in a different order: the report first,
// because that is what the row is for, and the working second, because it is what
// the row got while doing it. `.msg-content` keeps its class and stays the only
// node with that name in the row, so every selector in this file that finds the
// prose still finds the prose.
// DOM order is the fold first and the card second, which is the reverse of what
// you see. It has to be that way round: every `querySelector('.msg-content')` in
// this file means the commentary and takes the first match, and the card's body
// carries the same class so it inherits the prose rules instead of re-declaring
// them. `order` in style.css puts the answer on top. Do not "fix" the markup to
// match the visual order - it would look the same and route every delta into the
// wrong half of the reply.
// The three parts every assistant row has always had, in the order the flat layout
// puts them. Named once because both layouts need it: report mode moves this block
// inside a fold and changes nothing else about it, and a second copy of the markup
// would be a second place the transcript's shape has to be changed.
const REASON_TOOLS_HTML = `<div class="reason-block"><button class="reason-toggle">thinking…</button><div class="reason-body"></div></div><div class="tools"></div><div class="msg-content"></div>`;

const WORK_TEMPLATE = `
  <div class="work-fold">
    <button class="work-toggle" type="button"><span class="work-label">Working</span><span class="work-count"></span></button>
    <div class="work-body"><div class="work-inner">${REASON_TOOLS_HTML}</div></div>
  </div>
  <div class="report-card" hidden>
    <div class="report-head">
      <span class="report-eyebrow">Report</span>
      <span class="report-meter"></span>
    </div>
    <div class="report-body msg-content"></div>
  </div>`;

// One painter for both paths. The live turn and a rebuilt transcript used to
// assemble `.msg-content` separately, which is how a card that looked right while
// streaming looked wrong after a reload; they now share this, and a fork or a
// reload cannot disagree with the turn it just watched.
function paintReply(el) {
  const c = el.querySelector('.msg-content');
  if (!c) return;
  const raw = c._raw || '';
  if (!reportMode) { c.innerHTML = md(raw); return; }
  const parts = splitReply(raw);
  // The commentary channel holds everything that is not the report, which with no
  // heading in the turn is the whole turn. That is the point: the yapping is shown
  // where yapping is shown, not inside a card that calls it a deliverable.
  c.innerHTML = md(parts.working);
  const card = el.querySelector('.report-card');
  if (!card) return;
  const body = card.querySelector('.report-body');
  const meter = card.querySelector('.report-meter');
  card.classList.remove('over');

  if (!parts.report) {
    // No report was written, so the card states that instead of filling itself with
    // the turn's own prose. Through `textContent`, and not for style: this sentence is
    // ours rather than the model's, and the escaping audit reads any `innerHTML` on a
    // line naming a payload as a sink that skipped `md()`.
    card.classList.add('empty');
    body.textContent = 'No report written, check the output';
    meter.textContent = 'no report';
    meter.title = 'The turn never wrote the `## Report` heading the prompt asks for, '
      + 'so there is no deliverable to show apart from the working itself';
    // Only once the row has stopped streaming. While prose is still arriving, an empty
    // report is a heading not reached yet, and a notice claiming the model declined
    // would be a verdict on work still in progress.
    const row = el.closest('.msg') || el;
    card.hidden = row.classList.contains('streaming');
    // The fold holds the only prose in this row, so it stays open: collapsing it would
    // hide the entire answer behind a control labelled "Working".
    openWork(el);
    paintWorkCount(el);
    return;
  }

  card.classList.remove('empty');
  body.innerHTML = md(parts.report);
  card.hidden = false;
  const n = wordCount(parts.report);
  const over = n > REPORT_BUDGET;
  card.classList.toggle('over', over);
  meter.textContent = over ? `${n} / ${REPORT_BUDGET} words` : `${n} words`;
  meter.title = over
    ? `${n} words against a ${REPORT_BUDGET}-word budget: this report is longer than the prompt asked for`
    : `${n} words, within the ${REPORT_BUDGET}-word budget the prompt sets`;
  paintWorkCount(el);
}

// The fold's label carries the counts, so "how much did I skip" is answerable
// without opening it. A fold that hides an unknown quantity is just a hidden
// message with extra steps.
function paintWorkCount(el) {
  const fold = el.querySelector('.work-fold');
  if (!fold) return;
  const c = fold.querySelector('.msg-content');
  const notes = splitReply(c ? c._raw || '' : '').working
    .split(/\n\s*\n/).filter(p => p.trim()).length;
  const calls = fold.querySelectorAll('.tool-card').length;
  const bits = [];
  if (notes) bits.push(notes === 1 ? '1 note' : `${notes} notes`);
  if (calls) bits.push(calls === 1 ? '1 call' : `${calls} calls`);
  if (fold.querySelector('.reason-block')) bits.push('thinking');
  fold.querySelector('.work-count').textContent = bits.join(' · ');
}

// Open the fold on a row that is currently running. Called wherever a bubble
// becomes this turn's card, including the two paths that adopt a row a turn was
// already writing into before this window arrived - a viewer that reconnects
// mid-turn would otherwise watch a turn stream into a closed box.
function openWork(body) {
  const fold = body && body.querySelector && body.querySelector('.work-fold');
  if (fold) fold.classList.add('open');
}

// The other half of `openWork`, and the reason it is a function rather than two
// lines inside `endStream`: a turn has two ways to finish, and they are not
// interchangeable. The protocol reports its own ending as
// `state_delta {busy:false}` followed by `done`, and the busy branch runs
// `endStreamQuiet()`, which releases `streaming` before `done` is ever read. A
// collapse that lived only in `endStream` therefore never fires on a well-behaved
// turn - which is exactly what it looked like doing, because the replayed turn is
// well behaved. Both paths call this, so the fold closes on the ending that
// arrives, whatever it is called.
function closeWork(body) {
  const fold = body && body.querySelector('.work-fold');
  if (!fold) return;
  // Repaint from here rather than from the flush above it. `endStream` clears the row's
  // `streaming` class before calling this, and the no-report notice is only true of a
  // finished turn - without this second paint the card would stay hidden on exactly the
  // turns it exists to describe.
  paintReply(body);
  // A row with no report keeps its fold open. The working is the only prose there, and
  // the collapse exists to get commentary out of the way of an answer; with no answer,
  // obeying it would hide the whole turn.
  const card = body.querySelector('.report-card');
  if (card && card.classList.contains('empty')) return;
  // A fold someone opened by hand stays open. The automatic collapse is a guess
  // about what the reader still needs, and they overrode it when they clicked it.
  if (fold.dataset.manual !== '1') {
    fold.classList.remove('open');
    // The third beat, and the only place it is triggered: the answer rises one step
    // after the collapse starts, so the collapse reads as what made the room. Replayed
    // history must not animate, so this is gated on the turn that just ended -
    // `closeWork` runs from both live paths and never from the rebuild.
    const card = body.querySelector('.report-card');
    if (card && !prefersReducedMotion()) {
      card.classList.remove('landing');
      void card.offsetWidth;          // restart the beat on a second close
      card.classList.add('landing');
    }
  }
  paintWorkCount(body);
}

function applyReportMode(on, opts) {
  reportMode = !!on;
  paintReportView();
  // Rebuild rather than restyle: the two layouts are different DOM, not the same
  // DOM with a class flipped, and a row that was built flat cannot gain a card.
  const s = cur();
  if (s) renderTranscript(s, false);
  if (!opts || !opts.persist) return;
  // The switch changed the machine's preference, so the answer is the server's and
  // not this tab's: re-read it and correct the row if they disagree. A write that
  // silently did not land would leave the transcript folding around a heading no
  // model was ever told to emit.
  fetch('/api/harness/report_mode', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ report_mode: reportMode }),
  }).then((r) => (r && r.ok ? r.json() : null))
    .then((d) => {
      if (d && typeof d.report_mode === 'boolean' && d.report_mode !== reportMode) {
        applyReportMode(d.report_mode);
      }
    })
    .catch(() => { /* offline: the next read corrects it */ });
}

// Read once at boot. The transcript is painted flat and rebuilt when the answer
// says on, which costs one extra render on the rare session that has the mode, and
// buys back the far worse alternative: blocking first paint on a fetch to settle a
// layout decision that is off for nearly everyone.
function loadReportMode() {
  fetch('/api/harness/report_mode')
    .then((r) => (r && r.ok ? r.json() : null))
    .then((d) => { if (d && !!d.report_mode !== reportMode) applyReportMode(!!d.report_mode); })
    .catch(() => { /* no answer: flat is the shape that needs nothing from the model */ });
}

function applyReportView(v) {
  reportView = (v === 'report' || v === 'working') ? v : 'both';
  try { localStorage.setItem('tacit.reportView', reportView); } catch (e) { /* private mode */ }
  paintReportView();
}

// Which of the two halves is on screen is CSS's job, not a second renderer: the
// row always carries both, and this attribute decides which one you are shown.
function paintReportView() {
  const root = document.documentElement;
  if (reportMode) root.dataset.report = reportView;
  else delete root.dataset.report;
  const seg = document.getElementById('viewSeg');
  if (!seg) return;
  seg.hidden = !reportMode;
  seg.querySelectorAll('button').forEach(b =>
    b.classList.toggle('active', b.dataset.view === reportView));
}

// consumed by the harness "Appearance" panel and by the top bar's view control.
// `budget` is deliberately absent: the word ceiling is printed by the card app.js paints
// (from REPORT_BUDGET just above), and the panel stopped quoting it when its description was
// cut down, so the export had no reader outside this file. A seam nobody crosses is a name
// that can drift without anything noticing.
window.TacitReport = {
  enabled: () => reportMode,
  view: () => reportView,
  setEnabled: applyReportMode,
  setView: applyReportView,
};

{
  const seg = document.getElementById('viewSeg');
  if (seg) seg.addEventListener('click', e => {
    const b = e.target.closest('button[data-view]');
    if (b) applyReportView(b.dataset.view);
  });
}
// `?view=` picks which half you are looking at, and nothing more. It is deliberately
// not a way to turn the mode on: the mode is the server's answer about what the agent
// was told, and a URL that folded the working of a session whose model never asked
// to write a report would show a card built out of a paragraph.
{
  const q = new URLSearchParams(location.search);
  if (q.has('view')) reportView = q.get('view') || reportView;
}
// The first paint: the attribute has to be on the document before the stylesheet
// gets a chance to matter, or the first transcript of a session renders in the
// wrong view and corrects itself a frame later.
paintReportView();
loadReportMode();

function applyTheme(id) {
  if (!THEMES.some(t => t.id === id)) return;
  theme = id;
  document.documentElement.dataset.theme = id;
  localStorage.setItem('tacit.theme', id);
}
// Hover-preview: the Appearance panel can show a theme before you choose it.
// Deliberately NOT `applyTheme`; a browse through eight palettes is not a
// decision, and `localStorage` is the decision. `theme` stays the committed one,
// so `current()` keeps answering "which theme do I actually have" while a preview
// is on screen (the panel's "Active" label must not follow the cursor), and
// `endPreview()` puts the committed one back on the document.
function previewTheme(id) {
  if (!THEMES.some(t => t.id === id)) return;
  document.documentElement.dataset.theme = id;
}
function endPreview() { document.documentElement.dataset.theme = theme; }

// consumed by the harness "Appearance" panel
window.TacitTheme = {
  themes: THEMES, current: () => theme, apply: applyTheme,
  preview: previewTheme, endPreview: endPreview,
};

// NOTE: the "ensure at least one session" bootstrap deliberately does NOT run
// here. newSession() -> renderTokMeter() touches `const tokMeter`, declared
// further down (~line 1164), so calling it at this point threw a TDZ
// ReferenceError that aborted the ENTIRE module: no event listeners, no
// boot(), no WebSocket; the UI sat on the static "connecting..." forever.
// It only ever fired on a browser with no stored sessions.
// It now runs just before boot() below, once every const is initialised.

function cur() { return sessions.find(s => s.id === activeId); }
function persist(opts) {
  const localOnly = opts && opts.localOnly;
  try {
    localStorage.setItem('tacit.sessions', JSON.stringify(sessions.map(s => ({
      ...s, messages: s.messages.slice(-120)
    }))));
    localStorage.setItem('tacit.active', activeId);
  } catch (e) {
    // quota exceeded; the server registry sync below still carries the data
  }
  if (!localOnly) scheduleServerSync();
}

// ── deleted session ids ──────────────────────────────────────────────
// A session this browser has seen deleted, in both directions: the ids the
// server lists in its registry, and the ones this window deleted itself (kept
// locally, because a delete performed while the server was unreachable still has
// to hold on the next load). `localStorage` holds a full copy of the session
// list, so without this a removed session is re-added by `loadServerRegistry()`
// as a "local-only session worth rescuing" and the socket then asks the server to
// create it back under the same id.
const DELETED_KEY = 'tacit.deleted';
const deletedIds = new Set((() => {
  try {
    const parsed = JSON.parse(localStorage.getItem(DELETED_KEY) || '[]');
    return Array.isArray(parsed) ? parsed.filter(x => typeof x === 'string') : [];
  } catch (e) { return []; }
})());

function noteDeleted(id) {
  if (!id) return;
  deletedIds.add(id);
  try {
    localStorage.setItem(DELETED_KEY, JSON.stringify(Array.from(deletedIds).slice(-200)));
  } catch (e) { /* private mode: the server's own list still covers it */ }
}

// A row that the store says is gone, taken out of the list and the page.
function dropGhost(id) {
  const before = sessions.length;
  sessions = sessions.filter(s => s.id !== id);
  if (sessions.length === before) return;
  const sock = sockets.get(id);
  if (sock) { try { sock.onclose = null; sock.close(); } catch (e) {} sockets.delete(id); }
  if (openCard && openCard.sid === id) openCard = null;
  if (activeId === id) activeId = sessions.length ? sessions[0].id : null;
  persist({ localOnly: true });
  renderSessionList();
  endStreamQuiet();
  renderTranscript(cur());
  renderModelChip();
  renderTokMeter();
  attachCurrent();
}

function scheduleServerSync() {
  if (serverSyncTimer) clearTimeout(serverSyncTimer);
  serverSyncTimer = setTimeout(() => {
    syncServerRegistry().catch(() => {});
  }, 800);
}

async function syncServerRegistry() {
  try {
    await fetch('/api/sessions/registry', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        // bounded payload: the server holds the full transcript anyway
        sessions: sessions.map(s => ({ ...s, messages: (s.messages || []).slice(-200) })),
        active: activeId, version: 1
      })
    });
  } catch (e) {
    // offline: will retry on next persist
  }
}

// ── the sidebar's arrangement ──────────────────────────────────────────
// Folders and a manual order, kept on the server beside the sessions they
// organise and mirrored here so an offline reload keeps the shape. Recency still
// decides where a session with no entry goes: one started in another window must
// appear, not hide behind a layout that has never heard of it.
const LAYOUT_KEY = 'tacit.layout';
let layout = { folders: [], items: [] };
let layoutTimer = null;
let dragNode = null;        // {kind: 'session'|'folder', id}
let hintEl = null;
let hintZone = '';
let sessionFilterInput = null;   // the sidebar's filter field, read by renderSessionList

function readLocalLayout() {
  try {
    const p = JSON.parse(localStorage.getItem(LAYOUT_KEY) || 'null');
    if (p && Array.isArray(p.folders) && Array.isArray(p.items)) return p;
  } catch (e) { /* corrupt mirror: the server copy is the arrangement */ }
  return { folders: [], items: [] };
}

async function loadLayout() {
  layout = readLocalLayout();
  try {
    const r = await fetch('/api/sessions/layout');
    if (r.ok) {
      const d = await r.json();
      if (d && Array.isArray(d.folders) && Array.isArray(d.items)) layout = d;
    }
  } catch (e) { /* offline: the mirror holds */ }
  renderSessionList();
}

function persistLayout() {
  try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout)); } catch (e) { /* quota */ }
  if (layoutTimer) clearTimeout(layoutTimer);
  layoutTimer = setTimeout(async () => {
    try {
      const r = await fetch('/api/sessions/layout', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(layout),
      });
      if (!r.ok) return;
      const d = await r.json();
      // The server reparents what it cannot keep (a cycle, a too-deep chain). Draw
      // what it kept rather than assuming the move stuck.
      if (d && Array.isArray(d.folders)) { layout = d; renderSessionList(); }
    } catch (e) { /* offline: the mirror holds it until the next change */ }
  }, 350);
}

const folderById = id => layout.folders.find(f => f.id === id) || null;
const itemById = id => layout.items.find(i => i.id === id) || null;
const parentOf = c => (c.node.parent || null);

// One sequence per parent, folders and sessions together: an explorer lets a file
// sit above a folder, and two separate orders cannot express that position.
function childrenOf(pid) {
  const want = pid || null;
  const out = [];
  for (const f of layout.folders) if ((f.parent || null) === want) out.push({ kind: 'folder', node: f });
  for (const i of layout.items) if ((i.parent || null) === want) out.push({ kind: 'session', node: i });
  out.sort((a, b) => (a.node.pos - b.node.pos)
    || (a.kind === b.kind ? 0 : a.kind === 'folder' ? -1 : 1));
  return out;
}

function renumber(pid) {
  childrenOf(pid).forEach((c, n) => { c.node.pos = n; });
}

// Before the first move, adopt the order already on screen. Without this the
// unplaced sessions (drawn first, newest first) would jump below the placed ones
// the moment a drag gave them positions.
function materialiseLayout() {
  const placed = new Set(layout.items.map(i => i.id));
  const loose = sessions.filter(s => !placed.has(s.id));
  if (!loose.length) return;
  const roots = childrenOf(null);
  const merged = loose.map(s => ({ kind: 'session', node: { id: s.id, parent: null, pos: 0 } }))
    .concat(roots);
  layout.items = layout.items.filter(i => (i.parent || null) !== null);
  merged.forEach((c, n) => {
    c.node.pos = n;
    if (!itemById(c.node.id)) layout.items.push(c.node);
  });
}

function isInside(folderId, ancestorId) {
  let cur = folderById(folderId);
  const seen = new Set();
  while (cur && !seen.has(cur.id)) {
    if (cur.id === ancestorId) return true;
    seen.add(cur.id);
    cur = cur.parent ? folderById(cur.parent) : null;
  }
  return false;
}

function moveNode(src, destParent, index) {
  const node = src.kind === 'folder' ? folderById(src.id) : itemById(src.id);
  if (!node) return false;
  const oldParent = node.parent || null;
  node.parent = destParent || null;
  const sibs = childrenOf(destParent).filter(c => !(c.kind === src.kind && c.node.id === src.id));
  sibs.splice(Math.max(0, Math.min(index, sibs.length)), 0, { kind: src.kind, node });
  sibs.forEach((c, n) => { c.node.pos = n; });
  if ((destParent || null) !== oldParent) renumber(oldParent);
  return true;
}

function newFolder(parent) {
  materialiseLayout();
  const id = 'f-' + Math.random().toString(36).slice(2, 10);
  const sibs = childrenOf(parent || null);
  layout.folders.push({ id, name: 'New folder', parent: parent || null, pos: sibs.length, open: true });
  if (parent) { const p = folderById(parent); if (p) p.open = true; }
  renumber(parent || null);
  persistLayout();
  renderSessionList();
  const row = sessionListEl.querySelector(`[data-folder="${id}"] .s-title`);
  if (row) inlineRename(row, 'New folder', v => renameFolder(id, v));
}

function renameFolder(id, name) {
  const f = folderById(id);
  if (!f) return;
  const v = String(name || '').trim().slice(0, 60);
  if (!v || v === f.name) { renderSessionList(); return; }
  f.name = v;
  persistLayout();
  renderSessionList();
}

// Deleting a folder files its contents back out; it never deletes a session.
function deleteFolder(id) {
  const f = folderById(id);
  if (!f) return;
  const par = f.parent || null;
  const at = childrenOf(par).findIndex(c => c.kind === 'folder' && c.node.id === id);
  const kids = childrenOf(id);
  layout.folders = layout.folders.filter(x => x.id !== id);
  kids.forEach((c, n) => { c.node.parent = par; c.node.pos = Math.max(0, at) + n; });
  renumber(par);
  persistLayout();
  renderSessionList();
  toast(kids.length ? `Folder removed, ${kids.length} item(s) moved out` : 'Folder removed');
}

async function loadServerRegistry() {
  try {
    const r = await fetch('/api/sessions/registry');
    if (!r.ok) return;
    const reg = await r.json();
    // Server wins for cross-device consistency; keep local messages only
    // for sessions the server does not know about yet.
    const byId = new Map((reg.sessions || []).map(s => [s.id, s]));
    // Drop what the store has deleted, and what this browser deleted while the
    // store was not listening, before the loop below can mistake either for a
    // local-only session worth rescuing.
    for (const id of (reg.deleted || [])) deletedIds.add(id);
    // Filtered here rather than through `dropGhost()`: this runs during boot,
    // before the list is assembled, and a row that is not on it needs no redraw.
    sessions = sessions.filter(s => byId.has(s.id) || !deletedIds.has(s.id));
    let changed = false;
    for (const ls of sessions) {
      const ss = byId.get(ls.id);
      if (!ss) {
        if (ls.messages && ls.messages.length) { byId.set(ls.id, ls); changed = true; }
      } else if ((ls.messages || []).length > (ss.messageCount ?? (ss.messages || []).length)) {
        // local holds a longer transcript (offline edits, or the server was
        // restarted before the first persist); keep the richer copy.
        // The comparison counts the server's HISTORY, not its rows: a registry
        // row is a preview tail, so a 300-message session arrives with 24 rows
        // and `messageCount: 300`. Comparing raw lengths made every trimmed row
        // look poorer than a local copy and pushed a truncated transcript over the
        // full one. When the server row is the richer one we simply leave it in
        // `byId`, and ensureFull() pulls the rest when the session opens.
        byId.set(ls.id, ls);
        changed = true;
      }
    }
    if (byId.size) {
      // Server rows carry the workspace as `project`; the client shape is
      // `workdir`. Normalising here is what makes the chip and the picker read
      // the session's own value instead of falling back to a global default.
      sessions = Array.from(byId.values())
        .map(s => ({ ...s, workdir: s.workdir || s.project || '' }))
        .sort((a, b) => (b.created || 0) - (a.created || 0));
      if (reg.active && sessions.find(s => s.id === reg.active)) activeId = reg.active;
      // when this browser held richer copies, push them so the server can
      // adopt the history (a plain page load rescues browser-only sessions)
      persist(changed ? {} : { localOnly: true });
    }
  } catch (e) {
    // fall back to localStorage
  } finally {
    serverRegistryLoaded = true;
  }
}

async function syncSessionMetadata(s) {
  try {
    await fetch(`/api/sessions/${s.id}/metadata`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model: s.model, mode: s.mode, thinking: s.thinking,
        name: s.title, allowed_tools: s.allowed_tools,
        excluded_tools: s.excluded_tools, permission_mode: s.permission_mode
      })
    });
  } catch (e) {}
}

// The registry sends a preview tail per session (backend/store.py
// REGISTRY_PREVIEW): boot used to download every transcript in the home; 1.2 MB
// measured, and it grows with the *longest* conversation rather than the number
// of them. Drawing the drawer only needs the tail. Opening a session needs the
// whole thing, so the tail is upgraded here, on the one path that has to have it:
// undo, rollback and "edit this turn" all index into `messages` by position, and
// cutting a tail at the row a full transcript would number 274 silently deletes
// turns nobody mentioned.
const fullInFlight = new Set();
async function ensureFull(s) {
  if (!s || !s.trimmed || fullInFlight.has(s.id)) return s;
  // A running turn appends to this array from its own socket while the stored
  // record lags behind it, so replacing the transcript mid-stream would erase the
  // bubble that is still arriving. The turn's `done` persists anyway; the next
  // open upgrades. The tail keeps drawing in the meantime.
  const st = sessionStates[s.id] || {};
  if (st.busy || st.starting || s._busy) return s;
  fullInFlight.add(s.id);
  try {
    const rec = await (await fetch(`/api/sessions/${s.id}`)).json();
    if (rec && rec.id === s.id) {
      s.messages = rec.messages || [];
      s.messageCount = s.messages.length;
      delete s.trimmed;
      persist({ localOnly: true });      // we just read the server; no reason to push back
      if (s.id === activeId) { renderTranscript(s); renderTokMeter(); }
    }
  } catch (e) {
    // stay a tail: the drawer works, and the next open retries
  } finally {
    fullInFlight.delete(s.id);
  }
  return s;
}

async function initSessions() {
  await loadServerRegistry();
  await loadLayout();
  if (!activeId || !sessions.find(s => s.id === activeId)) {
    activeId = sessions.length ? sessions[0].id : null;
  }
  renderSessionList();
  // The socket is already open by now (boot connects before this runs), so the
  // transcript upgrade cannot delay it, this await only delays the first paint
  // of history, which would otherwise paint 24 rows and then jump.
  await ensureFull(cur());
  renderTranscript(cur());
  renderModelChip();
  renderTokMeter();
  // The assistant panel learns which session is active only here. Without
  // this call its sid stays empty at boot and the panel shows nothing until
  // the user switches away and back, which is the only other place
  // attachCurrent runs.
  attachCurrent();
}

function newSession(silent) {
  const s = {
    id: uuid(), title: 'New session',
    model: localStorage.getItem('tacit.model') || info.default || '',
    mode: localStorage.getItem('tacit.mode') || 'chat',
    thinking: localStorage.getItem('tacit.thinking') || info.default_thinking || 'default',
    // No project ⇒ no working directory at all. Nothing directory-related is
    // sent to the server or injected into the prompt; the model picks its own
    // paths. The workspace belongs to the session: a new one starts with none
    // and inherits nothing from the last session or from localStorage.
    workdir: '',
    created: Date.now(), messages: [], _new: true
  };
  sessions.unshift(s);
  activeId = s.id;
  persist();
  renderTokMeter();
  renderSessionList();
  if (!silent) attachCurrent();
  return s;
}

// ── session auto-namer (rule-based, zero AI tokens) ──────────────────
// Derives a sidebar title from the first user message with pure string
// heuristics: strip filler/politeness prefixes, handle question openers,
// detect an imperative intent verb ("Fix: …", "Refactor: …"), trim to a
// short readable phrase. Never calls the LLM. A manual rename
// (s.namedByUser) always wins and is never overwritten by this.
const TITLE_VERBS = ['fix','add','create','build','write','implement','refactor','debug','explain','review','update','upgrade','remove','delete','optimize','optimise','improve','test','document','translate','summarize','summarise','analyze','analyse','design','install','configure','deploy','migrate','investigate','plan','convert','rename','check','find','make','setup','generate','clean','move','change','replace'];
const TITLE_FILLER = [
  /^(please|hey|hi|hello|yo|ok|okay|so|now|well)[,;!\s.]+/i,
  /^(can|could|would|will)\s+you\s+(please\s+)?/i,
  /^i\s+(really\s+)?(want|need|would\s+like|'d\s+like)\s+(you\s+to\s+)?/i,
  /^i'?m\s+trying\s+to\s+/i,
  /^help\s+me\s+(to\s+|out\s+)?/i,
  /^let'?s\s+/i
];
const TITLE_STOP_LEAD = /^(the|a|an|this|that|my|our|me|it)\s+/i;

function autoTitle(text) {
  let t = (text || '')
    .replace(/```[\s\S]*?```/g, ' ')        // drop fenced code blocks
    .replace(/`([^`]+)`/g, '$1')            // unwrap inline code, keep identifiers
    .replace(/https?:\/\/\S+/g, ' ')        // drop URLs
    .split('\n')[0]                          // first line only
    .replace(/\s+/g, ' ').trim();
  if (!t) return 'New session';

  // strip conversational filler repeatedly: "Hey, can you please add…" -> "add…"
  let prev;
  do {
    prev = t;
    for (const re of TITLE_FILLER) t = t.replace(re, '');
    t = t.trim();
  } while (t !== prev && t);

  // question openers: "How do I reverse a list?" -> "How to reverse a list"
  t = t.replace(/^how\s+(do|does|did|can|could|should|would)\s+(i|we|you)\s+(to\s+)?/i, 'how to ')
       .replace(/^(what|why|when|where|which)\s+(is|are|was|were)\s+/i, '')
       .replace(/\?+\s*$/, '')
       .trim();
  if (!t) return 'New session';

  // imperative intent verb at the head -> "Verb: rest"
  const m = t.match(/^([A-Za-z]+)\b\s*:?-?\s*(.*)$/);
  let verb = '', rest = t;
  if (m && TITLE_VERBS.includes(m[1].toLowerCase())) { verb = m[1].toLowerCase(); rest = m[2].trim(); }
  if (TITLE_STOP_LEAD.test(rest) && rest.split(' ').length > 2) rest = rest.replace(TITLE_STOP_LEAD, '');

  // cap length: 8 words / 48 chars, break on a word boundary
  rest = rest.split(' ').filter(Boolean).slice(0, 8).join(' ');
  if (rest.length > 48) rest = rest.slice(0, 48).replace(/\s+\S*$/, '');
  rest = rest.replace(/\s+(a|an|the|in|on|of|to|for|with|and|or|at|by|from)$/i, '');
  rest = rest.replace(/[\s.,;:!?(\/-]+$/, '').trim();

  let title = verb ? (rest ? cap(verb) + ': ' + rest : cap(verb)) : rest;
  if (!title) return 'New session';
  title = title.charAt(0).toUpperCase() + title.slice(1);
  if (title.length > 56) title = title.slice(0, 56) + '…';
  return title;
}
function cap(s) { return s.charAt(0).toUpperCase() + s.slice(1); }

// ── session rename (manual title always wins over auto-naming) ───────
function renameSession(id, title) {
  const s = sessions.find(x => x.id === id);
  if (!s) return;
  title = (title || '').trim().slice(0, 60);
  if (title && title !== s.title) {
    s.title = title;
    s.namedByUser = true;      // lock: auto-namer must not touch this again
    persist();
    syncSessionMetadata(s);
    // keep the agent-side session snapshot in sync (server echoes state_delta)
    if (id === activeId && ws && ws.readyState === 1)
      ws.send(JSON.stringify({ type: 'set_session_name', name: title }));
  }
  renderSessionList();
  if (s.id === activeId) $('#topTitle').textContent = s.title;
}

// swaps `host` content for an inline input; Enter/blur commits, Esc cancels
// A rename commits on blur, and a rebuild removes the input - which fires blur,
// which commits whatever was in the box. So a list re-render during a rename
// accepted the default name a fraction of a second after it opened. While a rename
// is live the list is left alone; the rename is short and the next render catches up.
let renameInput = null;

function inlineRename(host, current, commit) {
  const input = document.createElement('input');
  input.className = 'rename-input';
  input.value = current;
  input.maxLength = 60;
  input.spellcheck = false;
  host.replaceChildren(input);
  input.focus();
  input.select();
  let done = false;
  renameInput = input;
  const finish = ok => {
    if (done) return;
    done = true;
    renameInput = null;
    commit(ok ? input.value : current);
  };
  input.addEventListener('keydown', e => {
    e.stopPropagation();
    if (e.key === 'Enter') { e.preventDefault(); finish(true); }
    else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
  });
  input.addEventListener('blur', () => finish(true));
  input.addEventListener('click', e => e.stopPropagation());
  input.addEventListener('dblclick', e => e.stopPropagation());
}

const EMPTY_TAGS = [
  'Pick a workspace and say what you need.',
  'Read first. Then change one thing.',
  'Small steps, each one checked.',
  'Understand it before you change it.',
  'Ask a real question, get a real answer.',
  'One change at a time.',
  'Say what you want, then check it yourself.',
  'Slow is smooth. Smooth is fast.',
  'Your machine, your files, your call.',
  'Nothing here is watching you.',
  'The best bug is the one you never shipped.',
  'Good tools stay out of the way.',
  'Start where you are.',
  'Write it down before you build it.',
  'A clear question is half the work.',
  'Measure twice, edit once.',
];

function pickTagline() {
  const el = document.getElementById('emptyTag');
  if (!el) return;
  el.textContent = EMPTY_TAGS[Math.floor(Math.random() * EMPTY_TAGS.length)];
}

function startRenameTop() {
  const s = cur();
  if (!s) return;
  inlineRename($('#topTitle'), s.title, v => renameSession(s.id, v));
}

// ── websocket ────────────────────────────────────────────────────────
// ONE transport per tab: the socket stays open for the whole page life.
// Switching sessions is an in-band `switch` command (server answers with a
// `hello` carrying starting=true/false), never a reconnect.
function wsUrl(s) {
  // The wire contract lives in transport.js, so there is exactly one copy of this URL.
  // Every call site here is unchanged.
  return window.TacitTransport.wsUrl(s);
}

function connect() {
  clearTimeout(reconnectTimer);
  const s = cur();
  if (!s) { setConn(''); return; }        // nothing to attach to yet
  connectSession(s);
}

// Open (or reuse) the socket for one session. The active session's socket is
// also stored in `ws`, so every existing send path keeps reading `ws`.
function connectSession(s) {
  if (!s) return;
  const existing = sockets.get(s.id);
  if (existing && existing.readyState === 1) {
    if (s.id === activeId) {
      ws = existing;
      // The state verifier, ask side: a socket that stayed open while you
      // were in another session never re-sends hello, so the only way to
      // learn whether a turn is running here is to ask. The server answers
      // from the session registry; the same truth the indicator dots read.
      try { existing.send(JSON.stringify({ type: 'get_state' })); } catch (e) {}
    }
    return;                                        // transport already live
  }
  if (existing) { try { existing.onclose = null; existing.close(); } catch (e) {} sockets.delete(s.id); }
  if (s.id === activeId) {
    // The previous session's socket is NOT closed here: it stays in the map
    // and keeps streaming if a turn is running there. Idle sockets are
    // closed by the reaper. Only `ws`, the pointer the send paths read
    // moves to the new session's socket below.
    setConn('connecting…');
  }
  const sock = new WebSocket(wsUrl(s));
  sockets.set(s.id, sock);
  if (s.id === activeId) ws = sock;
  sock.onopen = () => {
    if (s.id === activeId) {
      wsDead = false; setConn('');
      // A restart swaps the server but not this tab's loaded bundle: the socket
      // reconnects against the new process while the page keeps running the old
      // app.js in memory. Settings > Restart sets this flag before it asks the
      // server to exit, so the reconnect that proves the new server is up is also
      // the moment to reload - otherwise an update lands on disk and the tab
      // never shows it, which is how "restart" can look like it changed nothing.
      if (window.__tacitReloadOnReconnect) {
        window.__tacitReloadOnReconnect = false;
        location.reload();
        return;
      }
    }
    delete s._new; delete s._adopt;
  };
  sock.onmessage = ev => {
    let m; try { m = JSON.parse(ev.data); } catch (e) { return; }
    // Every event on this socket belongs to the session it was opened for.
    // The old cross-session `bgIngest` merge is gone: a session's transcript
    // is written only by its own socket, which is the isolation guarantee in
    // the interface.
    if (m.sid && m.sid !== s.id) return;
    if (s.id === activeId) handle(m);
    else handleBackground(m, s);
  };
  sock.onclose = ev => {
    sockets.delete(s.id);
    if (s.id !== activeId) return;   // a background socket closing is not this tab's problem
    wsDead = true;
    // 4404 is a different failure from a dead network: the server answered and
    // said it does not know this session. That happens when the store is
    // rebuilt or relocated underneath a browser that still holds its ids, and
    // retrying the identical request forever just prints "retrying" on the
    // status line while nothing can ever change. Ask once for the server to
    // adopt the id this tab already has; if it still refuses, stop.
    if (ev && ev.code === 4404 && s) {
      // The server says it has never seen this id. When this window deleted the
      // session, that answer is correct, and asking for the id back is the bug:
      // `?create=1` re-materialises a session the person threw away, under the id
      // and the title they removed. Drop the row instead of adopting it.
      if (deletedIds.has(s.id)) { dropGhost(s.id); return; }
      if (!s._adopted) {
        s._adopted = true;
        s._adopt = true;
        setConn('session not on server. Re-creating');
        scheduleReconnect();
        return;
      }
      setConn('session could not be restored. Start a new one');
      return;
    }
    // Everything else stays on the old behaviour: the server is restarting or
    // the link dropped, and the next attempt may genuinely succeed.
    setConn('disconnected. Retrying');
    scheduleReconnect();
  };
  sock.onerror = () => {};
}

// attach the current session to its own socket (stage 1b: no in-band switch)
function attachCurrent() {
  if (window.TacitAssistant && window.TacitAssistant.sessionChanged) {
    window.TacitAssistant.sessionChanged(activeId);
  }
  if (window.TacitBrain && window.TacitBrain.sessionChanged) window.TacitBrain.sessionChanged(activeId);
  if (window.TacitDelegation && window.TacitDelegation.sessionChanged) {
    window.TacitDelegation.sessionChanged(activeId);
  }
  refreshTaskStrip();
  const s = cur();
  if (!s) return;
  // A brand-new session must ride a socket that is allowed to create it
  // (?create=1), so drop any socket it already had and open a fresh one.
  // Switching never created anything, which is why pressing New session did
  // nothing.
  if (s._new || s._adopt) {
    const old = sockets.get(s.id);
    if (old) { try { old.onclose = null; old.close(); } catch (e) {} sockets.delete(s.id); }
    ws = null;
  }
  connectSession(s);
  // The session you left keeps its socket: if a turn is running there, it
  // keeps streaming into its own transcript in the background. Idle sockets
  // are closed by the reaper, not on every switch.
}

// background stream events for a non-active session, arriving on that
// session's own socket: keep its transcript alive without touching the
// active session's view. The socket is a subscriber of the session's stream
// for as long as it is open, so a turn started anywhere (this tab, another
// tab, another device) streams here too.
function handleBackground(m, s) {
  if (m.type === 'state_delta') {
    // The busy mark is the server's truth about this session; keeping it
    // here is what stops the idle-socket reaper from closing the transport
    // of a session that is working somewhere else.
    if (m.busy != null) { s._busy = !!m.busy; renderSessionList(); }
    return;
  }
  if (m.type === 'user_message') {
    // The same row, for the same reason, in a session that is not on screen:
    // without it mk() finds an assistant row last and appends the new turn to
    // the old bubble. mk() starts a fresh one once the user row is there.
    s.messages.push({ role: 'user', content: m.text || '', origin: m.origin, ts: m.ts });
    persist();
    return;
  }
  const mk = () => {
    let last = s.messages[s.messages.length - 1];
    if (!last || last.role !== 'assistant') {
      last = { role: 'assistant', content: '', reason: '', tools: [], ts: nowTs() };
      s.messages.push(last);
    }
    return last;
  };
  if (m.type === 'text') {
    mk().content += m.delta;
    persist();
  } else if (m.type === 'reason') {
    const a = mk(); a.reason = (a.reason || '') + (m.delta || '');
  } else if (m.type === 'tool_start') {
    mk().tools.push({ id: m.id, name: m.name, args: m.args });
  } else if (m.type === 'tool_end') {
    const a = mk();
    const t = (a.tools || []).find(t => t.id === m.id);
    if (t) { t.result = m.result; t.is_error = m.is_error; }
  } else if (m.type === 'done' || m.type === 'proc_exit') {
    s._busy = false;
    persist();
    renderSessionList();       // its indicator leaves the working state
  }
}

function scheduleReconnect() {
  clearTimeout(reconnectTimer);
  reconnectTimer = setTimeout(() => { if (cur()) connect(); }, 1200);
}

// Idle-socket reaper. Sockets are kept for sessions that are busy or were
// recently active; everything else is closed after a grace period, so a long
// session list cannot accumulate one live transport per row. The active
// session's socket is never reaped.
const SOCKET_IDLE_MS = 30000;
setInterval(() => {
  for (const [sid, sock] of sockets) {
    if (sid === activeId || sock.readyState !== 1) continue;
    const s = sessions.find(x => x.id === sid);
    if (s && s._busy) continue;          // a working session keeps its transport
    if (Date.now() - (s && s._lastActive || 0) < SOCKET_IDLE_MS) continue;
    try { sock.onclose = null; sock.close(); } catch (e) {}
    sockets.delete(sid);
  }
}, 10000).unref?.();

function setConn(txt) { $('#connHint').textContent = txt; }
function showBootDot(on) { $('#connHint').classList.toggle('booting', on); }
function flushPending() {
  if (pendingSend && ws && ws.readyState === 1) {
    ws.send(pendingSend);
    pendingSend = null;
  }
}

// The one card this view may write into for the turn in flight. Held by
// send(), by renderTranscript() for a session that is mid-turn, and by nothing
// else: a bubble that merely happens to be the last assistant row on screen
// belongs to a turn that already ended.
function setOpenCard(s, msg, bodyEl) {
  const wrap = bodyEl && bodyEl.closest('.msg');
  if (wrap) openCard = { sid: s.id, msg, el: wrap };
  return bodyEl;
}

// The card the turn in flight owns, if this view still holds it: same session,
// still the last row of the transcript, still in the document.
function heldCard(s) {
  if (!openCard || openCard.sid !== s.id) return null;
  if (s.messages[s.messages.length - 1] !== openCard.msg) return null;
  if (!openCard.el || !openCard.el.isConnected) return null;
  return openCard;
}

// re-attach to an assistant response still streaming in this session
function resumeLiveStream() {
  const s = cur();
  if (!s || streaming) return;
  emptyState.style.display = 'none';
  const held = heldCard(s);
  if (held) {
    // renderTranscript (or send) already drew this turn's card, partial and
    // all; re-arming it is what keeps a reconnect from splitting one answer
    // across two bubbles.
    streaming = { msg: held.msg, el: held.el.querySelector('.msg-body-inner') };
    openWork(streaming.el);
    setBusy(true);
    return;
  }
  // Nothing of ours is open, so this turn starts a fresh card. Reusing the
  // previous turn's row is the bug this function used to have.
  const row = { role: 'assistant', content: '', reason: '', tools: [], ts: nowTs() };
  s.messages.push(row);
  const body = setOpenCard(s, row,
    appendMsg('assistant', '', null, row.ts, s.messages.indexOf(row)));
  streaming = { msg: row, el: body };
  openWork(body);
  setBusy(true);
}

// ── the busy-session queue ────────────────────────────────────────────
// What waits for this session, painted from the server's `queue` events and
// from GET /api/sessions/{id}/queue on first paint. The dock is the message's
// home while it waits: it is NOT echoed into the transcript, because a queued
// prompt has not been said yet - the turn that runs it draws its own row, the
// same row any prompt draws. One delegated listener for the whole dock,
// because the list grows with typing and a listener per row is the mistake
// this file's own weight rule exists to prevent.
const queueDock = $('#queueDock'), qdList = $('#qdList'), qdCount = $('#qdCount');
const queueBtn = $('#queueBtn');
let queueItems = [];        // what waits, oldest first
let queueEnabled = false;   // the server's switch, read from its own reply

function renderQueueDock(items) {
  if (Array.isArray(items)) queueItems = items;
  if (qdCount) {
    qdCount.textContent = queueItems.length
      ? `${queueItems.length} waiting` : '';
  }
  if (queueDock) queueDock.hidden = !queueItems.length;
  if (queueBtn) queueBtn.hidden = !(busy && queueEnabled);
  if (!qdList) return;
  qdList.innerHTML = queueItems.map((q, i) => `
    <li class="qd-row" data-qid="${esc(q.id)}">
      <span class="qd-text">${esc(q.text)}</span>
      <button class="qd-act" data-q="front" ${i ? '' : 'disabled'}
        title="Run this one next">next</button>
      <button class="qd-act" data-q="send"
        title="Run this now, or next if a turn is running">send now</button>
      <button class="qd-act qd-x" data-q="cancel" title="Drop this message">drop</button>
    </li>`).join('');
}

function queueAction(action, id) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'queue_' + action, id }));
  else toast('Not connected', true);
}

// First paint of the dock, and the switch's truth: the server answers whether
// queueing is on, so the composer never offers a button that would be refused.
function fetchQueue() {
  const s = cur();
  if (!s) { renderQueueDock([]); return; }
  fetch(`/api/sessions/${encodeURIComponent(s.id)}/queue`)
    .then(r => r.json())
    .then(d => {
      queueEnabled = !!(d && d.enabled);
      renderQueueDock((d && d.items) || []);
    })
    .catch(() => {});
}

if (qdList) qdList.addEventListener('click', (e) => {
  const btn = e.target.closest('.qd-act');
  if (!btn || btn.disabled) return;
  const row = btn.closest('.qd-row');
  if (row) queueAction(btn.dataset.q, row.dataset.qid);
});

if (queueBtn) queueBtn.addEventListener('click', () => {
  const text = (inputEl.value || '').trim();
  if (!text) return;
  const imgs = drainAttachments();
  if (!ws || ws.readyState !== 1) { toast('Not connected', true); return; }
  // A prompt, not a new kind of message: the server is the one that knows the
  // session is busy, and its queue is the answer it gives when it is.
  ws.send(JSON.stringify({ type: 'prompt', message: text,
                           images: imgs.length ? imgs : undefined }));
  inputEl.value = ''; inputEl.style.height = 'auto';
  toast('Queued for after this turn');
});

// A user row ends the previous turn's claim on the view. `armed` is the card
// that was open when the row arrived: if it sits before this row in the
// transcript it belongs to the turn this prompt follows, so it stops receiving
// text, and if it never got any content it is a stray this view opened on a
// busy signal that arrived too early and it comes out of both the list and the
// page.
function rebaseOnUserRow(s, armed) {
  if (!armed) return;
  const at = s.messages.indexOf(armed.msg);
  // Always released, whatever position it holds: this window has already
  // returned for a prompt it typed itself, so a user row reaching here came
  // from somewhere else and starts a turn whose card does not exist yet.
  streaming = null;
  if (openCard && openCard.msg === armed.msg) openCard = null;
  const empty = !armed.msg.content && !armed.msg.reason
    && !(armed.msg.tools || []).length;
  if (!empty || at < 0) return;    // real text, or not in this transcript: leave it
  s.messages.splice(at, 1);
  const el = armed.el && armed.el.closest('.msg');
  if (el) el.remove();
}

function handle(m) {
  switch (m.type) {
    case 'hello':
      if (m.starting) {
        showBootDot(true);
      } else {
        flushPending();
      }
      sessionStarting = !!m.starting;
      // The verifier's answer on a fresh socket: hello carries the session's
      // live state, and a turn that survived a reconnect (server restart, or
      // the socket being reaped and reopened) must re-arm the composer.
      if (m.busy && !streaming) resumeLiveStream();
      if (m.usage) {
        const s = cur();
        if (s) s.usage = m.usage;
        renderTokMeter();
      }
      if (m.model) {
        const s = cur();
        if (s) { s.model = m.model; renderModelPickers(); renderModelChip(); }
      }
      if (m.workdir) { const s = cur(); if (s) s.workdir = m.workdir; }
      // Plan mode's live state arrives on the same hello that carries busy,
      // because it has the same problem: the strip is drawn from events, and a
      // socket that was not open missed them. The server holds the plan by
      // session id, so it can answer this question for any session, including
      // one nobody is watching.
      restorePlanStrip(m.plan || null);
      if (m.thinking) {
        const s = cur();
        if (s && s.thinking !== m.thinking) { s.thinking = m.thinking; persist(); }
        renderThinkSelect();
      }
      if (m.allowed_tools != null || m.excluded_tools != null || m.permission_mode != null) {
        const s = cur();
        if (s) {
          if (m.allowed_tools != null) s.allowed_tools = m.allowed_tools;
          if (m.excluded_tools != null) s.excluded_tools = m.excluded_tools;
          if (m.permission_mode != null) s.permission_mode = m.permission_mode;
        }
      }
      // The state verifier, client side: a busy delta is the session's live
      // state, not a suggestion. It re-arms the composer when a turn is
      // running (switch-back, reconnect), and an explicit not-busy delta
      // clears it, this is the "off" that used to be invisible.
      if (m.busy != null) {
        if (m.busy) {
          if (!streaming) resumeLiveStream();
        } else {
          endStreamQuiet();
        }
      }
      if (m.busy && !m.starting && !streaming) resumeLiveStream();
      // The dock reads its own route rather than riding the hello: a window that
      // reconnects mid-turn, or opens a session that already has messages
      // waiting, must paint the line from the server's answer, not from a copy
      // this window kept from before the socket died.
      fetchQueue();
      if (m.assistantBusy != null && window.TacitAssistant && window.TacitAssistant.setExternalBusy) {
        window.TacitAssistant.setExternalBusy(m.assistantBusy);
      }
      break;
    case 'session_ready':
      sessionStarting = false;
      showBootDot(false);
      flushPending();
      if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'get_state' }));
      break;
    case 'respawned':
      break;
    case 'truncated': {
      // server rewound the transcript; mirror it locally and continue from
      // the edited message
      const pe = pendingEdit;
      clearTimeout(editAckTimer);
      pendingEdit = null;
      const s = cur();
      if (!pe || !s || pe.sid !== s.id || pe.userTurnIndex !== m.userTurnIndex) break;
      if (Number.isFinite(m.rev)) s.rev = m.rev;
      let seen = -1, cut = -1;
      for (let i = 0; i < s.messages.length; i++) {
        if (s.messages[i].role === 'user') { seen++; if (seen === pe.userTurnIndex) { cut = i; break; } }
      }
      if (cut >= 0) s.messages = s.messages.slice(0, cut);
      endStreamQuiet();
      renderTranscript(s);
      renderSessionList();
      persist();
      send(pe.text);   // continue the session from the edited message
      break;
    }
    case 'truncate_failed':
      clearTimeout(editAckTimer);
      pendingEdit = null;
      toast('Edit failed: ' + (m.error || 'unknown'), true);
      { const s = cur(); if (s) renderTranscript(s); }
      break;
    case 'replay':
      // Stage 3.6: a hello that landed mid-turn carried the turn's events so
      // far. The model's last assistant message may already hold text that
      // handleBackground accumulated from the other socket, so the bubble is
      // rebuilt from the replay itself; the replay is authoritative, and the
      // result is idempotent no matter what the background path had added.
      {
        const s = cur();
        if (!s || !Array.isArray(m.events)) break;
        endStreamQuiet();
        if (s.messages.length && s.messages[s.messages.length - 1].role === 'assistant') {
          s.messages.pop();
        }
        const mk = () => {
          let last = s.messages[s.messages.length - 1];
          if (!last || last.role !== 'assistant') {
            last = { role: 'assistant', content: '', reason: '', tools: [], ts: nowTs() };
            s.messages.push(last);
          }
          return last;
        };
        for (const ev of m.events) {
          if (ev.type === 'text') mk().content += ev.delta || '';
          else if (ev.type === 'reason') { const a = mk(); a.reason = (a.reason || '') + (ev.delta || ''); }
          else if (ev.type === 'tool_start') mk().tools.push({ id: ev.id, name: ev.name, args: ev.args });
          else if (ev.type === 'tool_end') {
            const a = mk();
            const t = (a.tools || []).find(t => t.id === ev.id);
            if (t) { t.result = ev.result; t.is_error = ev.is_error; }
          }
        }
        persist();
        // A non-empty replay is the turn saying it is still running: paint it and
        // record the trailing card as the one this turn owns, whatever the state
        // poll has to say about `busy` three seconds from now.
        renderTranscript(s, m.events.length > 0);
        if (busy) resumeLiveStream();
      }
      break;
    case 'compacting':
      // A compaction started or finished in this session, from anywhere: the
      // turn's own fold, the one a turn start runs, or the ⋮ menu. The meter
      // pulses and the composer shuts while it is true.
      if (!m.sid || m.sid === activeId) setCompacting(m.on);
      break;
    case 'queue':
      // The dock's whole state in one event, so a replay lands on the truth
      // rather than on a delta that arrived while this window was closed.
      if (m.enabled != null) queueEnabled = !!m.enabled;
      renderQueueDock(m.items || []);
      if (m.ok === false && m.action) toast(`could not ${m.action} the queued message. It stays in the queue, so try again`, true);
      break;

    case 'state_delta':
      {
        const s = cur();
        if (!s) break;
        if (m.name && !s.namedByUser) { s.title = m.name; renderSessionList(); persist(); if (s.id === activeId) $('#topTitle').textContent = m.name; }
        if (m.model) { s.model = m.model; renderModelPickers(); renderModelChip(); persist(); }
        if (m.thinking) { s.thinking = m.thinking; renderThinkSelect(); persist(); }
        if (m.allowed_tools != null) s.allowed_tools = m.allowed_tools;
        if (m.excluded_tools != null) s.excluded_tools = m.excluded_tools;
        if (m.permission_mode != null) s.permission_mode = m.permission_mode;
        // The state verifier, viewer side: a turn started anywhere (this
        // tab, another tab, another device) arms this view's streaming, and
        // its end quiets it. The stream was always the session's; the view
        // just follows it now.
        if (m.busy != null) {
          if (m.busy) { if (!streaming) resumeLiveStream(); }
          else endStreamQuiet();
        }
      }
      break;
    case 'user_message': {
      // A row the server appended to the transcript. This window draws the
      // person's own prompt the instant they press Enter, so that one is
      // matched against the local echo and dropped rather than drawn twice,
      // and every other origin (the Send button, the autonomous loop) gets a
      // real row here, which is what stops the turn's deltas being absorbed by
      // the previous assistant bubble.
      const s = cur();
      if (!s) break;
      const echoed = m.origin === 'you' && localEchoes.get(s.id) === (m.text || '');
      localEchoes.delete(s.id);
      if (echoed) break;
      // `ts` comes from the server's row (session_runtime publishes it), not from
      // this window's clock, so a prompt typed in another tab shows when it was
      // actually sent.
      // A user row always starts a new agent card. Whatever was open belongs to
      // the turn this prompt follows; the server marks the session busy before
      // the prompt reaches the transcript, so a view that armed itself on that
      // signal is holding the previous turn's card, not this one's.
      rebaseOnUserRow(s, streaming);
      s.messages.push({ role: 'user', content: m.text || '', origin: m.origin, ts: m.ts });
      persist();
      appendMsg('user', m.text || '', m.origin, m.ts);
      // A fresh assistant bubble for the turn this prompt started.
      ensureStreamingBubble();
      break;
    }
    case 'text_reset':
      // The harness discarded a round whose stream died before it executed
      // anything. Its words come off the card too, or the resent attempt would
      // splice two versions of one step into a single answer.
      if (streaming) {
        const c = streaming.el.querySelector('.msg-content');
        const r = streaming.el.querySelector('.reason-body');
        if (c) { c._raw = ''; c._dirty = true; c.textContent = ''; }
        if (r) { r.textContent = ''; }
        streaming.msg.content = '';
        streaming.msg.reason = '';
        scheduleStreamPaint();
      }
      break;

    case 'text':
      // Self-heal, the same guard 'reason' already had: a delta that arrives
      // with no card open used to be dropped on the floor, and the turn looked
      // like it had said nothing.
      if (!streaming) ensureStreamingBubble();
      if (streaming) { streaming.msg.content += m.delta; appendText(m.delta); }
      if (window.TacitBrain && window.TacitBrain.tick) window.TacitBrain.tick();
      break;
    case 'reason':
      if (!streaming) ensureStreamingBubble();
      if (streaming) {
        streaming.msg.reason = (streaming.msg.reason || '') + m.delta;
      if (window.TacitBrain && window.TacitBrain.tick) window.TacitBrain.tick();
        appendReason(m.delta);
      }
      break;
    case 'tool_start':
      if (!streaming) ensureStreamingBubble();
      if (streaming) { addToolCard(m); streaming.msg.tools.push({ id: m.id, name: m.name, args: m.args }); }
      if (window.TacitBrain && window.TacitBrain.tick) window.TacitBrain.tick();
      // a tasks call can add items, so the strip is scheduled on the start
      // as well as refreshed on the end
      if (m.name === 'tasks') scheduleTaskStrip();
      // A delegation launch is invisible in the transcript (the sub-agent's
      // calls never reach it), so the panel that shows the work in flight
      // opens itself here, before the first delegation_activity arrives.
      if (window.TacitDelegation && window.TacitDelegation.maybeLaunch) {
        window.TacitDelegation.maybeLaunch(m.name);
      }
      break;
    case 'tool_progress':
      // Live tail of a command that is still running. Deliberately NOT pushed
      // into streaming.msg.tools: that array is the transcript's tool list, and
      // a progress chunk is not a result the model ever saw. Nothing here is
      // saved; reload the session and the card shows the finished result.
      progressToolCard(m);
      break;
    case 'tool_end':
      finishToolCard(m);
      if (streaming) {
        const t = streaming.msg.tools.find(t => t.id === m.id);
        if (t) { t.result = m.result; t.is_error = m.is_error; }
        if (window.TacitBrain && window.TacitBrain.tick) window.TacitBrain.tick();
      }
      refreshTaskStrip();
      break;
    case 'done':
      endStream();
      break;
    case 'plan_status':
      renderPlanStatus(m);
      break;
    case 'plan_questions':
      renderPlanQuestions(m.questions || []);
      break;
    case 'plan_ready':
      planLive = false;
      setBusy(false);
      renderPlanReady(m.plan || '');
      break;
    case 'plan_approved':
      if (m.saved) renderPlanApproved(m);
      else { hidePlanStrip(); toast(m.message || 'Plan not saved', true); }
      break;
    case 'steer_state':
      if (m.state === 'applied') toast('Steer applied');
      else if (m.state === 'dropped') toast('Steer dropped', true);
      break;
    case 'agent_settled':
      // steer / follow_up queued in the agent
      if (m.message || m.promptId) toast('Steer queued');
      break;
    case 'usage':
      {
        // per-session token/context meter update (sid-scoped broadcast)
        const target = sessions.find(x => x.id === m.sid) || cur();
        if (target) {
          target.usage = { tokens: m.tokens || {}, context: m.context || {},
                           compacting: !!m.compacting, speed: m.speed || 0 };
          if (target.id === activeId) {
            renderTokMeter();
            // A call just reported, so nothing is folding: the flag is cleared
            // from the provider's own event rather than a second signal.
            setCompacting(m.compacting);
          }
        }
      }
      break;
    case 'queue_update':
      // no such message is emitted today, but if one ever carries stats fields
      // it renders through the same path as get_session_stats
      if (m.totalMessages != null || m.toolCalls != null || (m.tokens || {}).total != null) {
        applySessionStats(m);
      }
      break;
    case 'rpc_response':
      handleRpcResponse(m);
      break;
    case 'notify':
      // A cost warning and a compaction notice are not the same kind of thing as
      // ordinary chatter. The governor's warnings are the ones worth noticing
      // while a turn is still running, so they get the emphatic toast.
      toast(m.message, m.level === 'warn');
      // ...and, under its own switch, a chime that does not require the toast to
      // be read. Every warn mark rings (50%, 75%, 90%): whether three chimes in
      // one turn is too many is a listening judgement, recorded as one.
      if (m.level === 'warn') chime('warn');
      break;

    case 'autonomy_cycle':
      // A launched autonomous cycle. Deliberately no toast: the loop can run for
      // hours, and a banner every cycle is noise the tick does not need; the
      // point of the sound is that you hear it without looking at the tab.
      chime('tick');
      break;
    case 'log':
      // raw agent stderr; surface only when clearly an error
      if (/error|failed|refused|not found/i.test(m.line) && !streaming) toast(m.line, true);
      break;
    case 'error':
      // The turn's engine failed. Until now this event had no case: it fell
      // through to the assistant-prefix default and the browser showed
      // nothing while the agent said the turn could not go on.
      turnFailed = true;
      toast('Turn error: ' + (m.message || 'unknown'), true);
      break;
    case 'proc_exit':
      if (busy) endStream();
      break;
    case 'fatal':
      turnFailed = true;
      endStream();
      toast('Fatal: ' + m.error, true);
      break;
    case 'delegation_activity':
      // Sub-agent and research activity: the panel's job, never the transcript's.
      if (window.TacitDelegation && window.TacitDelegation.handle) {
        window.TacitDelegation.handle(m);
      }
      break;
    case 'brain_written':
      // The write returned the record rows as they now stand, so this window takes
      // them instead of refetching: no guess about what changed. Mid-turn it only
      // swaps the model's copy, because the live bubble is still receiving events.
      if (window.Tacit.reloadTranscript(m.messages) && !streaming) {
        renderTranscript(cur());
        renderTokMeter();
        persist();
      }
      if (window.TacitBrain && window.TacitBrain.refresh) window.TacitBrain.refresh(true);
      break;
    default:
      // The side assistant owns its own events; it must never touch the main
      // conversation's streaming state.
      if (m && typeof m.type === 'string' && m.type.indexOf('assistant') === 0
          && window.TacitAssistant && window.TacitAssistant.handle) {
        window.TacitAssistant.handle(m);
      }
      break;
  }
}

// ── sending ──────────────────────────────────────────────────────────
// The prompt this window has already echoed into its own transcript. The
// server publishes every row it appends (including the ones this window
// typed), so the echo is matched and skipped instead of drawn twice. A Map
// rather than a field on the session, because sessions go to localStorage.
const localEchoes = new Map();   // sid -> text

function send(text) {
  if (compacting) {
    // Not a queue, not a steer: the fold is rewriting the transcript this prompt
    // would be appended to. Wait for it, then send.
    toast('Compacting this session\'s context. Try again in a moment', true);
    return;
  }
  text = (text || '').trim();
  if (!text && !attachments.length) return;
  if (busy && !planLive) {
    // a turn is running → steer it at its next step instead of dropping the message.
    if (ws && ws.readyState === 1) {
      const imgs = drainAttachments();
      ws.send(JSON.stringify({ type: 'steer', message: text, images: imgs }));
      const s = cur();
      const sent = nowTs();
      if (s) { s.messages.push({ role: 'user', content: text + (imgs.length ? ` · ${imgs.length} image(s)` : ''), ts: sent }); persist(); renderSessionList(); }
      appendMsg('user', text, null, sent);
      toast('Steering the running turn');
      return;
    }
  }
  if (busy && planLive) { toast('Plan mode is running. Wait for it or press Stop'); return; }
  const s = cur();
  if (!s) { toast('Press New session to start one'); return; }
  if (wsDead || !ws || ws.readyState !== 1) { connect(); toast('Reconnecting. Your message will send once the link is up'); }
  if (sessionStarting) toast('Agent is booting. Message queued, it will fire the moment it is ready');

  emptyState.style.display = 'none';
  const imgs = drainAttachments();
  localEchoes.set(s.id, text);   // the server will publish this row too
  const sent = nowTs();
  s.messages.push({ role: 'user', content: text + (imgs.length ? ` · ${imgs.length} image(s)` : ''), ts: sent });
  s.messages.push({ role: 'assistant', content: '', reason: '', tools: [], ts: sent });
  // Index this turn's first assistant row while it is being created. The backend
  // stamps a snapshot with the number of stored rows at the moment it takes one
  // (agent._turn_msg_index), which is this same row, so the two agree without
  // either side asking the other.
  const at = s.messages.length - 1;
  if (s.title === 'New session' && !s.namedByUser) s.title = autoTitle(text);
  renderSessionList();
  renderModelChip();
  persist();

  appendMsg('user', text, null, sent, at - 1);
  const el = appendMsg('assistant', '', null, sent, at);
  // Work is visible while it is happening and folded once it is not. A turn you
  // cannot see running looks hung, which is the opposite failure from the one this
  // mode exists to fix, so the fold starts open and `endStream` closes it.
  openWork(el);
  streaming = { msg: s.messages[s.messages.length - 1], el };
  // This bubble is this turn's card. Recorded here so a busy signal that
  // arrives after a stale idle report re-arms it rather than opening a second
  // one, and so the turn that ends can let go of it.
  setOpenCard(s, s.messages[at], el);
  setBusy(true);
  markActiveSessionState('busy');

  let payload;
  if (planModeOn) {
    planLive = true;
    payload = JSON.stringify({ type: 'prompt', message: text, plan: true });
    renderPlanStatus({ phase: 'decomposing', detail: 'starting plan mode…', explorers: [] });
    setPlanMode(false);
  } else {
    payload = JSON.stringify({ type: 'prompt', message: text, images: imgs.length ? imgs : undefined });
  }
  if (ws && ws.readyState === 1) ws.send(payload);
  else { pendingSend = payload; toast('Waiting for connection…'); }
}

// base64 image payloads, shaped {type:'image', data, mimeType}
function drainAttachments() {
  const out = attachments.map(a => ({ type: 'image', data: a.data, mimeType: a.mimeType }));
  attachments = [];
  renderAttachRow();
  return out;
}

function setBusy(b) {
  busy = b;
  if (b) turnFailed = false;   // a fresh turn, a clean slate for the chime
  // the send button stays available while the agent runs; sending then
  // steers/interrupts the running turn instead of starting a new one.
  stopBtn.hidden = !b;
  sendBtn.classList.toggle('steer', b);
  sendBtn.title = b ? 'Steer the running turn (Enter)' : 'Send (Enter)';
  document.body.classList.toggle('busy', b);
  refreshPlaceholder();
  updateSteerHint();
  // The Queue button belongs to a running turn and to a session whose queueing
  // is switched on; both facts are re-read here rather than assumed at load.
  renderQueueDock();
}

function refreshPlaceholder() {
  inputEl.placeholder = compacting
    ? 'Compacting this session\'s context…'
    : planModeOn
      ? 'Describe what to plan: research, then questions, then the plan…'
      : busy ? 'Steer the running turn… (Stop ends it)'
             : 'Message Tacit…';
}

function setCompacting(on) {
  const next = !!on;
  if (next === compacting) return;
  compacting = next;
  // The composer goes shut, not merely quiet: the server claims the session for
  // the fold too, so a second window cannot start a turn on top of it either.
  inputEl.disabled = compacting;
  document.body.classList.toggle('compacting', compacting);
  renderTokMeter();
  refreshPlaceholder();
}

function updateSteerHint() {
  const h = $('#steerHint');
  if (!h) return;
  h.hidden = !(busy && !planLive);
  // Said only while it is true: Enter steers, and the Queue button is the way
  // to ask for the message to wait instead.
  if (!h.hidden) {
    h.textContent = queueEnabled
      ? ' · typing now steers the running turn · Queue holds a message for after it'
      : ' · typing now steers the running turn';
  }
}

// Make sure an assistant bubble exists even if reason/text arrives before send().
// One implementation with resumeLiveStream(), on purpose: this used to fall back
// on "the last row, if it is an assistant row", which after a turn has ended is
// the previous turn's row, and on "otherwise append a bubble", which never
// recorded which bubble the turn owned. Both of those are the question
// resumeLiveStream() now answers in one place.
function ensureStreamingBubble() {
  resumeLiveStream();
}

// ── turn sounds ────────────────────────────────────────────────────
// Synthesised rather than an asset file: nothing to ship, nothing to
// download, no codec, and it is quiet by construction. Two short notes say
// "the work finished" without demanding to be looked at; the case the sound
// exists for is the tab in the background. Gated on a server preference, so
// every device pointed at this install agrees about whether it makes a noise.
//
// Two switches, because the two kinds of sound make different promises.
// `turnSound` is the end of work someone is waiting for, so it can be on by
// default. `alertSound` covers things that fire *while* work runs; a budget
// warning, one tick per cycle of a loop that can run for hours unattended,
// and starts silent: a sound that repeats by itself is the kind a person
// reaches for the mute on.
let turnSoundOn = true;
let alertSoundOn = false;
let audioCtx = null;
let turnFailed = false;   // set by an error/fatal event, read by the chime

// The tunable part, in one table, and the only place to change any of it. The four
// are separated by construction, not by luck: two rising/falling contours against
// each other, a single note for the tick, and each pair landing in a different
// register, so a chime is identifiable without seeing the tab.
//
// They were written blind, this environment has no ears, and they stay unverified
// until someone listens. Settings > Tools now has an audition button that plays all
// four past both switches for exactly that reason, so the person who can hear them
// is the one who decides, not the person who read the source.
const CHIME_NOTES = {
  done: [523, 784],     // C5 -> G5, rising: the turn finished
  error: [392, 262],    // G4 -> C4, falling: it ended on an error
  warn: [659, 523],     // E5 -> C5, a drop: still running, and not going well
  tick: [880],          // one soft A5: a new autonomous cycle started
};

// The kinds the mid-turn switch governs. 'done'/'error' answer to the master.
const ALERT_KINDS = new Set(['warn', 'tick']);

async function loadSoundPref() {
  try {
    const r = await fetch('/api/harness/sound');
    const d = await r.json();
    turnSoundOn = d.turn_sound !== false;
    alertSoundOn = d.alert_sound === true;   // silent unless the server says on
  } catch (e) { /* offline: keep the default */ }
}

// The synthesis alone, with no opinion about the switches. `chime` gates and then
// calls this; the Settings audition calls it directly, because you clicked to hear
// a sound and a mute preference must not swallow the thing that answers the click.
function tone(notes, peak) {
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return;
  audioCtx = audioCtx || new AC();
  // A context created before the first gesture starts suspended; a turn can
  // end while nobody has clicked in this tab yet, so resume and let it fail
  // quietly rather than throw inside a stream handler.
  if (audioCtx.state === 'suspended') audioCtx.resume();
  const t0 = audioCtx.currentTime + 0.02;
  notes.forEach((freq, i) => {
    const osc = audioCtx.createOscillator();
    const gain = audioCtx.createGain();
    osc.type = 'sine';
    osc.frequency.value = freq;
    const at = t0 + i * 0.11;
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(peak, at + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.22);
    osc.connect(gain);
    gain.connect(audioCtx.destination);
    osc.start(at);
    osc.stop(at + 0.25);
  });
}

function chime(kind) {
  if (!turnSoundOn) return;                              // master switch
  if (ALERT_KINDS.has(kind) && !alertSoundOn) return;     // mid-turn sounds are opted into
  try {
    const notes = CHIME_NOTES[kind];
    if (!notes) return;            // an unknown kind is silence, not a thrown error
    // The tick is one soft mark that says "a cycle started" and then gets out of
    // the way; the rest are calls to look at the screen.
    tone(notes, kind === 'tick' ? 0.02 : 0.05);
  } catch (e) { /* audio is never worth an error banner */ }
}

// Play all four, in order, spaced so four chimes do not arrive as one smear.
// Deliberately ignores both switches, this is the listening pass the table above
// has been waiting for. Returns the count so the panel can say what it played.
function previewChimes() {
  ['done', 'error', 'warn', 'tick'].forEach((kind, i) => {
    setTimeout(() => {
      try { tone(CHIME_NOTES[kind], kind === 'tick' ? 0.02 : 0.05); } catch (e) {}
    }, i * 750);
  });
  return 4;
}

// The row this window is streaming and the record cannot have yet: the step in flight,
// with the tool calls it made and the results that came back. The Brain Surgeon panel
// shows it under the transcript so the conversation looks written as it happens; the row
// becomes a record row when the step lands, and the panel stops showing it twice.
function liveRows() {
  if (!streaming || !streaming.msg) return [];
  const m = streaming.msg;
  const tools = m.tools || [];
  const out = [{
    role: 'assistant',
    content: m.content || '',
    reasoning: m.reason || '',
    tool_calls: tools.map((t) => ({ id: t.id, name: t.name,
                                    arguments: JSON.stringify(t.args || {}) })),
  }];
  tools.forEach((t) => {
    // A tool that has answered is a transcript row the model will see; one still
    // running is not, so it stays out of the tail rather than appearing twice.
    if (t.result != null && t.result !== '') {
      out.push({ role: 'tool', tool_call_id: t.id, content: String(t.result) });
    }
  });
  return out;
}

function endStream() {
  // The turn's rows are in the record now, so the panel drops its streamed tail and
  // re-reads the transcript. A closed panel does nothing: the fetch is the panel's.
  if (window.TacitBrain && window.TacitBrain.turnEnded) window.TacitBrain.turnEnded();
  const ranHere = !!streaming;
  if (streaming) {
    // flush any unthrottled tail content (rAF may still be pending)
    const cc = streaming.el.querySelector('.msg-content');
    if (cc && cc._dirty) { cc._dirty = false; paintReply(streaming.el); }
    const el = streaming.el.closest('.msg');
    if (el) el.classList.remove('streaming');
    // The turn is finished, so the working has nothing left to show and the report
    // is the only thing that should still be occupying the screen. This is the
    // whole point of the mode, and it is the one moment that makes it a view
    // rather than a second copy of the same text.
    closeWork(streaming.el);
    const blk = streaming.el.querySelector('.reason-block');
    if (blk) {
      if (streaming.msg.reason) {
        blk.classList.remove('open');   // collapsed again: the trace must not bury the answer
        blk.querySelector('.reason-toggle').textContent = 'thought process';
      } else {
        blk.remove();   // nothing was ever thought; drop the empty pill
      }
    }
    if (!streaming.msg.content && !streaming.msg.tools.length) {
      streaming.msg.content = '(empty response)';
      const c = streaming.el.querySelector('.msg-content');
      if (c) { c._raw = '(empty response)'; paintReply(streaming.el); }
    }
  }
  streaming = null;
  // After the release, not before: while `streaming` is set the question is still
  // being written, and a live option would send an answer to a turn in flight.
  markAskActive();
  // The turn is over, so nothing owns a card any more. This is the line that
  // keeps the next turn off the previous answer: until the card is released
  // here, `resumeLiveStream()` treats it as still open.
  openCard = null;
  setBusy(false);
  markActiveSessionState('idle');
  // The chime belongs to a turn that really ended in this view (ranHere), not
  // to a quiet re-arm after a session switch. A turn that ended on an error
  // gets the lower two-note; a finished one the rising pair.
  if (ranHere) chime(turnFailed ? 'error' : 'done');
  turnFailed = false;
  persist();
  // The undo point this turn took appears without a reload: the snapshot was
  // written mid-turn, so the directory only now has a row to match this bubble's
  // index against.
  const ended = cur();
  if (ended) decorateSnapshots(ended.id);
}

function stop() {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'abort' }));
  toast('Abort requested');
}

// ── rendering ────────────────────────────────────────────────────────
// Who was actually at the keyboard. The agent sees a plain user row either
// way, these tags exist so the person can tell their own words from one the
// Assistant sent, and never mistake an autonomous prompt for something they
// typed and forgot.
const MSG_TAGS = { assistant: 'Assistant', autonomous: 'Autonomous-Mode' };

// ── the transcript's clock ───────────────────────────────────────────
// `ts` is epoch seconds, written by store.append (store.py:154) and carried on
// every row registry() serves. It is formatted here, at display, and never
// stored localised: a string with one machine's timezone in it would end up in
// the record, in the markdown export, and in front of the model. HH:MM only --
// a date on every row is noise, and the full stamp is on title=.
function timeOf(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  if (isNaN(d.getTime())) return '';
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

// No ts, no element. A time is never invented for a row that has none: that
// covers everything written before the field existed and anything that arrived
// through merge(), where the client's own rows replace the server's.
function timeHtml(ts) {
  const t = timeOf(ts);
  if (!t) return '';
  const d = new Date(ts * 1000);
  return `<span class="msg-time" title="${esc(d.toLocaleString())}">${t}</span>`;
}

// A row created before the server's copy lands is stamped with this window's
// clock, so the time appears the moment you send rather than on reload. It is a
// fallback, not the truth: the stored row carries the server's `ts`, and a
// reload replaces it.
function nowTs() { return Date.now() / 1000; }

// ── snapshots beside the message that caused them ─────────────────────────
// A snapshot knows which row it belongs to because the backend wrote that index
// beside the copy (extras.py's `.message` marker, set by agent._auto_snapshot
// through _turn_msg_index). It is metadata *about* the message, never content in
// it: the transcript sent to the model and the saved markdown export are
// unchanged. That is the constraint this feature is specified under; a snapshot
// marker must never reach what the model reads or what the person exports.
let snapRows = [];   // this session's snapshots, as /api/snapshots returns them
let snapSeq = 0;     // a slow response must not decorate a newer session

function decorateSnapshots(sid) {
  snapSeq++;
  const mine = snapSeq;
  snapRows = [];
  if (!sid) { paintSnapshotLinks(); return; }
  fetch(`/api/snapshots?session=${encodeURIComponent(sid)}`)
    .then((r) => (r && r.ok ? r.json() : { snapshots: [] }))
    .then((d) => {
      if (mine !== snapSeq) return;              // a newer render already won
      snapRows = (d && d.snapshots) || [];
      paintSnapshotLinks();
    })
    .catch(() => { /* no control beats one that opens nothing */ });
}

// One control per snapshot, on the row that caused it. A snapshot with no marker
// -- the agent's own `snapshot` tool, or anything taken before this existed -- is
// skipped rather than guessed at, and a session with no snapshots paints nothing.
function paintSnapshotLinks() {
  const byMsg = {};
  for (const s of snapRows) {
    if (typeof s.message !== 'number') continue;
    (byMsg[s.message] = byMsg[s.message] || []).push(s);
  }
  messagesEl.querySelectorAll('.msg.assistant[data-msgi]').forEach((el) => {
    // Idempotent: this runs on render *and* at the end of a turn, so a control
    // already on the row would otherwise double on every reload-free turn.
    el.querySelectorAll('.msg-snap').forEach((b) => b.remove());
    const rows = byMsg[el.dataset.msgi];
    if (!rows || !rows.length) return;
    const role = el.querySelector('.msg-role');
    if (!role) return;
    const at = role.querySelector('.msg-time');   // the clock keeps the right edge
    for (const s of rows) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'msg-snap';
      b.dataset.snap = s.name;
      b.textContent = 'snapshot';
      b.title = `${s.name} · ${s.file_count} file(s) · taken before this turn's first edit · opens compare`;
      role.insertBefore(b, at);
    }
  });
}

function appendMsg(role, text, origin, ts, msgi) {
  if (role === 'user') stickToBottom = true;
  const wrap = document.createElement('div');
  wrap.className = `msg ${role}`;
  // The position of the row this bubble draws, on the element itself. Snapshots
  // are linked to a message by exactly that index, so this is where the two
  // coordinate systems meet; nothing else in the renderer needs it.
  if (msgi != null) wrap.dataset.msgi = String(msgi);
  const tag = (role === 'user' && MSG_TAGS[origin])
    ? ` <span class="msg-tag ${origin}">${MSG_TAGS[origin]}</span>` : '';
  wrap.innerHTML = `
    <div class="avatar">${role === 'user' ? 'YOU' : 'TC'}</div>
    <div class="msg-body">
      <div class="msg-role"><span class="msg-role-name">${role === 'user' ? 'You' : 'Tacit'}</span>${tag}${timeHtml(ts)}</div>
      <div class="msg-body-inner"></div>
    </div>`;
  const body = wrap.querySelector('.msg-body-inner');
  if (role === 'assistant') {
    body.innerHTML = reportMode ? WORK_TEMPLATE : REASON_TOOLS_HTML;
    if (reportMode) wrap.classList.add('split');
    // No listener on .reason-toggle: one delegated click handler on messagesEl
    // routes the whole transcript (see `// delegated` below). A listener per row
    // is a listener per message, forever, on the one surface that grows without
    // bound.
  } else {
    body.innerHTML = `<div class="msg-content"></div>`;
    body.querySelector('.msg-content').textContent = text;
    const edit = document.createElement('button');
    edit.className = 'msg-edit';
    edit.title = 'Edit. Rewinds the session to this message and continues from it';
    edit.innerHTML = '<svg viewBox="0 0 24 24" fill="none"><path d="M4 20h4L19.5 8.5a2.12 2.12 0 0 0-3-3L5 17.05V20z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>';
    body.parentElement.appendChild(edit);
  }
  const inner = ensureInner();
  inner.appendChild(wrap);
  scrollBottom();
  return body;
}

function ensureInner() {
  let inner = messagesEl.querySelector('.messages-inner');
  if (!inner) {
    inner = document.createElement('div');
    inner.className = 'messages-inner';
    messagesEl.appendChild(inner);
  }
  return inner;
}

// Deltas can arrive many times per frame; re-render the markdown at most
// once per animation frame and batch the scroll with it.
let streamRaf = 0;
function scheduleStreamPaint() {
  if (streamRaf) return;
  streamRaf = requestAnimationFrame(() => {
    streamRaf = 0;
    if (streaming) {
      const c = streaming.el.querySelector('.msg-content');
      // paintReply, not `md(raw)` into the one node: while the mode is on the raw
      // text is two channels, and the split has to be re-taken on every frame
      // because the marker itself may be the thing that just arrived.
      if (c && c._dirty) { c._dirty = false; paintReply(streaming.el); }
    }
    if (stickToBottom) { messagesEl.scrollTop = messagesEl.scrollHeight; if (jumpBtn) jumpBtn.hidden = true; }
    else if (jumpBtn) jumpBtn.hidden = false;
  });
}

function appendText(delta) {
  const c = streaming.el.querySelector('.msg-content');
  c._raw = (c._raw || '') + delta;
  c._dirty = true;
  scheduleStreamPaint();
}

function appendReason(delta) {
  const r = streaming.el.querySelector('.reason-body');
  r.textContent += delta;
  const blk = r.closest('.reason-block');
  blk.querySelector('.reason-toggle').textContent = 'thinking…';
  blk.classList.add('open');   // arriving trace is visible, not parked in a hidden box
  scheduleStreamPaint();
}

// A question is not a tool result to scroll past. It is the turn handing a
// decision back, so it reads as a question and its options are one click from
// being the answer. Only the newest one is live: answering a question three turns
// old would send text nobody was waiting for.
function paintAsk(card, args) {
  card.className = 'tool-card ask';
  const a = args || {};
  const opts = Array.isArray(a.options) ? a.options : [];
  card.innerHTML = `
    <div class="tool-head"><span class="tool-badge">ask</span><span class="tool-args">a question for you</span></div>
    <div class="ask-body">
      <div class="ask-q"></div>
      <div class="ask-opts"></div>
      <div class="ask-hint">Pick one, or type your own answer below.</div>
    </div>`;
  card.querySelector('.ask-q').textContent = String(a.question || '');
  const box = card.querySelector('.ask-opts');
  const live = () => card.classList.contains('ask-live') && !streaming;
  opts.slice(0, 6).forEach((o) => {
    const b = document.createElement('button');
    b.className = 'ask-opt';
    b.type = 'button';
    b.textContent = String(o);
    b.addEventListener('click', () => {
      if (!live()) return;
      // Picking an answer IS sending it: no typing, no second press.
      card.classList.remove('ask-live');
      send(String(o));
    });
    box.appendChild(b);
  });
  // Always one more option than the model offered. A question with three colours
  // gets four buttons, because the answer the person wants may be none of them,
  // and a card that only offers the model's guesses is a cage.
  const other = document.createElement('button');
  other.className = 'ask-opt ask-other';
  other.type = 'button';
  other.textContent = 'Something else…';
  other.addEventListener('click', () => {
    if (!live()) return;
    hintComposer();
  });
  box.appendChild(other);
}

// "Something else" points at the composer instead of opening a box inside the
// card: the answer belongs in the transcript as an ordinary message, so the input
// the person already uses flickers once and takes the focus.
function hintComposer() {
  if (inputEl) inputEl.focus({ preventScroll: true });
  const box = $('#composer');
  if (!box) return;
  box.classList.remove('ask-hint');
  void box.offsetWidth;            // restart the animation on a second press
  box.classList.add('ask-hint');
  setTimeout(() => box.classList.remove('ask-hint'), 1200);
}

function markAskActive() {
  let last = null;
  messagesEl.querySelectorAll('.tool-card.ask').forEach((c) => {
    c.classList.remove('ask-live');
    last = c;
  });
  if (last && !streaming) last.classList.add('ask-live');
}

function addToolCard(m) {
  const tools = streaming.el.querySelector('.tools');
  const card = document.createElement('div');
  card.className = 'tool-card run';
  card.dataset.id = m.id || '';
  if (m.name === 'ask') {
    paintAsk(card, m.args);
  } else {
  const argStr = m.name === 'bash' ? (m.args.command || '') :
    (m.args.path || m.args.file_path || m.args.pattern || JSON.stringify(m.args)).slice(0, 120);
  card.innerHTML = `
    <div class="tool-head">
      <span class="tool-badge"></span>
      <span class="tool-args"></span>
      <span class="tool-spin"></span>
    </div>
    <div class="tool-rail"></div>
    <div class="tool-body"><pre></pre></div>`;
  card.querySelector('.tool-badge').textContent = m.name || 'tool';
  card.querySelector('.tool-args').textContent = argStr;
  }
  // Follow the block's end only if the reader was already there. Measured BEFORE the
  // append: after it the block has already grown, so atEnd would read false for every
  // long result and the newest call would land below the fold.
  const atEnd = tools.scrollHeight - tools.scrollTop - tools.clientHeight < 40;
  tools.appendChild(card);
  if (atEnd) tools.scrollTop = tools.scrollHeight;
  paintWorkCount(streaming.el);   // the fold's count moves as the calls land
  scrollBottom();
}

const TOOL_TAIL_CHARS = 32768;  // newest end wins: the card is a window, not a file

function progressToolCard(m) {
  const card = messagesEl.querySelector(`.tool-card[data-id="${CSS.escape(m.id || '')}"]`);
  if (!card) return;
  // No card means the command already finished, or a replay overtook its own
  // tool_start. Dropping the chunk is the right call either way: the tail is a
  // live view only, and `tool_end` replaces the body with the real result.
  const pre = card.querySelector('.tool-body pre');
  if (!pre) return;
  if (m.chunk) {
    pre.textContent += m.chunk;
    if (pre.textContent.length > TOOL_TAIL_CHARS) {
      pre.textContent = pre.textContent.slice(-TOOL_TAIL_CHARS);
    }
    // Follow the output only while the body is open, so a collapsed card can
    // never move anything on screen.
    if (card.classList.contains('open')) {
      const body = card.querySelector('.tool-body');
      body.scrollTop = body.scrollHeight;
    }
  }
  let meta = card.querySelector('.tool-meta');
  if (!meta) {
    meta = document.createElement('span');
    meta.className = 'tool-meta';
    const head = card.querySelector('.tool-head');
    head.insertBefore(meta, head.querySelector('.tool-spin'));
  }
  // A heartbeat arrives with an empty chunk and only this number moving, which
  // is the whole point: a build that prints nothing for two minutes must not
  // look like the hang it is not.
  const chars = m.chars || 0;
  const size = chars >= 1024
    ? (chars / 1024).toFixed(chars >= 10240 ? 0 : 1) + ' KB'
    : chars + ' B';
  meta.textContent = `${Math.round(m.elapsed_s || 0)}s · ${size}`;
  // The bar runs up while the call is live. This is the one place in the transcript
  // where motion carries information rather than decoration: a long command's bar
  // lengthening is the progress, and it stops being true the moment the call ends.
  setRail(card, (m.elapsed_s || 0) * 1000);
}

// One place decides how a duration reads, so the live card, the finished card and
// a card rebuilt from the stored transcript all say the same thing about the same
// call. Sub-second work is the common case and "0.4s" hides that a call took 40ms.
function fmtMs(ms) {
  if (ms === null || ms === undefined) return '';
  const n = Number(ms);
  return n < 1000 ? `${Math.round(n)}ms` : `${(n / 1000).toFixed(1)}s`;
}

function setToolMeta(card, text) {
  let meta = card.querySelector('.tool-meta');
  if (!meta) {
    meta = document.createElement('span');
    meta.className = 'tool-meta';
    const head = card.querySelector('.tool-head');
    head.insertBefore(meta, head.querySelector('.tool-spin'));
  }
  meta.textContent = text;
}

function finishToolCard(m) {
  const card = messagesEl.querySelector(`.tool-card[data-id="${CSS.escape(m.id || '')}"]`);
  if (!card) return;
  card.classList.toggle('err', !!m.is_error);
  card.classList.remove('run');
  const spin = card.querySelector('.tool-spin');
  if (spin) spin.remove();
  // A question card has no result body: its answer is the person's next message,
  // not a tool output. The unguarded lookup threw on every `ask` call.
  const pre = card.querySelector('.tool-body pre');
  if (!pre) return;
  pre.textContent = m.result || (m.is_error ? 'error' : 'done');
  // The live tail showed "8s · 2.1 KB" while a command ran; on the finished card
  // the running byte count is meaningless, so the slot keeps its place and holds
  // what still matters: how long it took, which sandbox ran it, how many files it
  // changed. A missing elapsed_ms (an older session, or the Assistant's own loop)
  // leaves the slot empty rather than inventing a zero.
  const meta = toolCardMeta(m);
  if (meta) setToolMeta(card, meta);
  // The finished duration is the bar's real value; the live one was a running guess.
  card.dataset.ms = m.elapsed_ms || 0;
  setRail(card, m.elapsed_ms);
  railSum(card.parentElement);
}

// One builder for the finished card's meta slot. The live card and the rebuilt
// transcript card used to assemble it twice, which is the same duplication the
// plan calls out for the card markup itself. Nothing is invented here: a field the
// backend did not send simply does not appear, so an old session renders as it
// always did.
// ── tool-call rail ───────────────────────────────────────────────────────
// A fixed log scale in ms, so bars mean the same thing in every turn. Measured, not
// guessed: the first version floored at 300ms, which mapped every duration from 20ms to
// 300ms onto an identical EMPTY bar -- and fmtMs's own note says sub-second work is the
// common case, so the majority of calls would have read as taking no time. 30ms spreads
// each decade about equally (0.09-0.13 per doubling) and the display floor guarantees a
// fast call still shows a stub. An absent duration returns 0 rather than the floor:
// "not recorded" must not look like "instantly", which is the same reason the meta slot
// stays empty instead of inventing a zero.
const RAIL_MIN = 30, RAIL_MAX = 30000, RAIL_LOG = Math.log(RAIL_MAX / RAIL_MIN);
const RAIL_FLOOR = 0.05;

function railDur(ms) {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return 0;
  const clamped = Math.max(RAIL_MIN, Math.min(RAIL_MAX, n));
  return Math.max(RAIL_FLOOR, Math.log(clamped / RAIL_MIN) / RAIL_LOG);
}

// One unitless custom property drives the fill: no length is written into a style
// attribute, and the bar composites instead of laying out.
function setRail(card, ms) {
  const rail = card.querySelector('.tool-rail');
  if (rail) rail.style.setProperty('--dur', railDur(ms).toFixed(3));
}

// The turn's aggregate readout. Recomputed from the cards instead of tracked in a
// counter, because a counter that survives a reload has to be stored somewhere and
// that is a second source of truth about work the transcript already describes.
function railSum(tools) {
  if (!tools) return;
  let n = 0, total = 0, slow = 0;
  tools.querySelectorAll('.tool-card').forEach(c => {
    const ms = Number(c.dataset.ms || 0);
    if (ms > 0) { n++; total += ms; slow = Math.max(slow, ms); }
  });
  let sum = tools.querySelector('.rail-sum');
  if (!n) { if (sum) sum.remove(); return; }
  if (!sum) {
    sum = document.createElement('div');
    sum.className = 'rail-sum';
  }
  const bits = [`${n} call${n === 1 ? '' : 's'}`, fmtMs(total) + ' total'];
  if (n > 1) bits.push('slowest ' + fmtMs(slow));
  sum.textContent = bits.join(' · ');
  tools.appendChild(sum);  // also keeps it below the newest card
}

function toolCardMeta(m) {
  if (!m) return '';
  const bits = [];
  const dur = fmtMs(m.elapsed_ms);
  if (dur) bits.push(dur);
  if (m.backend) bits.push('sandbox: ' + m.backend);
  if (m.changed) bits.push(m.changed + (m.changed === 1 ? ' file changed' : ' files changed'));
  // The language server's own line, worded by the server's state: "verdict
  // pending" and "no problems reported" are different claims and the card says
  // which one it is making.
  if (m.lsp) bits.push(m.lsp);
  return bits.join(' · ');
}

function renderTranscript(s, midTurn) {
  const inner = ensureInner();
  inner.innerHTML = '';
  if (!s) { emptyState.style.display = ''; return; }
  emptyState.style.display = s.messages.length ? 'none' : '';
  // A registry row is a tail: what is on screen is the END of the conversation.
  // ensureFull normally replaces it within a moment, but if that fetch fails, or
  // the session was deleted mid-flight, the person must not read 24 rows as the
  // whole transcript, and the edit guard below depends on `trimmed` being a
  // state the interface admits to rather than hides.
  if (s.trimmed && s.messages.length) {
    const gap = document.createElement('div');
    gap.className = 'transcript-gap';
    gap.textContent = `${s.messageCount - s.messages.length} earlier message(s) not loaded`;
    inner.appendChild(gap);
  }
  // The transcript stores one assistant row per step; every model round that ran
  // tools gets its own row, often with no text at all. The live view streams a
  // whole turn into ONE bubble (all events land in `streaming`), so drawing a
  // bubble per stored row made a fork or reload of a tool-heavy turn read as the
  // model having sent a message for every step. Group consecutive assistant rows
  // into the turn they belong to; a user or summary row starts a new group.
  // `at` is the row's index in the stored transcript, which is the coordinate the
  // snapshot marker uses (agent._turn_msg_index). A group carries the index of its
  // first row, so an undo point lands on the reply that caused it, not on the
  // step that happened to be written last.
  const groups = [];
  s.messages.forEach((msg, i) => {
    const last = groups[groups.length - 1];
    if (msg.role === 'assistant' && last && last.role === 'assistant') last.parts.push(msg);
    else groups.push({ role: msg.role, parts: [msg], at: i });
  });
  let lastAsst = null;   // the trailing assistant card, if one survived
  for (const g of groups) {
    const head = g.parts[0];
    const text = g.parts.map(p => p.content || '').join('\n\n');
    // head.origin: the sender tag survives a reload, because it rides on the
    // stored row (and agent.transcript_messages strips it before the model).
    // head.ts: the stored row's own clock. A group's time is the time its first
    // row was written, which is when the turn started, not when it finished.
    const body = appendMsg(g.role, g.role === 'assistant' ? '' : (head.content || ''), head.origin, head.ts, g.at);
    if (g.role !== 'assistant') continue;
    // The same painter the live turn uses, so a reload of a turn cannot render it
    // differently from the way it rendered while it was arriving.
    body.querySelector('.msg-content')._raw = text;
    paintReply(body);
    const reason = g.parts.map(p => p.reason || '').filter(Boolean).join('\n\n');
    const blk = body.querySelector('.reason-block');
    if (reason) {
      blk.querySelector('.reason-body').textContent = reason;
      blk.querySelector('.reason-toggle').textContent = 'thought process';
    } else {
      blk.remove();
    }
    for (const msg of g.parts) {
      for (const t of (msg.tools || [])) {
        const tools = body.querySelector('.tools');
        const card = document.createElement('div');
        card.className = 'tool-card' + (t.is_error ? ' err' : '');
        if (t.name === 'ask') {
          paintAsk(card, t.args);
          card.dataset.id = t.id || '';
          tools.appendChild(card);
          continue;
        }
        const argStr = t.name === 'bash' ? ((t.args || {}).command || '') :
          JSON.stringify(t.args || {}).slice(0, 120);
        card.innerHTML = `
          <div class="tool-head"><span class="tool-badge"></span><span class="tool-args"></span></div>
          <div class="tool-rail"></div>
          <div class="tool-body"><pre></pre></div>`;
        card.querySelector('.tool-badge').textContent = t.name;
        card.querySelector('.tool-args').textContent = argStr;
        card.querySelector('.tool-body pre').textContent = t.result || '';
        // Rebuilt cards get the same slot the live one showed, from the numbers
        // stored with the call - reload a session and the work still says how long
        // it took, what ran it, and what it touched.
        const meta = toolCardMeta(t);
        if (meta) setToolMeta(card, meta);
        card.dataset.ms = t.elapsed_ms || 0;
        setRail(card, t.elapsed_ms);
        tools.appendChild(card);
        railSum(tools);
      }
    }
    paintWorkCount(body);
    // A step that ran tools and said nothing is real work, but a group with
    // nothing at all in it is noise left behind by an interrupted turn.
    if (!text && !reason && !g.parts.some(p => (p.tools || []).length)) body.closest('.msg').remove();
    else lastAsst = body;
  }
  // A session that is mid-turn has exactly one card still open: the trailing
  // assistant group, the row the turn in flight is writing into. Recording it
  // here is what lets a reload, a switch-back or a reconnect re-arm that bubble
  // instead of opening an empty one beside it, and a card that is not the last
  // group can never be adopted, which is the other half of the fix.
  // `midTurn` is the caller's own knowledge, and the replay path needs it: a
  // viewer that arrives mid-turn is handed the turn's buffered events, which is
  // proof the turn is running, while the state poll that feeds `sessionStates`
  // is up to three seconds stale and `endStreamQuiet()` has just cleared `busy`.
  // Without it the rebuilt card is not recorded, and the turn's first delta
  // opens a second empty bubble beside the text the replay already painted.
  const live = !!midTurn || !!(sessionStates[s.id] && sessionStates[s.id].busy)
    || s._busy || (s.id === activeId && busy);
  if (live && lastAsst && groups.length && groups[groups.length - 1].role === 'assistant') {
    setOpenCard(s, s.messages[s.messages.length - 1], lastAsst);
  } else if (openCard && openCard.sid === s.id) {
    openCard = null;
  }
  // Async on purpose: the transcript paints the instant the rows are known, and
  // the undo points arrive when the snapshot directory has been read.
  decorateSnapshots(s.id);
  markAskActive();
  stickToBottom = true;
  scrollBottom();
}

// auto-scroll sticks to the bottom until the user scrolls up; then a
// floating jump button offers the way back down.
function scrollBottom() {
  if (!stickToBottom) { if (jumpBtn) jumpBtn.hidden = false; return; }
  messagesEl.scrollTop = messagesEl.scrollHeight;
  if (jumpBtn) jumpBtn.hidden = true;
}
messagesEl.addEventListener('scroll', () => {
  const nearBottom = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 80;
  stickToBottom = nearBottom;
  if (jumpBtn) jumpBtn.hidden = nearBottom;
});
if (jumpBtn) jumpBtn.addEventListener('click', () => {
  stickToBottom = true;
  messagesEl.scrollTo({ top: messagesEl.scrollHeight, behavior: 'smooth' });
  jumpBtn.hidden = true;
  inputEl.focus();
});

// ── left-bar activity indicators (plan item 2) ───────────────────────
// Which sessions are working, waiting or failed, per session, like Claude
// Code's sidebar. Two sources, one truth: the server's registry
// (GET /api/sessions/state) is authoritative, and this tab's own socket
// events refine it between polls.
let sessionStates = {};        // sid -> {busy, starting, kind, since, turns}
let statesTimer = null;

async function pollSessionStates() {
  try {
    const r = await fetch('/api/sessions/state');
    if (!r.ok) return;
    const d = await r.json();
    const next = d.states || {};
    const changed = JSON.stringify(next) !== JSON.stringify(sessionStates);
    sessionStates = next;
    // Mirror busy into the session rows the reaper and the dots read.
    for (const s of sessions) {
      const st = next[s.id];
      s._busy = !!(st && st.busy);
      if (s._busy) s._lastActive = Date.now();
    }
    if (changed) renderSessionList();
  } catch (e) { /* offline: the dots keep their last known state */ }
}

function startStatesPoll() {
  if (statesTimer) return;
  pollSessionStates();
  statesTimer = setInterval(pollSessionStates, 3000);
}

// The active session's own events refine its dot immediately, without
// waiting for the next poll.
function markActiveSessionState(state) {
  const s = cur();
  if (!s) return;
  if (state === 'busy') { s._busy = true; s._lastActive = Date.now(); }
  else if (state === 'idle') s._busy = false;
  renderSessionList();
}

// An explorer, not a recency dump: folders, a manual order, and a drag that means
// what it looks like. The row cap is a render budget, not a filing rule - a session
// past it is still in the layout and still reachable by search or by its own URL.
const SIDEBAR_ROW_CAP = 200;

function renderSessionList() {
  // Self-healing: if the box is gone without having fired blur, the guard clears
  // itself rather than freezing the list for the rest of the session.
  if (renameInput) {
    if (renameInput.isConnected) return;
    renameInput = null;
  }
  // The filter is a view of the list, not a state: it re-renders through the same
  // explorer, so folders, drag targets and the working dot all keep behaving. The
  // count rides the filter label, because a badge that ignores the filter is lying
  // about which sessions a match can reach.
  const query = (sessionFilterInput && sessionFilterInput.value || '').toLowerCase();
  const matches = (s) => !query || (s.title || '').toLowerCase().includes(query)
    || (s.workdir || '').toLowerCase().includes(query)
    || (s.model || '').toLowerCase().includes(query);
  const visibleSessions = query ? sessions.filter(matches) : sessions;
  const folderMatches = (f) => matches({ title: f.name, workdir: '', model: '' })
    || childrenOf(f.id).some(c => c.kind === 'session'
      ? matches(sessions.find(x => x.id === c.node.id) || {})
      : folderMatches(folderById(c.node.id) || { name: '' }));
  $('#sessionCount').textContent = String(query ? visibleSessions.length : sessions.length);
  sessionListEl.innerHTML = '';
  hintEl = null;
  hintZone = '';
  let drawn = 0;
  const placed = new Set(layout.items.map(i => i.id));

  function drawSession(s, into) {
    if (drawn >= SIDEBAR_ROW_CAP) return;
    drawn++;
    const st = sessionStates[s.id] || {};
    const working = !!(st.busy || s._busy);
    const el = document.createElement('div');
    el.className = 'session-item' + (s.id === activeId ? ' active' : '')
      + (working ? ' working' : '');
    el.draggable = true;
    el.dataset.sid = s.id;
    el.innerHTML = `
      <span class="s-dot" title="${working ? 'working' : 'idle'}"></span>
      <svg class="s-icon" viewBox="0 0 24 24" fill="none"><path d="M5 4h14v11H8l-3 3V4z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>
      <span class="s-title"></span>
      ${working ? '<button class="s-stop" title="Stop this session\'s turn" aria-label="Stop this session">' + icon('stop') + '</button>' : ''}
      <button class="s-del" title="Delete" aria-label="Delete this session">${icon('trash')}</button>`;
    const titleEl = el.querySelector('.s-title');
    titleEl.textContent = s.title || 'untitled';
    titleEl.title = working ? 'Working…' : 'Double-click to rename, drag to file';
    titleEl.addEventListener('dblclick', e => {
      e.stopPropagation();
      inlineRename(titleEl, s.title, v => renameSession(s.id, v));
    });
    el.addEventListener('click', e => {
      if (e.target.closest('.s-del') || e.target.closest('.s-stop')) return;
      switchSession(s.id);
    });
    const stopBtnRow = el.querySelector('.s-stop');
    if (stopBtnRow) stopBtnRow.addEventListener('click', e => {
      e.stopPropagation();
      stopSession(s.id);
    });
    el.querySelector('.s-del').addEventListener('click', e => {
      e.stopPropagation();
      deleteSession(s.id);
    });
    wireDrag(el, { kind: 'session', id: s.id });
    into.appendChild(el);
  }

  // `filterOn` is the live query doing the drawing: it forces the folder open and
  // gates every child, so a match never sits behind a row that claims no results.
  // A cleared query passes falsy and the folder falls back to its own saved state.
  function drawFolder(f, into, filterOn) {
    if (drawn >= SIDEBAR_ROW_CAP) return;
    drawn++;
    const kids = childrenOf(f.id);
    const openShown = f.open || !!filterOn;
    const el = document.createElement('div');
    el.className = 'session-item folder' + (openShown ? ' open' : '');
    el.draggable = true;
    el.dataset.folder = f.id;
    el.innerHTML = `
      ${icon('chevron', 's-chev')}
      <svg class="s-icon" viewBox="0 0 24 24" fill="none"><path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/></svg>
      <span class="s-title"></span>
      <span class="s-count">${kids.length || ''}</span>
      <button class="s-del" title="Remove folder; its contents move out" aria-label="Remove this folder">${icon('trash')}</button>`;
    const titleEl = el.querySelector('.s-title');
    titleEl.textContent = f.name;
    titleEl.title = 'Click to ' + (f.open ? 'collapse' : 'expand') + ', double-click to rename';
    el.addEventListener('click', e => {
      if (e.target.closest('.s-del')) return;
      // The second click of a double-click is a rename, not another toggle.
      if (e.detail > 1) return;
      f.open = !f.open;
      persistLayout();
      renderSessionList();
    });
    el.querySelector('.s-del').addEventListener('click', e => {
      e.stopPropagation();
      deleteFolder(f.id);
    });
    wireDrag(el, { kind: 'folder', id: f.id });
    into.appendChild(el);
    if (!openShown) return;
    // Children live in a nested container, so they sit inside the folder's edge and
    // a rule runs down the gutter showing which folder they belong to - the way an
    // explorer draws it, rather than a flat list with a guessed indent.
    const box = document.createElement('div');
    box.className = 's-kids';
    into.appendChild(box);
    for (const c of kids) {
      if (c.kind === 'folder') {
        const child = folderById(c.node.id);
        if (child && (!query || folderMatches(child))) drawFolder(child, box, query);
      } else {
        const s = sessions.find(x => x.id === c.node.id);
        if (s && (!query || matches(s))) drawSession(s, box);
      }
    }
  }

  // A session with no entry is drawn first, newest first: it exists, it is new, and
  // a layout that has never heard of it must not be the reason it is invisible.
  // Under a filter the same two passes run: unplaced loose sessions that match,
  // then folders — a folder is drawn when it or any descendant matches and is
  // forced open, because a filter whose matches sit behind a collapsed row is a
  // list that claims no results it actually has.
  for (const s of visibleSessions) if (!placed.has(s.id)) drawSession(s, sessionListEl);
  for (const c of childrenOf(null)) {
    if (c.kind === 'folder') {
      const f = c.node;
      if (!query || f.open || folderMatches(f)) drawFolder(f, sessionListEl, query);
    } else {
      const s = sessions.find(x => x.id === c.node.id);
      if (s && (!query || matches(s))) drawSession(s, sessionListEl);
    }
  }
}

// ── drag and drop ──────────────────────────────────────────────────────
// Three zones on a folder (above, inside, below) and two on a session (above,
// below), which is what an explorer does and what a person expects when they let
// go. The hint is drawn on the row itself, so the drop is visible before it happens.
function clearHint() {
  if (hintEl) hintEl.classList.remove('drop-before', 'drop-after', 'drop-into');
  hintEl = null;
  hintZone = '';
}

function zoneFor(e, el, kind) {
  const r = el.getBoundingClientRect();
  const y = (e.clientY - r.top) / Math.max(1, r.height);
  if (kind === 'folder') return y < 0.25 ? 'before' : y > 0.75 ? 'after' : 'into';
  return y < 0.5 ? 'before' : 'after';
}

function wireDrag(el, node) {
  el.addEventListener('dragstart', e => {
    dragNode = node;
    el.classList.add('dragging');
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = 'move';
      // Firefox refuses to start a drag without data on the transfer.
      try { e.dataTransfer.setData('text/plain', node.id); } catch (err) { /* older engine */ }
    }
  });
  el.addEventListener('dragend', () => {
    el.classList.remove('dragging');
    dragNode = null;
    clearHint();
  });
  el.addEventListener('dragover', e => {
    if (!dragNode) return;
    if (dragNode.kind === node.kind && dragNode.id === node.id) return;
    // A folder cannot be dropped into its own subtree; the row is not a target.
    if (dragNode.kind === 'folder' && node.kind === 'folder' && isInside(node.id, dragNode.id)) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
    const zone = zoneFor(e, el, node.kind);
    if (hintEl !== el || hintZone !== zone) {
      clearHint();
      hintEl = el;
      hintZone = zone;
      el.classList.add('drop-' + zone);
    }
  });
  el.addEventListener('dragleave', () => { if (hintEl === el) clearHint(); });
  el.addEventListener('drop', e => {
    if (!dragNode) return;
    e.preventDefault();
    e.stopPropagation();
    const zone = zoneFor(e, el, node.kind);
    const src = dragNode;
    clearHint();
    dropOn(src, node, zone);
  });
}

function dropOn(src, target, zone) {
  if (src.kind === target.kind && src.id === target.id) return;
  if (src.kind === 'folder' && target.kind === 'folder' && isInside(target.id, src.id)) {
    toast('A folder cannot go inside itself', true);
    return;
  }
  // Give every visible session a position first, so the order on screen is the
  // order the move is computed against and nothing jumps on the first drag.
  materialiseLayout();
  let dest, index;
  if (zone === 'into') {
    dest = target.id;
    const f = folderById(dest);
    if (!f) return;
    f.open = true;
    index = childrenOf(dest).filter(c => !(c.kind === src.kind && c.node.id === src.id)).length;
  } else {
    const tn = target.kind === 'folder' ? folderById(target.id) : itemById(target.id);
    if (!tn) return;
    dest = tn.parent || null;
    const sibs = childrenOf(dest).filter(c => !(c.kind === src.kind && c.node.id === src.id));
    const ti = sibs.findIndex(c => c.kind === target.kind && c.node.id === target.id);
    index = zone === 'before' ? Math.max(0, ti) : Math.max(0, ti) + 1;
  }
  if (!moveNode(src, dest, index)) return;
  persistLayout();
  renderSessionList();
}

// Delegated: a folder row is rebuilt by its own expand/collapse, so a listener on
// the title node would be gone before the second click of a double-click landed.
sessionListEl.addEventListener('dblclick', e => {
  const row = e.target.closest('.session-item[data-folder]');
  if (!row) return;
  e.stopPropagation();
  const f = folderById(row.dataset.folder);
  const title = row.querySelector('.s-title');
  if (f && title) inlineRename(title, f.name, v => renameFolder(f.id, v));
});

// Empty space below the rows is the top level's end, so a drag out of a folder has
// somewhere to land that does not require aiming at another row.
sessionListEl.addEventListener('dragover', e => {
  if (!dragNode || e.target !== sessionListEl) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
});
sessionListEl.addEventListener('drop', e => {
  if (!dragNode || e.target !== sessionListEl) return;
  e.preventDefault();
  const src = dragNode;
  clearHint();
  materialiseLayout();
  moveNode(src, null, childrenOf(null).length);
  persistLayout();
  renderSessionList();
});

const newFolderBtn = $('#newFolderBtn');
if (newFolderBtn) newFolderBtn.addEventListener('click', () => newFolder(null));

// Stop a session's turn from its row; possibly a session you are not
// looking at. Its own socket carries the abort; nothing else is touched.
function stopSession(id) {
  const sock = sockets.get(id);
  if (sock && sock.readyState === 1) {
    sock.send(JSON.stringify({ type: 'abort' }));
    toast('Stopping…');
  } else {
    // No live socket: the session cannot be mid-turn in this tab. The
    // registry may still say busy (a turn running from another tab), and
    // that turn is not this tab's to stop; say so rather than pretending.
    toast(sessionStates[id] && sessionStates[id].busy
      ? 'That turn is running in another window'
      : 'That session is not running anything', true);
  }
}

async function adoptSession(sid, label) {
  try {
    const rec = await (await fetch(`/api/sessions/${sid}`)).json();
    if (!rec || !rec.id) { toast('could not load the new session. Reload the page, or open it from the list', true); return; }
    if (!sessions.find(s => s.id === rec.id)) {
      sessions.unshift({
        id: rec.id, title: rec.title || 'Session', model: rec.model, mode: rec.mode,
        thinking: rec.thinking, workdir: rec.project || '', created: rec.created,
        // The whole stored shape, not a {role, content} projection. A fork copies
        // the transcript server-side, where a turn is one assistant row per step
        // with its tool calls attached and often no text at all; stripping tools
        // here rendered every one of those steps as an empty "Tacit" bubble, so a
        // fork of a tool-heavy turn looked like the model had sent dozens of
        // blank messages. renderTranscript already draws reason and tools.
        messages: rec.messages || [],
      });
    }
    activeId = rec.id;
    persist();
    renderSessionList();
    endStreamQuiet();
    renderTranscript(cur());
    renderModelChip();
    renderTokMeter();
    attachCurrent();
    if (label) toast(label);
  } catch (e) {
    toast('could not load the new session. Reload the page, or open it from the list', true);
  }
}

function switchSession(id) {
  closeDrawer();   // before the early return: re-picking the session you are on must still clear it
  if (id === activeId) return;
  activeId = id;
  persist();
  renderSessionList();
  endStreamQuiet();
  renderTranscript(cur());
  renderModelChip();
  renderTokMeter();
  attachCurrent();
  // A queue is per session, so the line this window was showing is not the one
  // it is about to draw; clear it, then read the server's answer for this id.
  renderQueueDock([]);
  fetchQueue();
  // A registry row is a preview tail. Draw it now so the click feels instant,
  // then redraw once the whole transcript lands. Order matters: attachCurrent
  // runs first because ensureFull refuses to replace a transcript whose session
  // is mid-turn, and it is the socket that knows the turn is running.
  ensureFull(cur());
}

function endStreamQuiet() {
  if (streaming) {
    const el = streaming.el.closest('.msg');
    if (el) el.classList.remove('streaming');
    // A card that received anything is a finished turn. Some turns never
    // publish `done` (a worker that dies, an error path that ends on `error`),
    // and an idle report is the only end they get, so holding that card is
    // exactly how the next turn lands inside the previous answer.
    // An empty card is a send still in flight: a reconnect or a stale idle
    // report must not split one answer across two bubbles, so it stays held and
    // is re-armed when the busy signal arrives.
    const m = openCard && openCard.msg;
    if (m && (m.content || m.reason || (m.tools || []).length)) openCard = null;
    // The fold-close `endStream` also runs, and for the same reason: on a turn that
    // reports its own ending this is the path that actually executes. Guarded by
    // the row having said something, because an empty held card is a send still in
    // flight and folding it would hide the work arriving a moment later.
    const mine = streaming.msg;
    if (mine && (mine.content || mine.reason || (mine.tools || []).length)) {
      closeWork(streaming.el);
    }
    streaming = null;
  }
  setBusy(false);
}

async function deleteSession(id) {
  const gone = sessions.find(s => s.id === id);
  // The confirm lives here and not on the button, so every path into a delete
  // (row ✕, trash flow, a future keyboard path) answers the same question.
  // Snapshots of the session die with it, which is why this is destructive and
  // why the body names what the delete takes with it.
  if (window.Tacit && window.Tacit.confirm) {
    const go = await window.Tacit.confirm({
      title: 'Delete session?',
      body: `“${gone && gone.title || 'Untitled session'}” and its snapshot undo points are deleted. Main Tacit recoverable sessions are unaffected.`,
      okLabel: 'Delete', danger: true,
    });
    if (!go) return;
  }
  // Recorded before the request, not after it. The gap between the two is where
  // a reconnect, a registry sync or another tab used to put the session back:
  // the delete was fire-and-forget, its result never read, and the tombstone
  // only existed on the disk the browser was not consulting.
  noteDeleted(id);
  sessions = sessions.filter(s => s.id !== id);
  if (activeId === id) activeId = sessions.length ? sessions[0].id : null;
  // Its socket dies with it: a deleted session must not keep a live
  // transport (or a running turn's stream) pointed at a record that is gone.
  const sock = sockets.get(id);
  if (sock) { try { sock.onclose = null; sock.close(); } catch (e) {} sockets.delete(id); }
  if (openCard && openCard.sid === id) openCard = null;
  persist();
  renderSessionList();
  endStreamQuiet();
  renderTranscript(cur());
  renderModelChip();
  renderTokMeter();
  attachCurrent();
  let failed = '';
  try {
    const r = await fetch(`/api/sessions/${id}`, { method: 'DELETE' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || d.ok === false) failed = (d && d.error) || ('the server answered ' + r.status);
  } catch (e) {
    failed = 'the server did not answer';
  }
  if (!failed) return;
  // The store kept it, so the list must keep it too. A row that is only gone in
  // one window comes back on the next load, which reads as the delete failing.
  deletedIds.delete(id);
  try {
    localStorage.setItem(DELETED_KEY, JSON.stringify(Array.from(deletedIds).slice(-200)));
  } catch (e) { /* private mode */ }
  if (gone && !sessions.find(s => s.id === id)) sessions.unshift(gone);
  persist();
  renderSessionList();
  toast('Could not delete that session: ' + failed, true);
}

// ── edit a past user message: rewind the session to it (ChatGPT-style) ──
// Server drops that turn and everything after, respawns the agent with only
// the prefix as restored context, and the edited text is re-sent as the next
// prompt; the session continues from the edit point.
let pendingEdit = null;
let editAckTimer = null;

function userTurnIndexOfBubble(wrap) {
  const inner = messagesEl.querySelector('.messages-inner');
  return [...inner.querySelectorAll('.msg.user')].indexOf(wrap);
}

function editUserMessage(wrap) {
  if (busy) { toast('Stop the running turn first, then edit', true); return; }
  if (!ws || ws.readyState !== 1) { toast('Not connected', true); return; }
  const s = cur();
  if (!s) return;
  if (s.trimmed) {
    // The index counted below comes from the bubbles on screen. On a preview tail
    // that count begins partway through the conversation, while the server reads
    // it as an offset into the FULL transcript, so the rewind would cut at the
    // wrong turn. Upgrade the copy first; the next click edits. (The server
    // refuses a fragment too, via _adoptable in routers/chat.py, but refusing is
    // not editing, so the client must not offer it in the first place.)
    ensureFull(s);
    toast('Loading the full history of this session: try the edit again in a moment', true);
    return;
  }
  const userTurnIndex = userTurnIndexOfBubble(wrap);
  if (userTurnIndex < 0) return;
  const contentEl = wrap.querySelector('.msg-content');
  if (!contentEl || contentEl.querySelector('.edit-area')) return;
  const old = contentEl.textContent;
  const ta = document.createElement('textarea');
  ta.className = 'edit-area';
  ta.value = old;
  ta.rows = Math.max(3, Math.min(12, old.split('\n').length + 1));
  const row = document.createElement('div');
  row.className = 'edit-actions';
  const save = document.createElement('button');
  save.className = 'ho-btn primary';
  save.textContent = 'Save & continue';
  const cancel = document.createElement('button');
  cancel.className = 'ho-btn';
  cancel.textContent = 'Cancel';
  row.append(save, cancel);
  contentEl.replaceChildren(ta, row);
  ta.focus();
  ta.setSelectionRange(ta.value.length, ta.value.length);
  const cleanup = () => renderTranscript(s);
  cancel.addEventListener('click', cleanup);
  ta.addEventListener('keydown', e => {
    e.stopPropagation();
    if (e.key === 'Escape') { e.preventDefault(); cleanup(); }
    else if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); save.click(); }
  });
  save.addEventListener('click', () => {
    const text = ta.value.trim();
    if (!text) return;
    pendingEdit = { sid: s.id, userTurnIndex, text };
    // the client view is the authority for the rewind; send the full copy so
    // the server can adopt it even if its own transcript is shorter/absent
    ws.send(JSON.stringify({ type: 'truncate_from', userTurnIndex,
                             messages: s.messages, created: s.created }));
    clearTimeout(editAckTimer);
    editAckTimer = setTimeout(() => {
      if (!pendingEdit) return;
      pendingEdit = null;
      toast('Edit timed out. Nothing changed', true);
      cleanup();
    }, 6000);
  });
}

// ── markdown ─────────────────────────────────────────────────────────
// `"` is load-bearing here, not decoration: the renderers interpolate esc()
// inside double-quoted attributes (data-path, title, data-opt), so a value
// carrying a bare quote escapes its attribute and lands new attributes on a
// live element; no `<` needed, so escaping `<`/`>` does not cover it. The
// other five modules' esc all replace it; this one was the odd one out.
// The leading String() is the other five's other difference: eight call sites
// in the workspace and file-browser renderers already write
// esc(String(p.path)) by hand, because a bare esc(0) used to throw inside
// md()/a renderer and the surrounding try/catch swallows it; the pane just
// silently loses its content. Latent rather than live (nothing passes a
// non-string statically), which is why those eight coercions exist at all.
// The renderer itself lives in static/markdown.js, because a second copy of a renderer
// is a second set of escaping bugs.
// These wrappers exist so every call site below is unchanged; they delegate, always.
/* ── icons ─────────────────────────────────────────────────────────────────────
   One set, drawn here, used everywhere a control needs a mark. Before this the app
   spoke two languages at once: 35 inline SVG paths in the shell, and nine controls
   whose entire content was a typed character - `×`, `▸`, `✓`, `○`, `✗`, `↗`, `⎇`,
   `★`. A character is not an icon: it renders at the font's weight instead of the
   set's, it shifts by a pixel between platforms, it inherits the wrong optical size,
   and a screen reader says "multiplication sign" where a person needs "Remove".

   The contract, and every path below obeys it:
     - a 24x24 grid, drawn to sit on whole and half units so 1x rendering is crisp
     - stroke width 2, the weight the shell's own icons already use most
     - `currentColor`, never a colour of its own: an icon takes the text colour of the
       control it is in, which is what makes the hover states work without a rule each
     - round caps and joins, so a corner is a corner and not a spike
     - no fills, so the same path reads at 14px and at 20px
     - `aria-hidden`, because the icon is not the label: the control carries a
       `title`/`aria-label` or visible text, and a glyph that reads as a character to
       assistive tech is not an icon at all.

   `icon(name)` hands back a markup string, since every call site here is assembling
   string. It is a function rather than 15 constants so the contract above is written
   once and cannot drift between icons.
   ───────────────────────────────────────────────────────────────────────────── */
const ICON_GRID = 24;
const ICON_STROKE = 2;
const ICON_PATHS = {
  close:    '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>',
  check:    '<path d="M5 12.5l4.5 4.5L19 7"/>',
  circle:   '<circle cx="12" cy="12" r="7"/>',
  arrow:    '<path d="M4 12h14M12.5 6.5L18 12l-5.5 5.5"/>',
  chevron:  '<path d="M9.5 6l6 6-6 6"/>',
  parent:   '<path d="M11 20v-8M11 12l-4-4 4-4M11 12h5a3 3 0 0 1 3 3v5"/>',
  branch:   '<circle cx="7.5" cy="6" r="2.5"/><circle cx="7.5" cy="18" r="2.5"/><path d="M7.5 8.5v7"/><path d="M7.5 12h4a5.5 5.5 0 0 0 5.5-5.5V6"/>',
  external: '<path d="M14 5h5v5M19 5l-8 8"/><path d="M18 13.5V18a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4.5"/>',
  pin:      '<path d="M12 3.5l2.4 5.1 5.6.7-4.1 3.8 1.1 5.5L12 15.9l-5 2.7 1.1-5.5L4 9.3l5.6-.7z"/>',
  plus:     '<path d="M12 5.5v13M5.5 12h13"/>',
  trash:    '<path d="M4.5 7h15M9.5 7V4.5h5V7M6.5 7l1 13h9l1-13M10.5 11v5.5M13.5 11v5.5"/>',
  play:     '<path d="M8 5.5l11 6.5-11 6.5z"/>',
  stop:     '<rect x="7" y="7" width="10" height="10" rx="1.5"/>',
  warning:  '<path d="M12 4.5l8.5 15h-17z"/><path d="M12 10v4"/><path d="M12 16.6v.9"/>',
  info:     '<circle cx="12" cy="12" r="8"/><path d="M12 11.5v5"/><path d="M12 8v.9"/>',
};
function icon(name, cls) {
  const d = ICON_PATHS[name];
  if (!d) throw new Error('unknown icon: ' + name);
  return `<svg viewBox="0 0 ${ICON_GRID} ${ICON_GRID}"${cls ? ` class="${cls}"` : ''} fill="none"`
       + ` stroke="currentColor" stroke-width="${ICON_STROKE}" stroke-linecap="round"`
       + ` stroke-linejoin="round" aria-hidden="true" focusable="false">${d}</svg>`;
}

function esc(t) { return window.TacitMarkdown.esc(t); }
function inlineMd(t) { return window.TacitMarkdown.inlineMd(t); }
function md(src) { return window.TacitMarkdown.md(src); }

// delegated: the ONE click handler for the transcript surface. Rows built by
// appendMsg() carry no listeners of their own; anything clickable inside a
// message is routed here by class, so a 2,000-message transcript costs one
// listener instead of thousands. Add a branch, not an addEventListener.
messagesEl.addEventListener('click', e => {
  const btn = e.target.closest('.copy-btn');
  if (btn) {
    const code = btn.closest('.code-block').querySelector('code').textContent;
    navigator.clipboard.writeText(code).then(() => {
      btn.textContent = 'Copied'; setTimeout(() => btn.textContent = 'Copy', 1500);
    });
    return;
  }
  const work = e.target.closest('.work-toggle');
  if (work) {
    const fold = work.closest('.work-fold');
    fold.classList.toggle('open');
    // A fold someone opened by hand stays open when the turn ends. The automatic
    // collapse at `done` is a guess about what they still need, and they just
    // overrode it.
    fold.dataset.manual = '1';
    return;
  }
  const toggle = e.target.closest('.reason-toggle');
  if (toggle) { toggle.closest('.reason-block').classList.toggle('open'); return; }
  // Tool cards are the most numerous node in the transcript; one turn can make
  // dozens, and every one of them used to carry its own click listener.
  const head = e.target.closest('.tool-head');
  if (head) { head.closest('.tool-card').classList.toggle('open'); return; }
  // The edit button used to stopPropagation() so its own listener ran alone.
  // There is now only this listener, so there is nothing left to stop.
  // The undo point this turn left behind. Opens the session's snapshot overlay on
  // that one card and runs its Compare -- the overlay owns the restore control, so
  // the transcript never grows one of its own.
  const snap = e.target.closest('.msg-snap');
  if (snap) {
    if (window.TacitPlatform && window.TacitPlatform.openSnapshot) {
      window.TacitPlatform.openSnapshot(snap.dataset.snap);
    }
    return;
  }
  const edit = e.target.closest('.msg-edit');
  if (edit) {
    // Kept from the per-node listener, for a reason I can name: the file has two
    // document-level click handlers (1787, 2521) that close menus on an outside
    // click. Stopping here still works the same way, this branch runs at
    // messagesEl, which is below document, so the click never reaches them.
    e.stopPropagation();
    editUserMessage(edit.closest('.msg'));
    return;
  }
});

// ── model / mode / status ────────────────────────────────────────────
function renderModelChip() {
  const s = cur();
  if (!s) {
    $('#topTitle').textContent = 'Tacit';
    $('#topMeta').textContent = 'no session. Press New session';
    renderWdChip();
    return;
  }
  $('#topTitle').textContent = s.title;
  const sid = splitModelId(s.model);
  const name = (info.models.find(m => m.id === s.model) || {}).name || sid.model;
  $('#topMeta').textContent =
    `${s.mode === 'agent' ? 'Agent' : 'Chat'} · ${sid.provider ? sid.provider + ' / ' : ''}${name}`;
  renderWdChip();
}

// ── working project picker ────────────────────────────────
// The agent operates inside a real project you pick; there is no bundled
// sandbox directory. The choice is per-session, and it is the only thing that
// decides where tools read and write.
function wdBase(p) {
  const clean = String(p || '').replace(/[\\/]+$/, '');
  return clean.split(/[\\/]/).pop() || clean;
}

function renderWdChip() {
  const s = cur();
  // The chip shows this session's workspace and nothing else. The old
  // localStorage fallback made switching to a workspace-less session display
  // another session's folder as if it were bound here.
  const wd = (s && s.workdir) || '';
  const el = $('#wdLabel');
  if (el) el.textContent = wd ? wdBase(wd) : 'no workspace';
  const chip = $('#wdChip');
  if (chip) {
    chip.title = wd
      ? `Workspace: ${wd}`
      : 'No workspace. The agent chooses its own paths';
  }
}

function reconnect() {
  if (ws) { try { ws.onclose = null; ws.close(); } catch (e) {} ws = null; }
  connect();
}

async function openWdMenu() {
  const menu = $('#wdMenu');
  const active = (cur() && cur().workdir) || '';
  let data = { recent: [] };
  try {
    const r = await fetch('/api/projects');
    data = await r.json();
  } catch (e) { /* recent + browse only */ }
  const item = (p, showDir) => {
    const isCur = p.path === active;
    return `<button class="wd-item${isCur ? ' active' : ''}" data-path="${esc(String(p.path))}">` +
      `<span class="wd-name">${esc(String(p.name || wdBase(p.path)))}</span>` +
      (showDir ? `<span class="wd-dir">${esc(String(p.path))}</span>` : '') +
      `</button>`;
  };
  const recent = (data.recent || []).map(p => item(p, true)).join('');
  // A workspace is any folder the user points at. There is deliberately no
  // list of "found" folders, because nothing assumes where projects live.
  const none = `<button class="wd-item${active ? '' : ' active'}" data-path="">` +
    `<span class="wd-name">No workspace</span>` +
    `<span class="wd-dir">the agent chooses its own paths</span></button>`;
  const browse = `<button class="wd-item" id="wdBrowse">` +
    `<span class="wd-name">Browse…</span>` +
    `<span class="wd-dir">pick any folder on this machine</span></button>`;
  menu.innerHTML =
    `<div class="wd-list">${none}</div>` +
    (recent ? `<div class="wd-sec">Recent</div><div class="wd-list">${recent}</div>` : '') +
    `<div class="wd-sec">Workspaces</div>` +
    `<div class="wd-list">${browse}</div>`;
  menu.hidden = false;
  const pick = (p) => { menu.hidden = true; chooseWorkdir(p); };
  menu.querySelectorAll('.wd-item[data-path]').forEach(b => b.addEventListener('click', () => pick(b.dataset.path)));
  $('#wdBrowse').addEventListener('click', () => {
    menu.hidden = true;
    openFsPicker('workspace', { start: active, title: 'Choose workspace', onPick: (p) => chooseWorkdir(p) });
  });
}

/** Adopt `p` as the working project, or clear it with ''. An untouched session
 *  is retargeted in place; a session that already has turns gets a fresh one,
 *  because the working directory binds when the agent is created. */
function chooseWorkdir(p) {
  const clearing = !p;
  // Per-session, not global: the choice lands on the active session only. The
  // localStorage write is gone; a global default is what made a new session
  // inherit the previous one's folder before anyone chose anything.
  const s = cur();
  if (s && (!s.messages || !s.messages.length)) {
    s.workdir = p || '';
    persist();
    renderWdChip();
    reconnect();
    toast(clearing ? 'No workspace. The agent picks its own paths' : `Workspace: ${wdBase(p)}`);
    return;
  }
  const fresh = newSession(true);
  fresh.workdir = p || '';
  persist();
  renderTranscript(cur());
  renderModelChip();
  attachCurrent();
  toast(clearing ? 'New session with no workspace' : `New session in ${wdBase(p)}`);
}

$('#wdChip').addEventListener('click', (e) => {
  e.stopPropagation();
  const m = $('#wdMenu');
  if (m.hidden) openWdMenu(); else m.hidden = true;
});
document.addEventListener('click', (e) => {
  const m = $('#wdMenu');
  const t = e.target;
  if (m && !m.hidden && !(t && t.closest && t.closest('.wd-wrap'))) m.hidden = true;
});

// ── folder browser ────────────────────────────────────────
// We browse the real filesystem ourselves instead of raising a native dialog,
// which would look and behave differently on Windows, macOS and Linux.
//
// Each *purpose* gets its own independent instance; its own element, its own
// ids, its own cursor and selection. The workspace picker and the "clone into"
// picker answer different questions, so they must not share one modal.
const fsPickers = new Map();

function fsInstance(key) {
  if (fsPickers.has(key)) return fsPickers.get(key);
  const el = document.createElement('div');
  el.className = 'fs-overlay';
  el.id = 'fsOverlay-' + key;
  el.hidden = true;
  el.innerHTML = `
    <div class="fs-shell">
      <header class="fs-head">
        <span class="fs-title" data-fs="title">Choose folder</span>
        <button class="icon-btn ho-close" data-fs="close" title="Close">
          ${icon('close')}
        </button>
      </header>
      <div class="fs-bar">
        <button class="ho-btn small icon-only" data-fs="up" title="Up one level" aria-label="Up one level">${icon('parent')}</button>
        <input class="fs-path" data-fs="path" spellcheck="false" autocomplete="off" placeholder="path">
        <button class="ho-btn small" data-fs="gopath">Go</button>
      </div>
      <div class="fs-quick" data-fs="quick"></div>
      <div class="fs-list" data-fs="list"></div>
      <footer class="fs-foot">
        <span class="fs-note" data-fs="note"></span>
        <div class="fs-foot-actions">
          <button class="ho-btn small" data-fs="mkdir">New folder</button>
          <button class="ho-btn primary" data-fs="pick">Use this folder</button>
        </div>
      </footer>
    </div>`;
  document.body.appendChild(el);
  const inst = { key, el, path: '', parent: '', onPick: null };
  inst.q = (name) => el.querySelector(`[data-fs="${name}"]`);
  fsPickers.set(key, inst);
  wireFsInstance(inst);
  return inst;
}

function fsShowStale(inst) {
  inst.q('list').innerHTML = '<div class="fs-empty">This backend has no /api/fs routes. It is an older build. Restart Tacit (stop and start the server), then reload this page.</div>';
  inst.q('note').textContent = '';
}

async function openFsPicker(key, { start = '', title = 'Choose folder', onPick = null } = {}) {
  const inst = fsInstance(key);
  inst.onPick = onPick;
  inst.q('title').textContent = title;
  inst.el.hidden = false;
  let data = { roots: [], home: '' };
  let status = 0;
  try {
    const r = await fetch('/api/fs/roots');
    status = r.status;
    data = await r.json();
  } catch (e) { /* fall through to the message below */ }
  if (status === 404) { fsShowStale(inst); return; }
  const quick = inst.q('quick');
  quick.innerHTML = (data.roots || []).map(r =>
    `<button class="fs-quick-btn" data-path="${esc(String(r.path))}">${esc(String(r.name))}</button>`).join('');
  quick.querySelectorAll('.fs-quick-btn').forEach(b =>
    b.addEventListener('click', () => fsNavigate(inst, b.dataset.path)));
  const first = start || data.home || (data.roots && data.roots[0] && data.roots[0].path) || '';
  await fsNavigate(inst, first);
}

async function fsNavigate(inst, path) {
  const list = inst.q('list');
  list.innerHTML = '<div class="fs-empty">loading…</div>';
  let data, status = 0;
  try {
    const r = await fetch('/api/fs/list?path=' + encodeURIComponent(path || ''));
    status = r.status;
    data = await r.json();
  } catch (e) {
    list.innerHTML = '<div class="fs-empty">cannot reach the server</div>';
    return;
  }
  if (status === 404) { fsShowStale(inst); return; }
  if (!data || !data.ok) {
    const why = (data && (data.error || data.detail)) || ('the server returned HTTP ' + status);
    list.innerHTML = `<div class="fs-empty">${esc(String(why))}</div>`;
    return;
  }
  inst.path = data.path;
  inst.parent = data.parent || '';
  inst.q('path').value = data.path;
  inst.q('up').disabled = !data.parent;
  const rows = [];
  if (data.parent) {
    rows.push(`<button class="fs-row" data-path="${esc(data.parent)}">${icon('parent', 'fs-ic')}<span class="fs-nm">..</span></button>`);
  }
  for (const d of (data.dirs || [])) {
    rows.push(`<button class="fs-row" data-path="${esc(String(d.path))}">${icon('chevron', 'fs-ic')}<span class="fs-nm">${esc(String(d.name))}</span></button>`);
  }
  list.innerHTML = rows.join('') || '<div class="fs-empty">no sub-folders here</div>';
  list.querySelectorAll('.fs-row').forEach(b =>
    b.addEventListener('click', () => fsNavigate(inst, b.dataset.path)));
  inst.q('note').textContent = `${(data.dirs || []).length} folder(s)`;
  list.scrollTop = 0;
}

function closeFsPicker(inst) { inst.el.hidden = true; }

function wireFsInstance(inst) {
  inst.q('close').addEventListener('click', () => closeFsPicker(inst));
  inst.el.addEventListener('click', (e) => { if (e.target === inst.el) closeFsPicker(inst); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !inst.el.hidden) closeFsPicker(inst);
  });
  inst.q('up').addEventListener('click', () => { if (inst.parent) fsNavigate(inst, inst.parent); });
  const goPath = () => { const v = (inst.q('path').value || '').trim(); if (v) fsNavigate(inst, v); };
  inst.q('gopath').addEventListener('click', goPath);
  inst.q('path').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); goPath(); } });
  inst.q('mkdir').addEventListener('click', async () => {
    const name = (prompt('New folder name') || '').trim();
    if (!name) return;
    const r = await fetch('/api/fs/mkdir', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: inst.path, name }),
    });
    const j = await r.json().catch(() => ({}));
    if (!j.ok) { toast(j.error || 'could not create the folder', true); return; }
    await fsNavigate(inst, inst.path);
  });
  inst.q('pick').addEventListener('click', () => {
    const chosen = inst.path;
    const cb = inst.onPick;
    closeFsPicker(inst);
    if (chosen && cb) cb(chosen);
  });
}

// ── token meter (topbar) ─────────────────────────────────────────────
// Cumulative session tokens + a context
// fill bar. Adapts to compaction: the fill turns green in the zone where
// auto-compaction would fire (instead of red), pulses while a compaction
// is running, and shows —% afterwards until the next response.
const tokMeter = $('#tokMeter'), tokCount = $('#tokCount'),
      tokFill = $('#tokFill'), tokPct = $('#tokPct'), tokAuto = $('#tokAuto');

const fmtTok = n => n >= 1e6 ? (n / 1e6).toFixed(1) + 'M'
                 : n >= 1e3 ? (n / 1e3).toFixed(1) + 'k'
                 : String(n || 0);

// ── task strip: the session's task list, above the composer ──────────
// The Task List plugin keeps the turn's remaining work as session state, so
// it survives compaction; this strip is its visible face. Read-only: the
// model owns the list, the person watches it. Hidden entirely when the
// plugin is off or the list is empty, so an unused list costs nothing.
let taskStripTimer = 0;
async function refreshTaskStrip() {
  const strip = $('#taskStrip');
  if (!strip) return;
  const s = cur();
  const sid = s && s.id;
  if (!sid) { strip.hidden = true; return; }
  try {
    const r = await fetch('/api/tasks/' + encodeURIComponent(sid))
      .then(r => r.json());
    if (!r.ok) { strip.hidden = true; return; }
    const tasks = r.tasks || [];
    if (!tasks.length) { strip.hidden = true; strip._dismissed = false; return; }
    // A ✕ press hides it until the list itself changes: dismissed is cleared
    // when the count moves, so the next real update is visible again.
    if (strip._dismissed && strip._lastCount === r.count) return;
    strip._dismissed = false;
    strip.hidden = false;
    $('#taskStripCount').textContent = `${r.open}/${r.count}`;
    const list = $('#taskStripList');
    if (list.hidden && strip._lastCount !== undefined && strip._lastCount !== r.count) {
      list.hidden = false;   // something changed; show it
    }
    strip._lastCount = r.count;
    list.innerHTML = tasks.map((t, i) => `
      <div class="task-strip-item ${t.done ? 'done' : ''}">
        <span class="tick">${t.done ? icon('check') : icon('circle')}</span>
        <span class="task-text">${esc(t.text || '')}</span>
      </div>`).join('');
  } catch (e) { strip.hidden = true; }
}
function scheduleTaskStrip() {
  if (taskStripTimer) return;
  taskStripTimer = setTimeout(() => { taskStripTimer = 0; refreshTaskStrip(); }, 400);
}

function renderTokMeter() {
  const s = cur();
  const u = s && s.usage;
  if (!u) { tokMeter.hidden = true; return; }
  tokMeter.hidden = false;
  const tok = u.tokens || {};
  const ctx = u.context || {};
  tokCount.textContent = `${fmtTok(tok.total)} tok`;
  tokAuto.hidden = !autoCompactionOn;
  tokMeter.classList.toggle('compacting', !!u.compacting);
  const win = ctx.window || 0;
  const pct = ctx.percent;
  let fillPct = 0, label = 'ctx';
  if (u.compacting) {
    label = 'compacting…';
    fillPct = 100;
  } else if (pct != null && win) {
    fillPct = Math.max(0, Math.min(100, pct));
    label = `${pct.toFixed(0)}%`;
  }
  tokPct.textContent = label;
  // A unitless 0-1 property, not a length: the fill is a scaleX, so the composer's
  // meter composites on the GPU instead of laying out on every token count.
  tokFill.style.setProperty('--tok', (fillPct / 100).toFixed(4));
  // compaction fires when context > window − reserve; that boundary is the
  // alert zone. With auto-compaction on it is a calm "will compact" zone.
  const compactAt = win && ctx.reserve ? (1 - ctx.reserve / win) * 100 : 90;
  tokFill.className = 'tok-fill' +
    (fillPct >= compactAt ? (autoCompactionOn ? ' auto-zone' : ' alert')
     : fillPct >= compactAt - 20 ? ' warn' : '');
  const cache = (tok.cacheRead || 0) + (tok.cacheWrite || 0);
  tokMeter.title = [
    `session tokens: in ${fmtTok(tok.input)} · out ${fmtTok(tok.output)}` +
      (cache ? ` · cache ${fmtTok(cache)}` : ''),
    win ? `context: ${ctx.tokens != null ? fmtTok(ctx.tokens) + ' / ' + fmtTok(win) : 'unknown (post-compaction)'}`
        : 'context window unknown for this model',
    u.speed != null ? `speed: ${fmtTok(u.speed)} tok/s` : '',
    u.compacting ? 'compaction in progress…' :
    autoCompactionOn ? `auto-compaction on. Triggers near ${compactAt.toFixed(0)}%`
                     : `auto-compaction off. Compacts manually from the session menu near ${compactAt.toFixed(0)}%`,
  ].join('\n');
}

// model ids are "provider/model:tag"; the sidebar picks in two levels
function splitModelId(id) {
  const i = (id || '').indexOf('/');
  return i === -1 ? { provider: '', model: id || '' }
                  : { provider: id.slice(0, i), model: id.slice(i + 1) };
}
function modelsByProvider() {
  const map = new Map();
  // providers exist even before any model is discovered; registry order first
  for (const p of (info.providers || [])) if (!map.has(p)) map.set(p, []);
  for (const m of info.models) {
    const p = splitModelId(m.id).provider || 'local';
    if (!map.has(p)) map.set(p, []);
    map.get(p).push(m);
  }
  return map;
}
// Tokens are not bytes: dividing by 1024 printed a 1,000,000-token window as
// 977k, which reads as a different model than the one the catalog names.
const fmtCtx = m => !m.contextWindow ? ''
  : ` · ${m.contextWindow >= 1e6 ? (Math.round(m.contextWindow / 1e5) / 10) + 'M'
                                 : Math.round(m.contextWindow / 1000) + 'k'}`;

function renderProviderSelect() {
  const byProv = modelsByProvider();
  providerSelect.innerHTML = '';
  if (!byProv.size) {
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = 'no providers. Open Harness';
    providerSelect.appendChild(opt);
    return;
  }
  for (const [prov, models] of byProv) {
    const opt = document.createElement('option');
    opt.value = prov;
    opt.textContent = `${prov} · ${models.length} model${models.length > 1 ? 's' : ''}`;
    providerSelect.appendChild(opt);
  }
  const s = cur();
  if (s) providerSelect.value = splitModelId(s.model).provider || 'local';
}

function renderModelSelect() {
  const models = modelsByProvider().get(providerSelect.value) || [];
  modelSelect.innerHTML = '';
  if (!models.length) {
    const opt = document.createElement('option');
    opt.value = '';
    opt.textContent = 'no models. Re-scan in Settings';
    modelSelect.appendChild(opt);
    return;
  }
  for (const m of models) {
    const opt = document.createElement('option');
    opt.value = m.id;
    opt.textContent = m.name + fmtCtx(m) + (m.id === info.default ? ' (default)' : '');
    modelSelect.appendChild(opt);
  }
  const s = cur();
  if (s) {
    modelSelect.value = s.model;
    if (modelSelect.value !== s.model && models.length) modelSelect.value = models[0].id;
  }
}
function renderModelPickers() { renderProviderSelect(); renderModelSelect(); }

// Levels are per model, learned once, cached here so switching back does not ask
// again. There is deliberately no preset list to fall back to: a guessed rung is
// what this replaced. Entries carry the time they were filled, because a bare
// fallback cached while the server-side probe was still running must not outlive
// it: that staleness is what left this picker at "model default" for a model whose
// ladder had since been measured. The TTL only guards the fallback; a real ladder
// is a measured fact and does not expire.
const thinkCache = {};
const THINK_FALLBACK_TTL = 10000;
const thinkRetries = {};
async function renderThinkSelect() {
  const s = cur();
  const ref = (s && s.model) || info.default || '';
  const hit = thinkCache[ref];
  let levels = (hit && (hit.levels.length > 1 || Date.now() - hit.at < THINK_FALLBACK_TTL))
    ? hit.levels : null;
  if (!levels) {
    // Render at once with the honest fallback; probing runs server-side in a
    // background thread, so a re-fetch below picks the real ladder up when it
    // lands. Waiting here froze the picker for as long as the probe ran.
    levels = ['default'];
    let retry = false;
    try {
      const r = await fetch('/api/harness/thinking?ensure=1&ref=' + encodeURIComponent(ref));
      const d = await r.json();
      if (d.thinking_levels && d.thinking_levels.length) levels = d.thinking_levels;
      retry = !!d.detected;
    } catch (e) {
      // A failed fetch used to cache the fallback with no retry scheduled, and
      // the picker stayed at "model default" until a full reload. Ask again.
      retry = true;
    }
    thinkCache[ref] = { levels, at: Date.now() };
    const tries = thinkRetries[ref] || 0;
    if (retry && tries < 8) {
      // the probe was still running (or the fetch failed); ask again shortly.
      // Bounded so a model that never answers stops polling instead of spinning
      // forever; a later render re-fetches anyway once the fallback expires.
      thinkRetries[ref] = tries + 1;
      setTimeout(() => { delete thinkCache[ref]; if (cur() && ((cur().model) || info.default || '') === ref) renderThinkSelect(); }, 4000);
    } else if (!retry) {
      delete thinkRetries[ref];
    }
  }
  if (thinkSelect.dataset.ref !== ref || thinkSelect.options.length !== levels.length) {
    thinkSelect.dataset.ref = ref;
    thinkSelect.innerHTML = '';
    for (const l of levels) {
      const opt = document.createElement('option');
      opt.value = l;
      opt.textContent = l === 'default' ? 'model default' : l;
      thinkSelect.appendChild(opt);
    }
  }
  const want = (s && s.thinking && levels.indexOf(s.thinking) >= 0) ? s.thinking : levels[0];
  thinkSelect.value = want;
  // The record is what gets sent, so a record naming a rung this model does not have
  // would run at a level the interface is not showing. Adopt what is displayed.
  if (s && s.thinking !== want) {
    s.thinking = want;
    localStorage.setItem('tacit.thinking', want);
    if (ws && ws.readyState === 1) {
      ws.send(JSON.stringify({ type: 'set_thinking_level', level: want }));
    }
  }
}

async function loadInfo() {
  try {
    const r = await fetch('/api/info');
    info = await r.json();
  } catch (e) { /* keep defaults */ }
  // The brand slot states which checkout this is. It used to hold a hardcoded
  // "Default Harness"; a claim about the active profile that no code ever
  // wrote, and that stopped being true the moment a second profile existed.
  const brand = document.getElementById('brandVersion');
  if (brand) {
    // `hidden` is the pre-fetch state, not the resting one. style.css pins
    // `[hidden] { display: none !important }`, so writing text into the span is
    // not enough; the attribute has to be cleared here or the version sits in
    // the DOM invisible forever, while every source-level assertion about this
    // element keeps passing.
    brand.textContent = info.version || 'version unknown';
    brand.hidden = false;
  }
  renderModelPickers();
  renderThinkSelect();
  // no permanent status widget; surface problems only, once per outage
  if (!info.llm_online && !llmWarned) {
    llmWarned = true;
    toast(`LLM unreachable · ${(info.llm_url || '').replace(/^https?:\/\//, '')}`, true);
  } else if (info.llm_online) llmWarned = false;
  if (info.default && !localStorage.getItem('tacit.seen')) {
    // first-ever load (or old registry): migrate legacy/default model picks
    localStorage.setItem('tacit.seen', '1');
    const known = new Set((info.models || []).map(m => m.id));
    sessions.forEach(s => {
      if (!s.model || !known.has(s.model) || s.model === info.default) {
        s.model = info.default;
      }
    });
    persist();
    renderModelPickers();
  }
  renderModelChip();
}

// ── wiring ───────────────────────────────────────────────────────────
$('#newChatBtn').addEventListener('click', () => {
  const s = newSession(true);
  endStreamQuiet();
  renderTranscript(s);
  renderModelChip();
  renderTokMeter();
  attachCurrent();
  pickTagline();
  inputEl.focus();
});

function applyModelSelection(id) {
  const s = cur();
  if (!s || !id || s.model === id) { renderModelChip(); return; }
  s.model = id;
  localStorage.setItem('tacit.model', s.model);
  persist(); renderModelChip();
  syncSessionMetadata(s);
  if (ws && ws.readyState === 1) {
    // Live model switch: do NOT respawn, keep the existing conversation context.
    ws.send(JSON.stringify({ type: 'set_model', model: s.model }));
  }
  toast('Model switched');
}

providerSelect.addEventListener('change', () => {
  const models = modelsByProvider().get(providerSelect.value) || [];
  if (!models.length) return;
  const pick = (models.find(m => m.id === info.default) || models[0]).id;
  renderModelSelect();          // refill the model list for this provider
  modelSelect.value = pick;     // prefer the registry default inside the provider
  applyModelSelection(pick);
});

modelSelect.addEventListener('change', () => applyModelSelection(modelSelect.value));

thinkSelect.addEventListener('change', () => {
  const s = cur();
  s.thinking = thinkSelect.value;
  localStorage.setItem('tacit.thinking', s.thinking);
  persist();
  if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'set_thinking_level', level: s.thinking }));
  toast(`Thinking level: ${s.thinking} (applies live)`);
});

// bridge for harness.js; it edits the registry, then asks us to refresh
window.Tacit = {
  refreshInfo: async () => { await loadInfo(); renderModelChip(); },
  toast: (t, e) => toast(t, e),
};

$('#modeSeg').addEventListener('click', e => {
  const btn = e.target.closest('button[data-mode]');
  if (!btn) return;
  const s = cur();
  if (!s || s.mode === btn.dataset.mode) return;
  s.mode = btn.dataset.mode;
  localStorage.setItem('tacit.mode', s.mode);
  document.querySelectorAll('#modeSeg button').forEach(b =>
    b.classList.toggle('active', b === btn));
  persist(); renderModelChip(); syncSessionMetadata(s);
  // A mode change changes the session you are looking at. It does not ask for a new
  // one. Stage 1b made this click also create a session, on the stated theory that
  // the transcript could not cross a mode boundary; carrying it is what the app did
  // before Stage 1b and it worked, so the old behaviour is the specification here.
  // The mode is already set in place above and landed in the store by
  // syncSessionMetadata(); the next turn builds its prompt from the record.
  toast(s.mode === 'agent' ? 'Agent mode: tools on'
                           : 'Chat mode: pure conversation');
});

// At or under the 760px breakpoint the sidebar is an off-canvas drawer laid over the
// transcript (style.css: `.sidebar.open`, plus the scrim at `.app:has(.sidebar.open)::after`).
// The scrim has been painted for ages and nothing ever listened for a tap on it, which is
// how a panel that only its own button can close ships green. Three ways out, all of them
// the ones a hand on a phone actually reaches for: tap away, Escape, and picking a session.
function drawerOpen() {
  return innerWidth <= 760 && $('#sidebar').classList.contains('open');
}

function closeDrawer() {
  if (drawerOpen()) $('#sidebar').classList.remove('open');
}

$('#sidebarToggle').addEventListener('click', () => {
  const sb = $('#sidebar');
  if (innerWidth <= 760) sb.classList.toggle('open');
  else sb.classList.toggle('hidden');
});

// ── the sidebar's session filter ─────────────────────────────────────
// Bound to renderSessionList as a view: the explorer keeps its folders, its
// drag zones and its working dots, and the filter only decides which rows are
// drawn. Enter on the field or the focus shortcut below lands on it, so a
// person with four hundred sessions can reach a name in two keys.
sessionFilterInput = $('#sessionSearch');
// ── transcript hits under the filter ─────────────────────────────────
// The filter answers "which session is called X". This answers "which session
// said Y", which is the question after a few hundred turns. One box, two kinds
// of answer, because a person searching their own history should not have to
// know which of the two they meant.
const xsearchBox = $('#xsearch'), xsearchList = $('#xsearchList'), xsearchCount = $('#xsearchCount');
let xsearchSeq = 0;

function markSpans(text, spans) {
  // The server sends exact [start, end) offsets into this snippet, so the marks
  // are the match rather than a re-guess of it.
  let out = '', cur = 0;
  (spans || []).forEach((sp) => {
    const a = sp[0], b = sp[1];
    if (a < cur || b > text.length) return;
    out += esc(text.slice(cur, a)) + '<mark>' + esc(text.slice(a, b)) + '</mark>';
    cur = b;
  });
  return out + esc(text.slice(cur));
}

function renderXSearch(hits, why) {
  if (!xsearchBox) return;
  const rows = hits || [];
  xsearchBox.hidden = !rows.length;
  if (xsearchCount) xsearchCount.textContent = String(rows.length) + (why ? ' +' : '');
  if (!xsearchList) return;
  xsearchList.innerHTML = rows.map((h) => `
    <button class="xsearch-row" data-sid="${esc(h.sid)}" data-mid="${esc(h.mid || '')}">
      <span class="xs-title">${esc(h.title || h.sid)}</span>
      <span class="xs-snip">${markSpans(h.snippet || '', h.spans)}</span>
      <span class="xs-meta">${esc(h.field)} · ${esc(fmtDay(h.updated))}${h.truncated ? ' · partial' : ''}</span>
    </button>`).join('');
}

function fmtDay(ts) {
  if (!ts) return '?';
  const d = new Date(ts * 1000);
  return isNaN(d) ? '?' : d.toLocaleDateString();
}

function fetchXSearch(q) {
  if (!xsearchBox) return;
  if (!q || q.trim().length < 2) { renderXSearch([]); return; }
  // A response that arrives after a newer keystroke is discarded rather than
  // drawn: the box shows what the last query asked for, or nothing.
  const seq = ++xsearchSeq;
  fetch('/api/sessions/search?q=' + encodeURIComponent(q) + '&limit=12')
    .then((r) => r.json())
    .then((d) => { if (seq === xsearchSeq) renderXSearch(d.hits, d.truncated ? d.why : ''); })
    .catch(() => { if (seq === xsearchSeq) renderXSearch([]); });
}

let xsearchTimer = null;
if (xsearchList) xsearchList.addEventListener('click', (e) => {
  const row = e.target.closest('.xsearch-row');
  if (!row) return;
  const sid = row.dataset.sid;
  if (sid !== activeId) switchSession(sid);
  closeDrawer();
  // Land on the message that matched, not on the top of the transcript. The mid
  // is the stored row's own id, so the index is looked up rather than guessed.
  setTimeout(() => {
    const s = sessions.find((x) => x.id === sid);
    if (!s) return;
    const idx = (s.messages || []).findIndex((m) => m && m.mid === row.dataset.mid);
    const el = messagesEl.querySelectorAll('.msg')[Math.max(0, idx)];
    if (el) {
      el.scrollIntoView({ block: 'center' });
      el.classList.add('xs-flash');
      setTimeout(() => el.classList.remove('xs-flash'), 1600);
    }
  }, 120);
});

if (sessionFilterInput) {
  sessionFilterInput.addEventListener('input', () => {
    renderSessionList();
    clearTimeout(xsearchTimer);
    const q = sessionFilterInput.value;
    xsearchTimer = setTimeout(() => fetchXSearch(q), 220);
  });
  sessionFilterInput.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      sessionFilterInput.value = ''; renderSessionList(); renderXSearch([]);
    }
    if (e.key === 'Enter') {
      e.preventDefault();                       // it is a browser default on search-less text too
      const first = sessionListEl.querySelector('.session-item:not(.folder)');
      if (first) first.click();
    }
  });
}

// Capture phase on purpose. The scrim is a `::after` on `.app`, so a tap on it arrives as a
// click on the shell; and a row that stops propagation still has to dismiss the drawer that
// is covering the transcript the person just chose.
document.addEventListener('click', (e) => {
  if (!drawerOpen()) return;
  if (e.target.closest('#sidebar') || e.target.closest('#sidebarToggle')) return;
  closeDrawer();
}, true);

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') closeDrawer();
});

inputEl.addEventListener('input', () => {
  inputEl.style.height = 'auto';
  inputEl.style.height = Math.min(inputEl.scrollHeight, 200) + 'px';
});
inputEl.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(inputEl.value); inputEl.value = ''; inputEl.style.height = 'auto'; }
});
sendBtn.addEventListener('click', () => { send(inputEl.value); inputEl.value = ''; inputEl.style.height = 'auto'; });
stopBtn.addEventListener('click', stop);

// task strip: click the count line to expand/collapse; ✕ hides it for this
// visit of the session (it returns when the list changes again)
const taskStrip = $('#taskStrip');
if (taskStrip) {
  $('#taskStripCount').addEventListener('click', () => {
    const list = $('#taskStripList');
    if (list) list.hidden = !list.hidden;
  });
  $('#taskStripClose').addEventListener('click', () => {
    taskStrip.hidden = true;
    taskStrip._dismissed = true;
  });
}

// ── autonomy dial ────────────────────────────────────────────────────
// Under the composer, not in Settings: this is the control a person reaches for
// between messages, and a setting three clicks away is a setting nobody changes.
// 0 asks at the first obstacle, 7 is the shipped behaviour, 10 decides alone.
const autoLevel = $('#autoLevel');
const autoVal = $('#autoVal');
const autoBand = $('#autoBand');

function paintAutonomy(n, band) {
  if (autoLevel) autoLevel.value = String(n);
  if (autoVal) autoVal.textContent = String(n);
  if (autoBand) autoBand.textContent = band || '';
}

async function loadAutonomyDial() {
  try {
    const r = await fetch('/api/harness/autonomy-level');
    if (!r.ok) return;
    const d = await r.json();
    if (d && d.ok) paintAutonomy(d.autonomy_level, d.band);
  } catch (e) { /* offline: the dial keeps the value in its markup */ }
}

if (autoLevel) {
  autoLevel.addEventListener('input', () => {
    if (autoVal) autoVal.textContent = autoLevel.value;
  });
  autoLevel.addEventListener('change', async () => {
    try {
      const r = await fetch('/api/harness/autonomy-level', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ level: Number(autoLevel.value) }),
      });
      const d = await r.json();
      if (!d || !d.ok) { toast('could not set the autonomy level', true); return; }
      paintAutonomy(d.autonomy_level, d.band);
      toast(`autonomy ${d.autonomy_level} (${d.band})`);
    } catch (e) { toast('could not set the autonomy level', true); }
  });
}

// ── plan mode UI ─────────────────────────────────────────────────────
const planToggle = $('#planToggle');
const planStrip = $('#planStrip');

function setPlanMode(on) {
  planModeOn = on;
  planToggle.classList.toggle('active', on);
  refreshPlaceholder();
}
planToggle.addEventListener('click', () => setPlanMode(!planModeOn));

function renderPlanStatus(m) {
  planStrip.hidden = false;
  // A new plan starts at decomposing and nothing else does, so this is where the
  // previous draft is dropped. Left in place, the approval card of a later plan
  // would show the text of the one before it.
  if (m.phase === 'decomposing') planText = '';
  const phaseLabel = {
    decomposing: '1 · Decomposing request',
    exploring: '2 · Exploring the codebase',
    questions: '3 · Preparing questions',
    awaiting_answers: '4 · Your answers',
    synthesizing: '5 · Writing the plan',
    cancelled: 'Cancelled',
    failed: 'Failed',
  }[m.phase] || m.phase;
  const steps = ['decomposing', 'exploring', 'questions', 'awaiting_answers', 'synthesizing'];
  const idx = steps.indexOf(m.phase);
  let html = `<div class="ps-head"><span class="ps-icon"></span><span class="ps-phase">${esc(phaseLabel)}</span>`;
  if (m.detail) html += `<span class="ps-detail">${esc(m.detail)}</span>`;
  html += `<button class="ps-cancel" id="psCancel">Cancel</button></div>`;
  if ((m.explorers || []).length) {
    html += '<div class="ps-explorers">' + m.explorers.map(e => `
      <div class="ps-exp ${e.state}">
        <span class="ps-exp-dot"></span>
        <span class="ps-exp-label">${esc(e.label || '')}</span>
        <span class="ps-exp-act">${esc(e.activity || '')}</span>
      </div>`).join('') + '</div>';
  }
  if (idx >= 0) {
    html += `<div class="ps-progress"><div class="ps-progress-bar" style="width:${(idx + 1) / steps.length * 100}%"></div></div>`;
  }
  planStrip.innerHTML = html;
  const cancel = $('#psCancel');
  if (cancel) cancel.addEventListener('click', () => {
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'plan_abort' }));
  });
  scrollBottom();
}

function renderPlanQuestions(questions) {
  planStrip.hidden = false;
  let html = `<div class="ps-head"><span class="ps-icon"></span><span class="ps-phase">4 · Clarifying questions</span>
    <span class="ps-detail">answer to shape the plan, or skip</span></div><div class="pq-list">`;
  questions.forEach((q, i) => {
    html += `<div class="pq-item" data-q="${i}">
      <div class="pq-q">${esc(q.q)}</div>
      <div class="pq-opts">` +
      (q.options || []).map(o =>
        `<button class="pq-opt" data-opt="${esc(o)}">${esc(o)}</button>`).join('') +
      `<button class="pq-opt other">Other…</button>
      </div>
      <input class="pq-typed" placeholder="type your own answer…" hidden>
    </div>`;
  });
  html += `</div><div class="pq-actions">
    <button class="ho-btn primary" id="pqSubmit">Continue with these answers</button>
    <button class="ho-btn" id="pqSkip">Skip questions</button>
  </div>`;
  planStrip.innerHTML = html;

  const answers = {};
  planStrip.querySelectorAll('.pq-opt').forEach(btn => {
    btn.addEventListener('click', () => {
      const item = btn.closest('.pq-item');
      const q = item.dataset.q;
      if (btn.classList.contains('other')) {
        item.querySelector('.pq-typed').hidden = false;
        item.querySelector('.pq-typed').focus();
        return;
      }
      item.querySelectorAll('.pq-opt').forEach(b => b.classList.remove('picked'));
      btn.classList.add('picked');
      answers[q] = btn.dataset.opt;
    });
  });
  planStrip.querySelectorAll('.pq-typed').forEach(inp => {
    inp.addEventListener('input', () => { answers[inp.closest('.pq-item').dataset.q] = inp.value; });
  });

  const formatAnswers = (skipped) => questions.map((q, i) => {
    const a = skipped ? '(skipped)' : (answers[i] || '(no answer)');
    return `Q: ${q.q}\nA: ${a}`;
  }).join('\n\n');

  $('#pqSubmit').addEventListener('click', () => {
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'plan_answers', answers: formatAnswers(false) }));
    renderPlanStatus({ phase: 'synthesizing', detail: 'answers received. Writing the plan…', explorers: [] });
  });
  $('#pqSkip').addEventListener('click', () => {
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'plan_answers', answers: formatAnswers(true) }));
    renderPlanStatus({ phase: 'synthesizing', detail: 'questions skipped. Writing the plan…', explorers: [] });
  });
}

function planBody(text) {
  // The draft is the thing being approved, so it is the thing the card has to
  // show: plan_ready is the only event that carries the text, and a card with
  // three buttons and no plan asks for approval of nothing. It comes back as
  // markdown from the synthesise pass, so it goes through the same renderer the
  // transcript uses. The strip is short and a real plan is not, so the body
  // scrolls instead of pushing the composer off the bottom of the screen.
  if (!text) return '';
  // .msg-content is not decoration: every markdown rule in the stylesheet is
  // scoped to it, so a plan drawn without that class gets browser defaults:
  // full-size headings and unstyled code. The plan is the agent's own prose
  // about the codebase, so it is rendered the way the agent's prose is rendered.
  return `<div class="msg-content pr-body">${md(text)}</div>`;
}

function renderPlanReady(text) {
  planStrip.hidden = false;
  planText = text || '';
  planStrip.innerHTML = `
    <div class="ps-head"><span class="ps-icon"></span><span class="ps-phase">Plan draft ready</span>
      <span class="ps-detail">approve to save it under ~/.tacit/plans/ and write it into the project</span></div>
    ${planBody(planText)}
    <div class="pr-actions">
      <button class="ho-btn primary" id="prApprove">Approve plan</button>
      <button class="ho-btn" id="prReject">Reject</button>
      <button class="ho-btn" id="prHide">Dismiss</button>
    </div>`;
  $('#prApprove').addEventListener('click', () => {
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'plan_approve', approved: true }));
  });
  $('#prReject').addEventListener('click', () => {
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'plan_approve', approved: false }));
  });
  $('#prHide').addEventListener('click', hidePlanStrip);
}

function renderPlanApproved(info) {
  // Drawn from two sources that must look the same: the plan_approved event and
  // the snapshot a reload gets from hello. Both carry plan_file, the file under
  // ~/.tacit/plans. There is one copy now, not two: the approval used to also
  // write the project's PLAN.md and to refuse to overwrite a PLAN.md the person
  // had written themselves, which is why this line had to name two files and say
  // which one did not happen. It names the one file that always lands, and the
  // server's own sentence (what Implement will do with it) rides in the tooltip.
  planStrip.hidden = false;
  planStrip.innerHTML = `
    <div class="ps-head"><span class="ps-icon ok"></span>
      <span class="ps-phase">Plan approved & saved</span>
      <span class="ps-detail" title="${esc(info.message || '')}">${esc(info.plan_file || '')}</span></div>
    ${planBody(planText || info.text || '')}
    <div class="pr-actions">
      <button class="ho-btn primary" id="plImplement">Implement now</button>
      <button class="ho-btn" id="plLater">Later (choose Implement in the menu)</button>
    </div>`;
  $('#plImplement').addEventListener('click', () => {
    // Stage 1b: the server creates the fresh session and returns its
    // id; the rpc_response handler adopts it and opens its socket.
    // No streaming bubble here, this session's turn is over.
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'plan_implement' }));
    hidePlanStrip();
  });
  $('#plLater').addEventListener('click', hidePlanStrip);
}

function restorePlanStrip(p) {
  // hello carries the plan the session is actually on. The strip is drawn from
  // events, and events that streamed past are gone for good, so without this a
  // reload or a switch-back showed an empty strip over a plan that was still
  // running, or still waiting for answers; on the server. The snapshot is the
  // same state those events drew, so each phase maps back onto its renderer.
  // Null means no plan, which must clear a strip left from the session this
  // socket replaced.
  if (!p || p.cancelled) { planLive = false; hidePlanStrip(); return; }
  // The phase is not the whole story, so the data decides. A finished plan is
  // still phase 'synthesizing' (plan_ready carries the text and never moves the
  // phase), and an approved one is indistinguishable from it by phase alone;
  // saved and text say what actually exists. `running` is the server's answer to
  // a question the client cannot ask: a snapshot whose thread died with the last
  // server must not come back as a live strip holding the composer shut.
  planLive = !!p.running;
  planText = p.text || '';
  if (p.saved) return renderPlanApproved(p);
  if (p.text) return renderPlanReady(p.text);
  if (p.phase === 'awaiting_answers' && (p.questions || []).length) {
    return renderPlanQuestions(p.questions);
  }
  if (planLive) {
    renderPlanStatus({ phase: p.phase || '', detail: p.detail || '',
                       explorers: p.explorers || [] });
    return;
  }
  hidePlanStrip();
}

function hidePlanStrip() { planStrip.hidden = true; planStrip.innerHTML = ''; }

// ── image attachments ────────────────────────────────────────────────
const attachRow = $('#attachRow');
$('#attachBtn').addEventListener('click', () => $('#fileInput').click());
$('#fileInput').addEventListener('change', e => {
  for (const f of e.target.files) {
    if (!f.type.startsWith('image/')) continue;
    const reader = new FileReader();
    reader.onload = () => {
      const data = String(reader.result).split(',')[1];   // strip data: prefix
      attachments.push({ data, mimeType: f.type, name: f.name });
      renderAttachRow();
    };
    reader.readAsDataURL(f);
  }
  e.target.value = '';
});

function renderAttachRow() {
  if (!attachments.length) { attachRow.hidden = true; attachRow.innerHTML = ''; return; }
  attachRow.hidden = false;
  attachRow.innerHTML = attachments.map((a, i) => `
    <span class="att-chip">
      <img src="data:${a.mimeType};base64,${a.data}" alt="">
      <span>${esc(a.name)}</span>
      <button data-i="${i}" title="Remove attachment" aria-label="Remove attachment">${icon('close')}</button>
    </span>`).join('');
  attachRow.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    attachments.splice(+b.dataset.i, 1);
    renderAttachRow();
  }));
}

// ── session actions menu ─────────────────────────────────────────────
const sessMenu = $('#sessMenu');
let sessMenuOpen = false;
function closeSessMenu() { sessMenuOpen = false; sessMenu.classList.remove('open'); }
function openSessMenu() { sessMenuOpen = true; sessMenu.classList.add('open'); }
$('#sessMenuBtn').addEventListener('click', e => {
  e.stopPropagation();
  sessMenuOpen ? closeSessMenu() : openSessMenu();
});
document.addEventListener('click', () => { if (sessMenuOpen) closeSessMenu(); });
sessMenu.addEventListener('click', e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  e.stopPropagation();
  closeSessMenu();
  if (btn.dataset.act === 'rename') { startRenameTop(); return; }   // local-only, no ws needed
  if (!ws || ws.readyState !== 1) return toast('Not connected', true);
  const act = btn.dataset.act;
  if (act === 'stats') ws.send(JSON.stringify({ type: 'get_session_stats' }));
  else if (act === 'compact') { ws.send(JSON.stringify({ type: 'compact' })); toast('Compacting context…'); }
  else if (act === 'fork') { ws.send(JSON.stringify({ type: 'fork' })); toast('Forking session…'); }
  else if (act === 'clone') { ws.send(JSON.stringify({ type: 'clone_session' })); toast('Cloning session…'); }
});

// topbar title: double-click to rename inline
$('#topTitle').addEventListener('dblclick', () => startRenameTop());


// one renderer for session stats; used by the stats RPC and by any
// queue_update carrying the same fields, so the two cannot drift apart
function applySessionStats(d) {
  if (!d) return;
  const tok = d.tokens || {};
  toast(`msgs ${d.totalMessages ?? '?'} · tools ${d.toolCalls ?? '?'} · tokens ${tok.total ?? '?'} · ctx ${d.contextUsage?.percent != null ? d.contextUsage.percent.toFixed(0) + '%' : '?'}`, false);
  // reconcile the topbar meter with the agent's own counters
  const s = cur();
  if (s && d.tokens) {
    s.usage = {
      tokens: { input: tok.input || 0, output: tok.output || 0,
                cacheRead: tok.cacheRead || 0, cacheWrite: tok.cacheWrite || 0,
                total: tok.total || 0 },
      context: { tokens: d.contextUsage?.tokens ?? null,
                 window: d.contextUsage?.contextWindow || (s.usage && s.usage.context?.window) || 0,
                 percent: d.contextUsage?.percent ?? null, reserve: 16384 },
      compacting: false,
    };
    renderTokMeter();
  }
}

function handleRpcResponse(m) {
  if (m.command === 'get_session_stats' && m.ok && m.data) {
    applySessionStats(m.data);
  } else if (m.command === 'steer' || m.command === 'follow_up') {
    if (!m.ok) toast('Steer failed: ' + (m.error || ''), true);
  } else if (m.command === 'compact') {
    const d = m.data || {};
    // Say what the fold did, and which model wrote the note: TACIT_COMPACT_MODEL
    // can nominate another one and has no Settings surface, so this is the only
    // place a person can see it.
    toast(m.ok
      ? `Context compacted: ${d.compacted} messages, ~${fmtTok(d.saved_tokens || 0)} tokens freed, note by ${d.model || 'the session model'}`
      : ('Compact failed: ' + (m.error || '')), !m.ok);
  } else if (m.command === 'export_html') {
    if (m.ok && m.data && m.data.path) toast('Exported to ' + m.data.path);
    else toast('Export failed: ' + (m.error || ''), true);
  } else if (m.command === 'get_state') {
    if (m.ok && m.data) renderTokMeter();
  } else if (m.command === 'bash') {
    if (m.ok && m.data) toast(`command finished (exit ${m.data.code ?? 0})`);
    else toast('command failed: ' + (m.error || ''), true);
  } else if (m.command === 'fork' || m.command === 'clone') {
    if (m.ok && m.data && m.data.sid) adoptSession(m.data.sid, m.command === 'fork' ? 'Forked. Continuing from the copy' : 'Cloned');
    else toast((m.command === 'fork' ? 'Fork' : 'Clone') + ' failed: ' + (m.error || ''), true);
  } else if (m.command === 'plan_implement') {
    if (m.ok && m.data && m.data.sid) {
      adoptSession(m.data.sid, 'Implementing in a fresh session');
    } else {
      toast('Implement failed: ' + (m.error || ''), true);
    }
  }
}

$('#suggestions').addEventListener('click', e => {
  const chip = e.target.closest('.chip');
  if (chip) send(chip.dataset.s);
});

// ── the toast region ─────────────────────────────────────────────────
// One fixed element with one timer: two notices inside two seconds and the
// first was never read. The region is a column like the settings overlay it
// sits beside, each entry carries an icon whose colour is the only status
// signaller, and an error lives as long as an error needs to. Text goes in
// through a text node — an error often quotes a server line — and a click
// dismisses the entry it is on.
const toastRegion = document.getElementById('toastRegion');
function toast(text, isError) {
  if (!toastRegion) return;
  const item = document.createElement('div');
  item.className = 'toast' + (isError ? ' error' : '');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  // The glyph is the only status signaller: the check says finished, the cross
  // says failed, and the colour underneath them is the border doing the same job
  // it always did.
  path.setAttribute('d', isError ? 'M6 6l12 12M18 6L6 18' : 'M4.5 12.5 9.5 17.5 19.5 6.5');
  path.setAttribute('stroke', 'currentColor');
  path.setAttribute('stroke-width', '2');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  svg.appendChild(path);
  item.appendChild(svg);
  item.appendChild(document.createTextNode(String(text ?? '')));
  item.addEventListener('click', () => item.remove());
  toastRegion.appendChild(item);
  // The region reads as a list, not a stack that pushes the viewport: the oldest
  // of four gives way, which is more than anyone reads back to.
  while (toastRegion.children.length > 4) toastRegion.firstElementChild.remove();
  setTimeout(() => item.remove(), isError ? 5000 : 2200);
}

// ── in-app confirm ───────────────────────────────────────────────────
// `window.Tacit.confirm` and the #confirmOverlay markup shipped two revamps
// apart, and `confirmFrontier` shipped with the export instead of with a body:
// the first T.confirm call to reach the person threw a ReferenceError inside the
// handler before its own window.confirm fallback could run (platform.js's
// ternary chose the bridge precisely because the key exists). This is the
// implementation that pair always wanted, wired to the markup the page already
// ships rather than a second dialog. Every path resolves exactly once — either
// button, Escape, the overlay cover, or the page unloading mid-choice, which
// resolves false because an unload means nobody accepted.
let confirmResolve = null;
function confirmFrontier({ title = 'Confirm', body = '', okLabel = 'Confirm', danger = false } = {}) {
  const overlay = $('#confirmOverlay');
  if (!overlay) return Promise.resolve(window.confirm(String(body || title)));
  $('#confirmTitle').textContent = title;
  $('#confirmBody').textContent = String(body || '');
  const ok = $('#confirmOk');
  ok.textContent = okLabel;
  ok.classList.toggle('danger', !!danger);
  let settled = false;
  const settle = (value) => {
    if (settled) return;                    // double Enter, Enter then Escape, both fire
    settled = true;
    const resolve = confirmResolve; confirmResolve = null;
    overlay.hidden = true;
    document.removeEventListener('keydown', keyConfirm);
    window.removeEventListener('beforeunload', unloadConfirm);
    resolve(value);
  };
  const keyConfirm = (e) => {
    if (e.key === 'Escape') { e.preventDefault(); settle(false); }
    else if (e.key === 'Enter') { e.preventDefault(); settle(true); }
  };
  const unloadConfirm = () => settle(false);
  ok.onclick = () => settle(true);
  $('#confirmCancel').onclick = () => settle(false);
  overlay.onclick = (e) => { if (e.target === overlay) settle(false); };
  document.addEventListener('keydown', keyConfirm);
  window.addEventListener('beforeunload', unloadConfirm);
  overlay.hidden = false;
  ok.focus();
  return new Promise((resolve) => { confirmResolve = resolve; });
}

const termOverlay = $('#termOverlay'), termOut = $('#termOut'), termIn = $('#termIn');
const termCwd = $('#termCwd'), termShellName = $('#termShellName'), termPrompt = $('#termPrompt');
let termHistory = [], termHistIdx = -1, termBusy = false;

function termPrint(text, cls) {
  const line = document.createElement('div');
  if (cls) line.className = cls;
  line.textContent = text;
  termOut.appendChild(line);
  termOut.scrollTop = termOut.scrollHeight;
}

function openTerminal() {
  termOverlay.hidden = false;
  if (!termOut.childElementCount) {
    termPrint('Tacit terminal. Commands run in the workspace', 'term-note');
  }
  const s = cur();
  termCwd.textContent = (s && s.workdir) || '';
  termIn.focus();
}

function closeTerminal() { termOverlay.hidden = true; }

async function termRun(cmd) {
  if (!cmd.trim() || termBusy) return;
  termBusy = true;
  termHistory.push(cmd);
  termHistIdx = termHistory.length;
  termPrint(`> ${cmd}`, 'term-echo');
  termIn.value = '';
  const s = cur();
  try {
    const r = await fetch('/api/terminal', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ command: cmd, project: (s && s.workdir) || '',
                             session: (s && s.id) || '' }),
    });
    const d = await r.json();
    if (d.cwd) termCwd.textContent = d.cwd;
    if (d.shell) termShellName.textContent = d.shell;
    if (d.stdout) termPrint(d.stdout.replace(/\n$/, ''), 'term-stdout');
    if (d.stderr) termPrint(d.stderr.replace(/\n$/, ''), 'term-stderr');
    if (!d.ok) termPrint(d.error || 'command failed', 'term-stderr');
    else if (d.code) termPrint(`[exit ${d.code}]`, 'term-note');
  } catch (e) {
    termPrint(`failed: ${e.message || e}`, 'term-stderr');
  }
  termBusy = false;
  termIn.focus();
}

$('#termBtn').addEventListener('click', openTerminal);
$('#termClose').addEventListener('click', closeTerminal);
$('#termClear').addEventListener('click', () => { termOut.innerHTML = ''; termIn.focus(); });
termOverlay.addEventListener('click', e => { if (e.target === termOverlay) closeTerminal(); });
termIn.addEventListener('keydown', e => {
  if (e.key === 'Enter') { e.preventDefault(); termRun(termIn.value); }
  else if (e.key === 'Escape') closeTerminal();
  else if (e.key === 'ArrowUp') {
    if (termHistIdx > 0) { termHistIdx -= 1; termIn.value = termHistory[termHistIdx] || ''; }
    e.preventDefault();
  } else if (e.key === 'ArrowDown') {
    if (termHistIdx < termHistory.length - 1) {
      termHistIdx += 1;
      termIn.value = termHistory[termHistIdx] || '';
    } else {
      termHistIdx = termHistory.length;
      termIn.value = '';
    }
    e.preventDefault();
  }
});
document.addEventListener('keydown', e => {
  if (termOverlay.hidden) return;
  if (e.key === 'Escape') closeTerminal();
  else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'l') {
    e.preventDefault();
    termOut.innerHTML = '';
  }
});

// No session is created here. A session exists because the user asked for one,
// never because a page was loaded. Everything below tolerates an empty list.
if (!activeId || !sessions.find(s => s.id === activeId)) {
  activeId = sessions.length ? sessions[0].id : null;
}

// init mode seg from session
(function initSeg() {
  const s = cur();
  // Guard: a missing session used to throw here and abort the ENTIRE module,
  // which killed boot()/connect() and left the UI on "connecting...".
  if (!s) return;
  document.querySelectorAll('#modeSeg button').forEach(b =>
    b.classList.toggle('active', b.dataset.mode === s.mode));
})();
updateSteerHint();

// Boot: the socket goes up FIRST, then the data arrives.
// `sessions` and `activeId` are restored from localStorage synchronously at the
// top of this module, so there is already a valid session to attach to before a
// single byte has been fetched. Booting the other way round - await the registry,
// then connect - made "connecting..." last exactly as long as that request, and
// the registry is a read of every session file on disk. Ordering it the other way
// costs nothing: `connectSession` reuses a socket that is already open, and a
// session the server does not know answers 4404 and is adopted, which is the
// path that already exists for a relocated store.
(async function boot() {
  const bootId = activeId;
  if (bootId) connect();
  await initSessions();
  // The registry may name a different active session, or supply the first one on
  // a browser with no stored state. Only then is a second connect needed; calling
  // it unconditionally would close and reopen a socket still mid-handshake.
  if (activeId !== bootId) connect();
  await loadInfo();
  await loadSoundPref();
  await loadAutonomyDial();
  renderModelPickers();
  renderThinkSelect();
  renderModelChip();
  updateSteerHint();
  startStatesPoll();          // the left-bar activity indicators
  inputEl.focus();
})();

// Public surface for sibling panels (harness.js, git.js). Both load after this file.
pickTagline();

window.Tacit = Object.assign(window.Tacit || {}, {
  getSid: () => activeId,
  getWorkdir: () => { const s = cur(); return (s && s.workdir) || ''; },
  refreshInfo: () => loadInfo(),
  refreshSoundPref: () => loadSoundPref(),
  // Settings > Tools auditions the four chimes through this, past both switches
  previewChimes: () => previewChimes(),
  // Settings > Appearance sets transcript density through this
  setDensity: (id) => applyDensity(id),
  pickDir: ({ key = 'workspace', ...opts } = {}) => openFsPicker(key, opts),
  // the assistant panel shares this one socket rather than opening its own
  sendMessage: (obj) => { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); },
  toast,
  confirm: (opts) => confirmFrontier(opts),
  // and this renderer: the assistant's answers are markdown from the same source
  md: (src) => md(src),
  liveRows: () => liveRows(),
  // Brain Surgeon writes record rows back to the session. Only the model is
  // replaced here, deliberately: a mid-turn re-render would wipe the live bubble
  // that every arriving event is still being written into. The record is now
  // correct, so the next render - turn end, reload, or reopening the session -
  // shows the edit, and nothing about the running turn is disturbed.
  reloadTranscript: (messages) => {
    const s = cur();
    if (!s || !Array.isArray(messages)) return false;
    s.messages = messages;
    return true;
  },
});
})();
