# Tacit improvement plan - closing the delta with Hermes and DSH

Ordered so every phase lands on its own, keeps the suite green, and can be
run with a single instruction. Each phase is a feature with its own tests and
docs work; nothing optional turns on by default, and every phase ends with
`python -m unittest discover -s tests -t .` passing except the seven
pre-existing failures already on the untouched tree (3 in test_evidence, 2 in
test_mechanism_switches, 2 in TestCommitIdentity - verified on the clean
tree at 811c86c).

Reference material: the two upstream repos, re-cloned fresh when a phase
starts (the /tmp copies do not survive a reboot):

```sh
git clone --depth 1 https://github.com/NousResearch/hermes-agent /tmp/hermes-agent
git clone --depth 1 https://github.com/deepseek-ai/deepseek-harness /tmp/deepseek-harness
```

House rules every phase inherits (from CONTRIBUTING.md):

- A new `TACIT_*` name must be read out of `os.environ` by name in
  `backend/config.py` (tests/test_docs.py scans for exactly that).
- Any added prompt text re-prices the published figures: re-measure and move
  the README + site/md numbers in the same change.
- Never cite a `path:line` you have not opened; add the line in agent.py at
  the point the docs already cite, or re-point the citation.
- Blocking code stays off the event loop; a feature that can be off by
  default IS off by default.

---

## Phase 1 - Queue a message into a busy session - DONE (2.23.0)

Shipped as planned: `backend/session_queue.py` (one JSON list per session under
`~/.tacit/queues`, bounded at 20, read on every call), `start_turn`'s busy branch
enqueues instead of only refusing, the turn epilogue offers the head of the line
before the autonomous chain, `queueWhileBusy` / `TACIT_QUEUE_BUSY` off by default,
`GET /api/sessions/{sid}/queue` plus three socket actions, and the dock under the
composer with next / send now / drop. 25 tests in `tests/test_session_queue.py`.
Deviation from the plan: the dock is painted from its own read route rather than
from the socket's opening sequence, because `hello → replay → session_ready` is a
contract other code reads.

Goal: a prompt typed while a turn runs is queued instead of refused. The
queued message is delivered as the next user turn when the running turn ends;
the person sees it in a queue dock and can cancel it before delivery.

Where it goes:

- `backend/turn_bus.py` + `backend/session_runtime.py`: per-session queue
  (plain file under `~/.tacit/queues/<session>.json`, same pattern as the
  spool), appended by the chat router when the session is busy.
- `backend/routers/chat.py`: accept a prompt during a busy turn, return a
  queued receipt, and pop the queue at turn end to feed the next turn.
- `static/`: a small dock under the input showing queued messages, one-click
  cancel and send-now.
- Preference: `queueWhileBusy` (off by default), env `TACIT_QUEUE_BUSY`.

Acceptance:

- A scripted busy session with a queued prompt delivers it as the next turn,
  in order, once, never twice.
- A stop (cancelled or failed turn) still delivers the queue; a delete clears
  it without touching the running turn.
- Tests: queue is FIFO, dedupes concurrent writers, survives a reload, and a
  queued prompt never bypasses the busy-session guard for API callers.

Port from: DSH `packages/core` queue (`agent.wake`, `session/resumeQueue`,
QueueDock resume action), commits `504`, `f83c` (Dec 2026).

## Phase 2 - Steer a running turn - ALREADY LANDED, finished here (2.24.0)

Most of this phase was already in the tree before the plan was written:
`session_runtime.steer` gives one accepted instruction one id and walks it through
`queued → delivered → applied | dropped | promoted`, the worker carries it over its
control stream, an unapplied steer is promoted into a new turn (bounded at three),
a stop drops it visibly, and the composer sends Enter as a steer while a turn runs.
What was missing was the part that makes a steer read as a steer: the wire row now
declares itself (`backend/agent.py:3481-3499`) because a plain user row appearing
mid-turn is indistinguishable from a new task, while the stored transcript keeps the
person's words exactly as typed (`backend/session_runtime.py:805-816`). The standing
prompt pays nothing for it - the marker is written at delivery, so a session that is
never steered never sees the sentence. Tests: `tests/test_steer.py` (25), including
the verbatim-record case.

Goal: a message can be injected into a running turn as steering. It rides the
next tool boundary as a clearly-marked system-tagged user note inside a tool
result, following the model's own replay rule; one marker shape, only one.

Where it goes:

- New `backend/steering.py`: the buffer, one ticket per submission, drained
  at each tool-call boundary in `agent.py`'s step loop.
- `agent.py`: where a call's events are drained, inject the steer note into
  the next result; on a step with no tool calls, the note rides the next
  round instead. A steer the turn ends without reading becomes the next
  user message (falls back to Phase 1's queue).
- The standing prompt gains one 2-line note about the marker shape - only in
  sessions where tools exist and the turn is interactive, not on one-shots.
- Preference: `steering` (off by default), env `TACIT_STEERING`.

Acceptance:

- A steer sent mid-turn lands exactly once, is marked as coming from the
  person (full user authority), and is never replayed as new on reload.
- A steer arriving after the last call is delivered after the turn, not lost.
- Off by default: with the switch off, a steer POST is a queue append (P1).

Port from: Hermes `agent/interrupt_control.py` (`SteerPart`, `_steer_parts`)
and the STEER_CHANNEL_NOTE in `agent/prompt_builder.py`.

## Phase 3 - LSP-verified turns - DONE (2.26.0)

Shipped in three commits: the layer itself (`backend/lsp/protocol.py`,
`client.py`, `manager.py`, `tools.py` and the config block, `86d317a`), then the
four tools with their request-time gating and the readonly policy entries, then
the write hook, the stop gate, the shutdown hook and the tests against
`tests/fake_lsp_server.py` (24 tests in `tests/test_lsp.py`).

Deviations from the plan, both deliberate:

- The four `lsp_*` schemas are **appended at request time** rather than added to
  `agent.TOOLS`, so the published per-profile figures and the registry count stay
  true for an install with no language server. The plan said "no schema cost"; this
  is that rule taken seriously.
- The stop gate feeds its verdicts into the closing call the turn was already
  going to make, instead of buying an extra round. It cannot extend a turn that has
  run out of steps; it can only make its last answer honest.

All four listed leftovers landed in 2.26.0 and 2.27.0: the per-write card fact
(`verdict pending` / `no problems reported` / the counts, stored with the call and
shown on the card), the Settings > Skills & Tools language-server section with its
three routes, the cost-page note naming the measured +1.6 KB / ~416 tokens, and a
`~/.tacit/lsp.json` example in configuration.md.

Nothing in Phase 3 remains open.

### What it does


Goal: language servers as infrastructure, not a prompt feature. Three
capabilities in one phase, each behind its own switch:

a. Model tools (`lsp_diagnostics`, `lsp_definition`, `lsp_references`,
   `lsp_hover`): offered only when at least one server is configured, so a
   session pays no schema cost otherwise.
b. Edit check: before `write_file`/`edit_file` return, the LSP diagnostics
   for the file land in `out["meta"]` as facts the card shows; they do not
   fail the call, they report it.
c. Turn-stop gate: at the turn's last round, pending diagnostics on files the
   turn wrote settle briefly and are fed back to the model as a note (bounded
   at 3 notes like upstream); a turn cannot stop claiming success while the
   server still reports a syntax error it can see.

Where it goes:

- New `backend/lsp/`: client (stdio JSON-RPC), manager (server lifecycle,
  lazy start, per-language mapping), servers config in
  `~/.tacit/lsp.json` (`languageId`/`command`/`args`), noise filtering.
- `agent.py`: the stop gate rides `_report` (the closing round) so it bounds
  like salvage; edits checked inside `call_tool` on the WRITE_TOOLS path.
- Preference: `lsp` (off by default), env `TACIT_LSP=on|off`;
  servers list is its own file so an empty one costs nothing.

Acceptance:

- No configured server: zero schemas, zero gate, zero client spawns.
- A Python file with a syntax error: written, edit-check reports it, the
  closing round receives the verdict and the model fixes it before `done`.
- A hung server: startup timeout, call verdicts degrade to "unavailable",
  never block the turn past its bound.
- Windows: URI drive-letter casing round-trips (the bug class upstream's
  commits `4f69`/`b6be` exist for).

Port from: Hermes `agent/lsp/` (client, manager, deferred, sync_diagnostics)
and `agent/turn_stop_gates.py::_late_lsp_verdicts`.

## Phase 4 - Scheduled tasks - DONE (2.28.0)

Shipped in three commits: `65f59aa` the store, rule subset and clock (24 tests),
`66a9616` the four tools with consent and the lifespan hooks (34), and this one
the Automation panel, its routes, and the documentation (42 tests total, 255ms,
no sleeps anywhere).

Deviations from the plan, both deliberate:

- Delivery reuses Phase 1's prompt queue for a busy session rather than a private
  inbox, so "one session, one running turn" is enforced in one place.
- The plan said "the mode is on unless a task exists"; the shipped rule is
  simpler and cheaper: off by default, and the four schemas appear only while the
  switch is on, so the published per-profile figures stay true.

### Original spec for phase 4 (as planned)

Goal: instructions delivered at a time or on a repeating rule, to an existing
session or a scratch one. The agent can create them; the person edits them in
a panel; consent rides the same ask tool.

Where it goes:

- New `backend/scheduler.py`: store `~/.tacit/schedule.json` (RRULE subset:
  DTSTART/RRULE only, like upstream), one thread computing the next
  occurrence, delivery into `session_runtime` as a queued run (Phase 1's
  inbox), bounded catch-up (latest missed occurrence only, after a restart).
- Model tools `schedule_create/list/view/edit` - off unless a task exists or
  the mode is on (`TACIT_SCHEDULE=off` default; the schema cost is the
  reason).
- `static/`: an Automation list with pause/resume/run-now/delete.
- Consent: creating or changing a task that will run an instruction later
  ends the turn with `ask` on first use, like a policy gate, remembered.

Acceptance:

- A recurring task fires, delivers exactly once per occurrence, survives a
  restart (re-read on boot, latest missed only), and pauses cleanly.
- An unparseable rrule refuses at create, not at fire.
- Tests drive delivery through a fake clock, never a sleep.

Port from: DSH `packages/schedule/schedule` (Host service) and
`tool-schedule` (the four tools); Hermes `tools/cronjob_consent.py` for the
consent shape.

## Phase 5 - Cross-session search - DONE (2.29.0)

Shipped in three commits: `b1dec4d` the engine, `167a80c` the agent tool and the
sidebar box, and the documentation commit with version 2.29.0. 36 tests in
`tests/test_session_search.py`, 0.3s, no sleeps.

Deviation from the plan, and it matters: the plan said SQLite FTS5. What shipped
scans the session files directly, because Tacit publishes "plain files under
`~/.tacit`, no database" and an index sidecar would have traded that property for
speed nobody asked for - 35 sessions search in single-digit milliseconds. Three
things come free with the choice: a deleted session cannot reappear in results, a
search can never report a state the transcript does not have, and there is one
fewer file to fall out of date. The scan is bounded by sessions read, characters
per row and a wall clock, and an answer that hit a bound names which one.

### Original spec for phase 5 (as planned)

Goal: full-text search across every session's transcript, ranked, with exact
highlight spans, as one agent tool and one interface box.

Where it goes:

- New `backend/search_index.py`: the index built from `~/.tacit` session
  records (agent.transcript records already store everything; no new
  persistence needed), maintained incrementally on turn end (turn_bus hook),
  rebuilt lazily on first use. SQLite FTS5 via stdlib sqlite3 (no
  dependencies), or a plain inverted index if FTS5 is missing in the build.
- Ranking: titles and user prompts outrank tool chatter; phrase > whole word
  > nearby terms, capped journal like upstream's reclamation.
- Agent tool `session_search` (readonly, off unless the index exists and a
  pref enables it: `TACIT_SESSION_SEARCH=off` default).
- `static/`: a search field that streams rendered hits with the matched span
  marked and a click-through to the session.

Acceptance:

- A hit in an old session's user text is found by exact phrase and by the
  model's paraphrase ranking; spans are exact.
- Deleting a session removes its rows in the same write (no ghosts).
- The tool reports an empty index honestly instead of searching nothing.

Port from: DSH `packages/session-search/` (service shape + ranking intent)
and Hermes `tools/session_search_tool.py` (tool shape).

## Phase 6 - Background jobs that survive a restart - DONE (2.30.0)

Shipped in `ea1f497` plus this docs commit. The record and the log were already
durable, so the work was the knowledge of the ending: `reap()` stamps a finished job
once and delivers one line to the session that started it, `reclaim()` stops and drops
what nobody owns any more, and `reattach()` takes back what is still running at boot.
All three are idempotent through the record's own `finished`/`notified`/`adopted`
stamps, so two boots or two servers deliver nothing twice. `bg_start` gained
`notify=`; `bg_output` with an empty id lists what the machine knows, marking adopted,
orphaned and yet-to-report jobs. The lifespan starts and stops the reaper.

Deviation from the plan: the registry stayed where it already was (`backend/extras.py`,
`~/.tacit/jobs`) rather than moving, and the completion notice for an idle session is a
turn with origin `job` while a busy session's notice goes into Phase 1's queue - one
session, one running turn, enforced in the place that already enforces it.

22 tests in `tests/test_job_survival.py`, against real short-lived children, 0.6s,
clean under `-W error::ResourceWarning`.

### Original spec for phase 6 (as planned)

Goal: a background job (`bg_start`) is a record, not a handle that dies with
the server. It is reattached on boot, its completion is reported into the
session that started it, and its output file is its state.

Where it goes:

- `backend/extras.py` (bg registry): write each job's spec, pid, cwd and
  output path under `~/.tacit/jobs/<id>.json`; completion stamped by a
  reaper thread; `notify=true` jobs (a flag on bg_start) post a completed
  row into the session's queue on boot if they finished while the server was
  down.
- The sandbox's process handling already knows how to keep a tree alive; the
  change is persistence and reattach, not a new supervisor.
- `bg_start` gains `notify` (bounded: a notify job's result row is one line,
  not the full output).

Acceptance:

- Start a sleep job, restart the server, the job ends: the session carries a
  completed row (notify), and `bg_output` reads its file from the new
  process.
- An abandoned job (session deleted, file gone) is reclaimed, not leaked.
- A job cannot be reattached twice; reattach is idempotent.

Port from: Hermes `tools/process_registry*` (handoff/awaiting/wait-policy)
and commit "a notify=true background job keeps its completion across a
restart" (Nov 2026).

## Phase 7 - Model-family prompt guidance - DONE (2.31.0)

Shipped in `a281f2b` plus the documentation commit. Two blocks (`Following through`
with an unattended variant, `Answers and updates`), selected by
`config.model_family(ref)` - per-model `family` setting first, then the model's name -
with `TACIT_FAMILY_GUIDANCE` / `familyGuidance` taking `auto`, `off` or a list of
families. 18 tests in `tests/test_family_guidance.py`.

Two deviations, both deliberate:

- The plan's third block (the steer-channel note) was not added. Phase 2 shipped a
  marker that declares its own provenance at delivery, so a standing-prompt briefing
  about it would be paid every turn to explain a line that already explains itself -
  which is where upstream ended up too, after dieting its own note.
- The plan said "gated by policy (`interactive` only)". What shipped uses the policy
  to choose the *wording* rather than to exclude unattended turns: an unattended run
  is exactly where stopping at a described fix goes unnoticed.

The published figures did not move, and that is the design: the fixed cost is measured
with no ref at all.

### Original spec for phase 7 (as planned)

Goal: the standing prompt gains the blocks only some models need, gated by
family, platform and mode - never priced into the shared figure.

Where it goes:

- `backend/ai/prompts.py`: three new optional blocks -
  GPT_REPLY_GUIDANCE (answer fully, send progress notes while working),
  FOLLOW_THROUGH GUIDANCE (do not stop on partial results; the unattended
  variant), and Phase 2's steer-channel note - selected by a
  `model_family(ref)` helper read from `model_settings`/catalog (one
  function, `backend/config.py`), and by policy (`interactive` only).
- The published figures gain a table row naming which profiles get which
  block, because a family-gated block is priced for its family only.

Acceptance:

- A GPT session on interactive gets the progress block; a Claude session
  does not; a chat session gets neither; a one-shot gets none.
- The figure tests compare measured vs README under every gating combination
  the prompt picks.

Port from: Hermes `agent/system_prompt.py::_guidance_parts`,
`agent/prompt_builder.py` (GPT_REPLY_GUIDANCE, FOLLOW_THROUGH_GUIDANCE,
UNATTENDED_FOLLOW_THROUGH_GUIDANCE).

## Phase 8 - Compaction image offload - DONE (2.32.0)

Shipped in `9f46c40` plus the documentation commit. `agent.offload_images()` runs on
the folded region before anything is summarised: each `data:` image is decoded,
written to `~/.tacit/offload/<session>/<row>-<part>.<ext>`, and replaced in place by
a line naming the path, mime type and size. The summariser reads that line, so the
handover note says where the picture went instead of describing one that no longer
exists. Retention is bounded like the spool (newest 40 session folders, contents
older than a week dropped). No switch: it preserves bytes that were being destroyed
and costs the wire nothing, because the base64 leaves the request.

Deviation from the plan: the offload is keyed by row and part index within the
session folder rather than a global sequence, so a second fold of the same turn
cannot overwrite the first fold's files.

A latent bug the feature walked into and fixed: `_digest_wire` called `.strip()` on
a list before checking for one, so any multimodal row reaching the summariser raised
`AttributeError` and turned a fold into an error. The `isinstance` branch below it
was unreachable.

16 tests in `tests/test_image_offload.py`.

### Original spec for phase 8 (as planned)

Goal: images in folded history do not get summarised away. During
compaction, each image occurrence is written to
`~/.tacit/offload/<session>/<seq>-<n>.[ext]` and the transcript row carries a
reference; the model can read one back with read_file when later work needs
it.

Where it goes:

- `backend/agent.py::compact_messages`: before summarising, walk the tail for
  image parts, write the offloads, replace the occurrence with a one-line
  reference that names the path; the summary prompt is told an image was
  offloaded where it was, so the summary does not describe a ghost.
- `image_url` parts already flow into `_content_parts` in
  `backend/session_runtime.py`; the offload lives where the fold happens.

Acceptance:

- A compaction with 3 images writes 3 files, replaces 3 occurrences, names
  them, and the reload re-renders the transcript with the references intact.
- A failed write degrades to today's behaviour (image lost to the fold) with
  a notify, never a failed compaction.
- Only the folded region is touched; a tail image never moves.

Port from: DSH `docs/subsystems/compaction.md` ("Image offload") and
`packages/compaction/compaction-image-offload/README.md`.

## Phase 9 - Error classification and stream recovery - DONE (2.33.0)

Shipped in `93912b9` plus the documentation commit. `backend/ai/errors.py` classifies
every transport failure into billing / rate_limit / context_length / auth / server /
network / payload / unknown, each carrying whether a resend can buy anything;
`EngineError` computes the verdict in its own constructor so no raise site can forget
it, and `_retryable` asks the verdict before the status set. The error line the
interface shows leads with the category and keeps the raw response underneath.

Stream recovery: a round whose stream died after partial delivery, having executed
nothing, is re-requested - bounded at two per turn, only for kinds a resend can fix -
and its words are withdrawn from the card as well as the transcript through a new
`text_reset` event, because two attempts at one step spliced into one bubble is a bug
class this codebase keeps meeting.

Deviations and findings:

- The reasoning floor the plan listed was already implemented (`keep_reason`,
  `model_reasons`, the replay keeping `reasoning_content`); this phase pinned it with
  tests instead of rebuilding it, including the bound that the walk never empties the
  fold side.
- A status-0 error with no transport phrase is no longer called `network`: that is the
  harness having no provider configured, and naming it a network failure sends the
  person to check their cable.
- `describe()` keeps the raw body for every category, not only the uncertain ones,
  because a category is an interpretation and an interpretation nobody can check
  against what the endpoint said is a claim.

25 tests in `tests/test_error_classes.py`.

### Original spec for phase 9 (as planned)

Goal: the engine knows which failure it hit, and recoverable ones recover
without retrying what a second attempt cannot buy.

Where it goes:

- `backend/ai/engine.py`: classify HTTP status + body into a small enum
  (billing/quota, rate limit, context length, server, network, auth) before
  the retry ladder; a context-length error does not retry shorter-max-tokens
  if the request itself is over the window; a billing error surfaces its
  category to the interface, not a generic HTTP 429.
- Stream recovery: a mid-stream drop after a tool call resumes by
  re-requesting with the transcript intact, not from scratch (bounded, like
  the uncapped-retry counter).
- A reasoning floor: reasoning-gated models never silently lose their
  reasoning on a replay.

Acceptance:

- Every classified error names itself in the notify the interface shows;
  unclassifiable stays generic.
- A 429-rate-limit retries with the existing backoff; a billing error stops
  retrying after one attempt and says why.
- A dropped stream mid-write is resumed and the turn completes.

Port from: Hermes `agent/api_error_summary.py` and the `auxiliary_*`
family (error policy, stream recovery, reasoning floor).

## Phase 10 - Programmatic tool calling (PTC) - DONE (2.34.0)

Shipped in `fbab345` plus the documentation commit. `backend/ptc.py` is an AST walk
over a small expression language - literals, names, assignment, calls, comprehensions,
f-strings, slicing, lambdas, pure builtins - bound to the tools this session was
offered. No imports, no definitions, no attribute reach into the harness, no eval, no
file or network of its own; the only effects a program can have are the tool calls it
names, and each one goes back through `call_tool`, so it gets the same ids, result
shape, `is_error`, stop check and policy refusals as a direct call.

Acceptance held: three reads in one round trip with their ids logged; a mutating tool
refused with the policy named in the sentence; a runaway program stopped by a bound
that names itself (steps, calls, iteration, the turn's wall deadline) while returning
the log of the calls that ran; no new dependencies.

Decisions worth remembering:

- An interpreter rather than a subprocess: a spawned Python hands the model the
  standard library and the filesystem, which is a different capability.
- `**` is absent from the grammar instead of bounded at run time - the one operator
  that turns a constant into a denial of service.
- Off by default, appended at request time like the other gated sets, so the registry
  stays at 24 schemas and the published figures stay true; `ptcModels` narrows the
  offer to families you trust to compile a program.

29 tests in `tests/test_ptc.py`.

## Plan complete

All ten phases have landed, 2.23.0 through 2.34.0. Nothing in this file remains open.

### Original spec for phase 10 (as planned)

Goal: for models that can write code, one round trip can carry a small
program that calls several tools in order, executed locally against the tool
registry. This is the biggest phase; it lands last deliberately.

Where it goes:

- New `backend/ptc.py`: a tiny expression interpreter (Python, not TS - the
  repo's language; the model-visible contract is the same idea) that binds
  the session's offered tools to functions, runs one program string, and
  streams every event the tools produced, budgeted by the shared WorkBudget,
  stop-checked per call, read-only tools only for v1 (the existing
  PARALLEL policies decide admission).
- Delivered as one tool (`run_program`) whose schema is offered only when
  the session model + policy allow it (`TACIT_PTC=off` default), with the
  per-call policy table reused unchanged.
- The result is the program's return value plus the event log; association
  rules are the loop's, unchanged.

Acceptance:

- A program that reads three files and returns a digest costs one model
  round and behaves like three tool calls: ids, results, is_error, stop.
- A mutating tool in a program is refused by the same policy table, with the
  refusal naming the policy.
- A program that loops forever times out under the WorkBudget deadline and
  yields its partial event log.
- No new dependencies (stdlib ast/interpreter only, no eval).

Port from: DSH `packages/ptc-runtime/` + `ptc-runtime-node/` (scoped REPL,
file policy, owner-scoped state).

---

## Suggested order and why

Phases 1+2 first (the person-visible quality of every turn), 3 second
(verification becomes real instead of heuristic), 4-6 next (infrastructure
that compounds: schedules, search, restarts), then 7-9 (prompt intelligence,
fold safety, engine honesty), 10 last (the big one; skip if the prompt-side
batching plus P1-3 covers real usage).

## What each phase must NOT do

- Never silently enable: a switch that is off stays off.
- Never grow the shared standing prompt for a feature only some models use
  (Phase 7 exists to keep the others from doing it).
- Never ship a capability without the empty-case answer in tests (no server,
  no index, no queue, no job, no image).
