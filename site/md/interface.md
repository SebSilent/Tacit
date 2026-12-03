# The interface

Three regions, and each one has a different relationship to the agent.

```
┌──────────────┬─────────────────────────────────┬──────────────────┐
│  Sessions    │  Workspace · Mode · Model       │   Assistant      │
│  (search)    ├─────────────────────────────────┤  (goal · run)    │
│              │  transcript                     │  findings /      │
│  · session 1 │  · tool cards                   │  critique        │
│  · session 2 │  · the task strip               │                  │
│  + New       ├─────────────────────────────────┤                  │
│              │  composer          [Send]       │                  │
└──────────────┴─────────────────────────────────┴──────────────────┘
```

**Sessions** (left). One session per project folder, and one running turn per session. The state dot tells you which are working; stopping one leaves the others running. Each session has its own WebSocket (`backend/routers/chat.py:200`), so a turn is never cut off because you opened another session. A socket that arrives with an id the store does not know is closed with code 4404 rather than served an empty session: only the New session action may create one, and it says so with `?create=1`.

The folder you opened a session in is fixed for the life of that session. Switching sessions switches the workspace chip, the mode, the model, the context meter and the composer draft with it.

**Main agent** (middle). The transcript holds tool cards with their real output, a task strip while a plan is running, and the composer at the bottom. Mode is `ask`, `plan`, `task` or `agent`. The task strip is a read-only view of the Task List plugin's board and appears only when that plugin is enabled and a plan is running.

**Assistant** (right). A second agent that reads the session and is invisible to the first one. Whatever it produces is material you act on: a critique, a plan, a summary, a draft. It has its own goal field, and that goal is the Assistant's alone. It never becomes the main agent's task, and it is not part of the agent's context.

Autonomous mode runs the agent through that pane. After every turn the harness asks the Assistant to read what happened, and the reply's **last fenced block** is the only thing the next agent turn is built from: the next prompt, the single word `CONTINUE` to carry on, or `DONE` to stop the run. A reply with no block ends the run where it stands and the counter says why, because the harness will not send a direction the Assistant did not write. A reply that failed, was stopped, ran out of rounds or left a block unterminated also authorises nothing, even if its partial text contains a complete earlier block (`backend/assistant.py:directive`, `backend/session_runtime.py:294-352`).

## Brain Surgeon

The brain icon beside the workspace picker opens the panel that shows what the model was actually sent: not the conversation as it reads in the transcript, but the list of messages going over the wire. Every row carries its role, where it came from, its token estimate and the record row behind it, and the tool schemas are listed with theirs. The standing prompt, the project block, the guidance block the harness composes for one step, the memory listing, the raw tool results - all of it, with the same language handling the rest of the interface uses, so markdown renders, JSON and XML are formatted and checked for whether they parse, and code stays code.

It is editable, and the edit goes to the real thing. A row that came from the session record is written back to it, which is why the main window changes too: the record is the source the next turn is rebuilt from, and an edit names its row by identity rather than by position, so a compaction in between cannot put the change on the wrong message. A row the harness generates - the standing prompt, the guidance block - has no record row to write to, because it is rendered from your settings every turn. Editing one pins your text: the harness stops regenerating that block and uses what you wrote. Deleting one mutes it for the session.

Three modes, and the difference is whether the turn waits for you. **review** stops before each model call and holds until you answer, so the transcript the model receives is the one you left in the panel. **log** records each call without pausing, and the panel opens on the last one. **off** captures nothing at all: no snapshot is built, so an unarmed session pays no tokens and no work for the feature. An unanswered review is bounded by `TACIT_BRAIN_WAIT_S` (900s by default) and then sends the transcript unchanged, so a panel closed in another window cannot hold a session busy beyond that.

Two things it will not do. A turn that ran tools cannot be deleted from here, because its tool results belong to it and an orphaned result is a request the provider rejects. And a row you add is for this turn only: it goes to the model now, but the panel does not invent a transcript row that no turn ever produced.

## Snapshots

The clock button beside the workspace picker opens the timeline: compare a checkpoint against the working tree, or restore it.

Before the first write, edit or shell command of a turn, the server checkpoints the whole workspace. One capture per turn, not per step, so a turn that edits twelve files is one thing to undo. The agent has no snapshot tools at all: it cannot save its own work or rewind it. Only you can.

Two limits decide what gets captured, and both are reported rather than skipped silently: files over `TACIT_SNAPSHOT_MAX_FILE` (2 MB) and a workspace over `TACIT_SNAPSHOT_MAX_FILES` (3,000 files).

## Restart, and what it costs

**Settings > General > Restart server** stops the process and brings it back on the same port. Any turn that was running is cut off, and the transcript records the reason. The action is audited as `server_restart`.

## Settings

Four tabs are always there: **General**, **Providers**, **Skills & Tools**, **Appearance**. The other five (Capabilities, Learning, MCP, Memory, Plugins) sit behind an `advanced` checkbox so a first run does not have to read about systems it does not use. The choice is yours, not the agent's: the checkbox is remembered in the browser (`static/platform.js:51-72`).

General also holds the profile selector, the permission list, the server section and the updater. [The settings map](settings.md) goes tab by tab.

## Sounds

Four chimes, two switches, both switches server settings rather than per-device ones because they describe the machine: a person who silenced it wants every device pointed at this install to stay silent. `turnSound` is **on** by default and covers the two that announce finished work, `done` and `error`. `alertSound` is **off** by default and covers the two that fire *during* work: `warn`, the budget warning, and `tick`, one per cycle of a loop that can run for hours unattended. Sound that repeats by itself is the kind a person reaches for the mute on, so it starts silent and is opted into. The **General** tab's Interface section auditions all four in order, past both switches, on purpose: you clicked to hear them. The switches are `turnSound` and `alertSound` in `prefs.json`, read at `backend/config.py:532` and `:586`, and there is no environment variable for either.

## The dashboard

Cost and context live in Settings, not in a bar above the composer. The meter is a context meter, and it says so: the figure it shows is the window the model reports, not a tokeniser's guess. The dashboard shows what the turn cost, what the standing prompt costs, memory's budget and what was avoided, and the cache hit rate.

Compaction is visible while it happens. The meter reads `compacting…` and the composer is disabled for
the session doing it, so a prompt typed during a fold cannot land in the transcript the fold is
rewriting (`static/app.js:1224-1231`, refused at `:1128`). The state arrives on the same socket as
everything else, from `compacting_notice` in `backend/session_runtime.py:533`, and it is cleared when
the fold is written, not when the model answers: a fold that reclaimed nothing clears too. The figure
the meter shows afterwards is the surviving record, floored at what is actually stored, because the
number that matters is what the next request will pay.

Next: [what every switch does](settings.md).
