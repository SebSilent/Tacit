# Architecture

One Python process serves the app, and a second short-lived process runs each turn. There is no build
step and no database to install: the backend is FastAPI over plain modules, and the frontend is files
in `static/` mounted as-is (`backend/config.py:81`, `backend/main.py:215-216`).

## The layers

| Layer | Files | Responsibility |
|---|---|---|
| App | `backend/main.py` | lifespan, middleware, static mount, one route per page |
| Routers | `backend/routers/` | `api`, `chat`, `mcp`, `memory`, `plugins`, `capabilities`, `profiles`, `hosting`, `vcs` (`backend/main.py:14`) |
| Session runtime | `backend/session_runtime.py` | start, track and finish work, keyed by session id |
| Turn worker | `backend/turn_worker.py` | one subprocess per turn |
| Agent loop | `backend/agent.py` | tool registry, dispatch, compaction, the repeat guard |
| Providers | `backend/providers.py`, `backend/ai/` | what model runs, what capabilities it declares, how it is called |
| Policy | `backend/sandbox.py`, `backend/mcp_registry.py`, `backend/memory_modes.py` | what a command may touch, what may be injected |
| State | `backend/store.py`, `backend/config.py` | sessions on disk, paths and defaults |
| Evidence | `backend/audit.py`, `backend/manifest.py`, `backend/metrics.py` | the append-only ledger, one manifest per evaluated run, one usage arithmetic |

The router list is complete and short because a router is a thin HTTP surface. The decision each one
exposes lives in the module it calls. The evidence layer is what makes a claim about a run checkable
afterwards: the ledger records every action as it happens, and a run manifest collects one evaluated
run's requests, tools, mutations, costs and terminal status into one inspectable JSON artifact
(`backend/manifest.py:139-156`; see [testing and benchmarks](testing-and-benchmarks.md)).

## A session id is the anchor

Everything a session runs is started, tracked and finished in
`backend/session_runtime.py:3-11`, keyed by sid, never by a socket. A WebSocket is a viewer and a
control channel: it subscribes to the session's stream and forwards a few commands, and it owns
nothing.

That choice is what makes a reload harmless. A browser that closes, reloads or switches sessions
changes nothing about a running turn: the worker keeps running, the bus keeps buffering, the
transcript is saved by the turn's own epilogue, and any window that opens the session subscribes and
is caught up from the buffer (`backend/session_runtime.py:6-11`).

A socket that arrives with an id the store does not know is closed with code 4404 rather than served
an empty session (`backend/routers/chat.py:206-227`). Only the New session action may create one,
and it says so with `?create=1`.

Two workers are normal for one session, and they are independent: the turn worker and the assistant
worker. An assistant reply may stream while the agent's turn runs, which is why the assistant is
tracked in the session runtime rather than in `session_state`, whose single busy row would make the
two mutually exclusive (`backend/session_runtime.py:13-26`). Sub-agents and research runs are extra
workers on top, with no limit, because they are read-only and independent
(`backend/session_runtime.py:20-21`).

## Why a turn is a process

A turn is a unit of work a person must be able to kill, and a thread cannot be killed in Python under
any circumstance (`backend/turn_worker.py:3-7`). A turn blocked in a model read, a stuck shell
command or a runaway regex leaves the server free, because the server is where it does not run.

The lifecycle is three steps (`backend/turn_worker.py:9-21`):

1. The session's handler spawns `python -m backend.turn_worker` with the turn's parameters on argv,
   and nothing secret anywhere in the environment it did not already have.
2. The worker runs the same `agent.run_turn` the in-process path ran, and streams events to the
   parent as JSON lines on stdout. The parent tracks the terminal `done` event: a clean exit without
   one is reported as an error, so a turn cannot pass as successful by falling silent (`backend/turn_worker.py:270-310`).
3. Stop is two-stage. The parent first sends `{"cancel": true}` on stdin, so the worker stops between
   events, closes its model stream, kills its own shell trees and exits with the partial transcript
   preserved. If it has not exited within the grace period the parent kills the process tree outright,
   `taskkill /T /F` on Windows, `killpg` on POSIX (`backend/turn_worker.py:352-412`).

The worker also bounds itself when no cancel can reach it: a watchdog exits it after `WORKER_MAX_S`
(an infrastructure failure, reported before exit), and EOF on the control pipe without a cancel means
the parent is gone, which starts the cooperative wind-down with a hard exit after a short grace
(`backend/turn_worker.py:442-482`). On POSIX the worker runs in its own session, so this is what keeps
a dead parent from leaving a live worker behind.

`TACIT_TURN_WORKER=thread` restores the in-process path. It exists for the tests that fake the model
engine by patching it into this process, which a worker subprocess cannot see
(`backend/turn_worker.py:29-31`, `backend/config.py:594-609`).

## What the server does at startup

The lifespan block runs in order (`backend/main.py:17-133`):

1. create the state directory and load `~/.tacit/.env` (`backend/main.py:19-24`)
2. write the pid file (`backend/main.py:30`)
3. sweep orphans before anything else starts, then register this process so `/api/processes` shows the
   server too (`backend/main.py:33-46`)
4. sync the learning worker, which is never on the request path (`backend/main.py:47-54`)
5. start the autoupdater background task (`backend/main.py:71-76`)

On shutdown every worker this server spawned gets the two-stage stop, and each driver's epilogue is
given a moment to land, so a restart saves the partial transcript instead of orphaning the children
(`backend/main.py:78-85`). Then the in-process plan threads are flagged aborted so a snapshot cannot
claim a plan is still exploring (`:86-94`), the autoupdater task is cancelled (`:95-114`), the analyzer
thread and every MCP server are stopped (`:94-114`), the pid file is removed only if it still holds this
pid (`:115-119`), and this process drops its own registry row so the next boot's sweep does not meet a
dead pid wearing this boot's marker (`:120-125`).

The orphan sweep identifies children by a command-line marker and by the `TACIT_ROLE` /
`TACIT_SESSION_ID` pair in their environment, never by the executable name
(`backend/proctools.py:8-12`, `:805-887`). A dead pid is dropped from the registry; a live pid whose
command line still proves it is Tacit's is killed as an orphan from a previous crash. Each owning
process persists its own rows to its own file, so the server and its workers never clobber each
other's registrations, and a shell row carries the process's birth identity (creation time on
Windows, `/proc` start time on Linux): a persisted pid is only killed after that identity proves it
is still the process that was registered, never on a reused pid (`backend/proctools.py:295-320`,
`:595-642`). When a worker dies, the parent settles the shell groups and containers it registered
(`backend/turn_worker.py:242-267`, `backend/proctools.py:746-788`).

## Blocking code does not run on the event loop

Many read handlers are plain `def` rather than `async def`, which is how Starlette runs them on a
threadpool. The reason is specific: a handler that shells out to git, walks a directory or calls a
gateway blocks for as long as that takes, and a blocked event loop freezes every other session's
stream.

The same rule is written into the session runtime for the work a start performs, compaction's
summariser call and the spawn, which run in the caller's executor thread and never on the loop
(`backend/session_runtime.py:28-31`).

Responses above 1024 bytes are gzipped (`backend/main.py:191`), and the static mount serves the
frontend with no build step (`backend/main.py:215-216`).

## The agent loop

`backend/agent.py` holds the registry, the dispatcher and the guards described in
[tools](tools.md). Three things happen around every turn rather than inside the model call:

- **Compaction.** `should_compact` decides whether the transcript is over budget, answering
  to the larger of the last billed prompt and the stored record itself (`backend/agent.py:1469-1502`,
  `stored_tokens` at `backend/agent.py:1499`): a mid-turn compaction shrinks the prompt on
  purpose, so the prompt alone cannot be the measure. `compact_history` writes the summary
  between turns (`backend/agent.py:1877-1933`) and `compact_messages` does it inside a growing turn
  (`backend/agent.py:2014-2097`), which is what `TACIT_COMPACT_MID_TURN` controls
  (`backend/config.py:250-253`). A turn runs in its own process while its parent writes the
  transcript, so a note written mid-turn has to cross that boundary or nothing was reclaimed:
  `apply_stored_summary` folds it into the record when the turn ends (`backend/agent.py:1930-1979`),
  keeping a tail at least as wide as the one the worker kept. `compact_now` owns the
  accounting for both the turn start and the forced command
  (`backend/session_runtime.py:575-624`), because a hand compaction that moves neither the meter
  nor the ledger leaves the bar disagreeing with the record it describes.
- **The repeat guard and the delivery guarantee**, described in [tools](tools.md) and
  [testing and benchmarks](testing-and-benchmarks.md).
- **Small-context mode.** A tiny window is treated as a throughput limit rather than a
  memory limit, so a mode exists that stops using the transcript as the state: chosen for
  models at or under
  `SMALL_CONTEXT_THRESHOLD` (16384 tokens by default, `TACIT_SMALL_CONTEXT` overrides),
  every request becomes a fresh briefing - the standing prompt, a harness-tracked capsule
  whose state is written and updated deterministically from writes, failed attempts,
  verified runs and the budget (`backend/context_capsule.py:60-90`), the goal as the user
  stated it, at most the previous step clipped, and one action request that asks for exactly
  one tool call or `DONE`. The view fits the per-call ceiling of 65% of the window by
  dropping the oldest tail rows first and tightening the goal, never the capsule
  (`backend/context_capsule.py:116-152`); mid-turn compaction, plan-detection forcing and
  delivery nagging are all switched off because the capsule replaces them, and a task-capsule
  file under the session's workspace carries artifacts and verification across turns
  (`backend/context_capsule.py:168-195`), so a second turn resumes from the file instead of
  the dead turn's transcript. The manifest records which mode ran.
- **One shared work budget** (`backend/budget.py`) is what stops a fan-out from
  minting money: a turn's `WorkBudget` carries a model-call allowance, a token
  pool, a children slice, the shared deadline and the cancellation event, and
  nested workers derive their slices from it - a delegation reserves a child,
  gets its own bounded call count, and bills the caller's pool by reference;
  research shares the clock and can only ever shrink it. A turn whose slice is
  spent refuses the next fan-out with a reason the model can act on
  (`backend/agent.py:2141-2155`, `:712-732`).
- **Project context.** `AGENTS.md` and friends are indexed by name and fetched on demand, and
  `backend/project_context.py:50` chooses between `off`, `index` and `inline`, with a 1200-token
  inline budget (`backend/project_context.py:52`).

## When the provider fails

A status code is not a diagnosis. `429` covers a rate limit and an empty credit balance, and they want
opposite answers: one is waited out, the other is a message the person can act on. So every transport
failure is classified once, at the moment it becomes an error
(`backend/ai/engine.py:37`, `backend/ai/errors.py:71`), into
`billing`, `rate_limit`, `context_length`, `auth`, `server`, `network`, `payload` or `unknown`, each
with whether a resend can buy anything. Text outranks status, because a `429` whose body says
*spend limit* is a billing problem wearing a rate-limit number, and retrying it burns the backoff to
arrive at the same refusal.

The retry ladder asks that verdict instead of the number (`backend/ai/engine.py:200`). A rate limit
keeps the existing backoff; a billing, auth, payload or context-length refusal is sent once and
reported, because a second identical request is a delay in front of the same answer. A bare `500` stays unretried too: resending the same body
returns the same failure, which is a lesson this harness already paid for. A context-length refusal is not a resend problem at all: it is the fold's,
and the loop's existing input-ceiling path is what acts on it.

The line the interface shows leads with the category and keeps the raw response underneath it
(`backend/ai/errors.py:106`). The category is an interpretation, and an interpretation nobody can
check against what the endpoint actually said is a claim, so both travel.

A stream that dies **inside** a round is the one case where resending is safe, and it is the case the
turn used to lose. If part of the round had arrived but nothing had executed, the round is requested
again - bounded at two per turn (`backend/agent.py:4618`), and only for a kind a resend can fix
(`backend/agent.py:3804`). The half-round's words are withdrawn from the card as well as from the
transcript, through a `text_reset` event (`backend/agent.py:3813`), because two attempts at one step
spliced into a single bubble is the failure mode this file keeps meeting.

A diagnosis is claimed only when a pattern matched: an error that matches none stays
`unknown`, says so, and keeps the generic wording.

## Reasoning levels

Levels are passed through under the provider's own names where it has them, and the table that maps
them is `REASONING_EFFORT` (`backend/config.py:1253-1256`). One translation belongs to Tacit and it is
the one that was wrong: `off` must send a value that actually turns thinking off, because sending
nothing leaves thinking on. That was measured on a live endpoint, where every named effort produced
1.5k to 1.8k characters of reasoning while `none` and `off` produced zero
(`backend/config.py:1251-1252`).

### What is replayed, and what is kept

A thinking model imitates the reasoning it is shown, so the copy a request is built from and the copy
the session stores are deliberately different. The record keeps the model's own words whole: the
trace is written to the session verbatim (`backend/session_runtime.py:902`), and repetitive planning
prose is ordinary reasoning, so it is stored and replayed whole. The request carries a bounded copy
of an intermediate step instead, prose at 1500 characters and reasoning at 2500
(`backend/agent.py:2780-2781`), and one rewrite earns its place there: a block that disclaims the
replay ("there is no previous thinking to reproduce") becomes a neutral note, because replayed back
it is the example the next step imitates (`backend/agent.py:2810`). The same bound and the same note
are applied when a later turn rebuilds its request from stored rows (`backend/agent.py:2848`), so
storage is never where a transform happens. A final answer is never capped.

Loops are caught where they do damage rather than in prose style. An identical call repeated a third
time returns its own cached result with a reminder (`backend/agent.py:1055`); a step that announces
intent and runs nothing is guided back to action; a step that neither says nor does anything ends the
turn with a report instead of continuing.

Next: [cost and profiles](cost-and-profiles.md).
