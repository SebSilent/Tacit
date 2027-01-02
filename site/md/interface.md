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

**Sessions** (left). One session per project folder, and one running turn per session. The state dot tells you which are working; stopping one leaves the others running. Each session has its own WebSocket (`backend/routers/chat.py:200`), so a turn is never cut off because you opened another session. A socket that arrives with an id the store does not know is closed with code 4404 rather than served an empty session: only the New session action may create one, and it says so with `?create=1`. The filter box under the list answers two questions at once: which session is called X, and which session said Y. Transcript hits appear under it with the matched words marked from the server's exact offsets, and a click lands on the message that matched rather than at the top of that transcript (`static/app.js:3883`, `backend/routers/api.py:1682`).

The list is an explorer. Drag a session to reorder it, or onto a folder to file it; the folder button beside the Sessions label makes a new one, double-click renames, and removing a folder moves its contents back out and keeps every session. Folders nest, and a folder and a session share one order inside the same parent, so a session can sit above a folder. The arrangement is stored beside the sessions it organises (`backend/store.py:469-483`) and works as an overlay: a session with no entry still appears at the top level, newest first, so one started in another window stays visible. A document that cannot be honoured is cleaned before it is kept: a cycle breaks, an orphan returns to the top level, a chain past six levels flattens, and the client redraws from what the server kept.

The folder you opened a session in is fixed for the life of that session. Switching sessions switches the workspace chip, the mode, the model, the context meter and the composer draft with it.

**Main agent** (middle). The transcript holds tool cards with their real output, a task strip while a plan is running, and the composer at the bottom. Mode is `ask`, `plan`, `task` or `agent`. The task strip is a read-only view of the Task List plugin's board and appears only when that plugin is enabled and a plan is running.

While a turn runs, the composer gains a **Queue** button and a **queue dock** appears under it
(`static/app.js:1257-1317`), but only when queueing is switched on (`queueWhileBusy`,
`backend/config.py:1347`). A queued message is not a sent one: it does not enter the transcript, it
waits in the dock with its own row, and the row carries **next** (move it to the head), **send now**
(run it as soon as the session is idle, or next if it is not) and **drop**. The message starts as
the session's next turn when the running one retires, and the transcript draws its user row then,
like any other prompt. Enter still steers the running turn (`backend/session_runtime.py:1746`);
Queue is for what should wait rather than interrupt. A steer reaches the model as a user row that
declares itself as steering (`backend/agent.py:3537-3555`), because a plain user row appearing
mid-turn reads as a new task and the model drops the one it had; the transcript keeps the words
exactly as typed (`backend/session_runtime.py:805-816`), since the record is the conversation that
happened and not the harness's commentary on it.

Under the composer sits the **autonomy dial**, 0 to 10, default 7. It sets how much deciding the agent does without asking: 0 does exactly what was asked and stops at the first obstacle to ask you, 7 is the behaviour Tacit shipped with, and 10 investigates obstacles and decides on its own. It lives beside the input because it is the control you reach for between messages, and Settings is three clicks away. Seven adds no prompt text at all, so the default prompt is byte for byte what it was (`backend/ai/prompts.py:314`). Below seven the standing prompt says that uncertainty about what you meant is a question for you, and asks you instead of reasoning through to a private conclusion; stopping on the first step to ask is the correct outcome. The setting is a server pref (`backend/config.py:920`), so every window and every sub-agent inherits it. This is distinct from the autonomous policy, which is about whether anyone is watching the turn at all.

One bug fixed alongside it: a step that talked and called no tool was read as planning and answered with "Do it now with your tools", which caught questions shaped like "Let me know if you want me to proceed" and ordered the agent to investigate instead of asking. A question put to the person is an answer now, at every level (`backend/guidance.py:277`).

**Asking is a tool.** `ask` puts a question to you and ends the turn, so a doubt becomes a call the loop can see instead of a thought resolved privately in the reasoning (`backend/agent.py:3858`). The question renders as a card with its options as one-click answers; picking one sends it as your next message and the work continues from what you actually said. The other calls in that step are not run, because doing work and then asking about it is the behaviour this exists to stop. A sub-agent is not offered the tool: its output goes to its parent, so it reports the uncertainty there.

Below the default the dial also carries a lean rule (`backend/ai/prompts.py:230`): create only the deliverable. No watcher, monitoring or verification scripts, and no helper files in the project or in temp, because machinery built to observe work is bloat nobody asked for. The agent assumes you want to act yourself, so it hands you the command in a copy-pasteable block and reports the state in its reply. Leftovers from an earlier attempt become a question through `ask` instead of an investigation into which to keep.

**Assistant** (right). A second agent that reads the session and is invisible to the first one. Whatever it produces is material you act on: a critique, a plan, a summary, a draft. It has its own goal field, and that goal is the Assistant's alone. It never becomes the main agent's task, and it is not part of the agent's context.

Autonomous mode runs the agent through that pane. After every turn the harness asks the Assistant to read what happened, and the reply's **last fenced block** is the only thing the next agent turn is built from: the next prompt, the single word `CONTINUE` to carry on, or `DONE` to stop the run. A reply with no block ends the run where it stands and the counter says why, because the harness will not send a direction the Assistant did not write. A reply that failed, was stopped, ran out of rounds or left a block unterminated also authorises nothing, even if its partial text contains a complete earlier block (`backend/assistant.py:directive`, `backend/session_runtime.py:295-353`).

## Brain Surgeon

The brain icon beside the workspace picker opens the session transcript as the model receives it: the standing prompt, the project block, the guidance block composed for one step, the memory listing, the raw tool results, the assistant rows, and the tool schemas beside them. One row per message, each with its role, where it came from, its length in tokens, and the identity of the record row behind it.

There is no switch, because there is nothing to switch on. That list is the session: the panel reads the transcript the next call is built from, and saving writes it. An edit goes to the record first by each row's `mid`, and a turn already running is handed the same list for its next step, so the session and the call about to be sent cannot hold different versions of the conversation. The main window follows because it is reading the record too. Nothing is captured, armed or logged along the way: there is no second copy for those words to describe.

While a turn is running, the rows it is writing appear underneath the saved transcript, marked as in flight. They belong there: the message you sent is a record row the moment the turn starts, and the assistant row lands when the step ends, which is when the streamed copy becomes a saved one and the panel stops showing it twice.

Two ways to look at the same rows. **plain** is one document in one textarea, `[[user m-a]]` opening each message and the text after the role being that row's identity, so a line you retype lands on the message it came from. **blocks** renders them, since a transcript is full of markdown, JSON and code; clicking a block edits it. The toggle changes how it reads, never what is stored.

Rows the harness generates - the standing prompt, the guidance block - exist nowhere until a call needs them, because they are rendered from your settings every turn, which is why their marker reads `[[system #standing]]`. Editing one **pins** it: the harness stops regenerating that block and uses your text. Deleting one mutes it. Both live on the session, so they outlast the turn that set them.

Two edits are refused out loud instead of being applied halfway. A turn that ran tools stays in the record: its tool results belong to it, and an orphaned result is a request the provider rejects. And a row you add lives in this turn, because the panel will not invent a transcript row that no turn produced. Saving against a transcript that moved while you were reading it bounces and reloads, because deleting rows you never saw is not what a save should mean.

## Snapshots

The clock button beside the workspace picker opens the timeline: compare a checkpoint against the working tree, or restore it.

Before the first write, edit or shell command of a turn, the server checkpoints the whole workspace. One capture per turn, not per step, so a turn that edits twelve files is one thing to undo. The agent has no snapshot tools at all: it cannot save its own work or rewind it. Only you can.

Two limits decide what gets captured, and both are reported rather than skipped silently: files over `TACIT_SNAPSHOT_MAX_FILE` (2 MB) and a workspace over `TACIT_SNAPSHOT_MAX_FILES` (3,000 files).

The panel also says where the checkpoints live and what they cost, because a capture per turn is the fastest-growing thing in the home directory. The allocation defaults to 5 GB (`backend/config.py:351`) and is set in the panel in GB, with 0 meaning unlimited by explicit choice. Setting a limit collects down to it in the same call, and every new snapshot enforces it as it is taken (`backend/extras.py:939`), so a week of unattended turns cannot walk past a ceiling nobody was watching. The collector takes oldest first and keeps the newest: an undo point taken a second ago is the one about to be needed, and when it alone exceeds the limit the panel reports the excess and keeps it. Usage reads a size sidecar written beside each snapshot (`backend/extras.py:894`), so opening the panel avoids stat-ing every tree in the home. A single snapshot can be deleted on its own, and a name arriving from a request is resolved and checked to be a direct child of the checkpoint directory before anything is removed.

## Restart, and what it costs

**Settings > General > Restart server** stops the process and brings it back on the same port. Any turn that was running is cut off, and the transcript records the reason. The action is audited as `server_restart`.

## Settings

Four tabs are always there: **General**, **Providers**, **Skills & Tools**, **Appearance**. The other seven (Capabilities, Learning, MCP, Memory, Plugins, Prompts, Automation) sit behind an `advanced` checkbox, so a first run meets the tabs it needs before the rest. The checkbox is yours to set: the checkbox is remembered in the browser (`static/platform.js:51-76`).

**Appearance** holds one decision in three parts: which world the interface is drawn in,
how much vertical room the transcript gives its rows, and whether a reply is split into an
answer and its working. Twenty theme cards are a wall, so they group by tone and an
`All / Dark / Light` segment filters to the tone you are in; the choice is remembered in the
browser beside the theme (`tacit.tone`), and a stored tone that no longer exists falls back to
`All` rather than opening on an empty grid. The theme you are wearing leads its group, and the
card that shows it is the theme: the card carries `data-theme` and a nested sample line, so its
ground, accent, `--on-accent` pill and text tiers are the real tokens rather than a description
of them (`static/harness.js:106-118`).

Density and report mode sit under a Transcript heading in the same panel, because they answer
the same question as the theme - how much of this screen is working and how much is answer -
and density left the General tab to be here.

Every skill card in **Skills & Tools** carries the visibility selector (`static/harness.js:478-488`): **Available on demand** (the default) lists the skill to the agent, which reads it with the `skill` tool when the task fits; **Hidden** writes the `hidden: true` flag into the skill's own frontmatter, and the agent then sees it in no list: it opens only when you name it. The panel is one of the ways to flip the flag; a text editor and the agent's own install instructions reach the same state, because the file is the config.

General also holds the profile selector, the permission list, the server section and the updater. [The settings map](settings.md) goes tab by tab.

## Sounds

Four chimes, two switches, both switches server settings rather than per-device ones because they describe the machine: a person who silenced it wants every device pointed at this install to stay silent. `turnSound` is **on** by default and covers the two that announce finished work, `done` and `error`. `alertSound` is **off** by default and covers the two that fire *during* work: `warn`, the budget warning, and `tick`, one per cycle of a loop that can run for hours unattended. Sound that repeats by itself is the kind a person reaches for the mute on, so it starts silent and is opted into. The **General** tab's Interface section auditions all four in order, past both switches, on purpose: you clicked to hear them. The switches are `turnSound` and `alertSound` in `prefs.json`, read at `backend/config.py:554` and `:592`, and there is no environment variable for either.

## The dashboard

Cost and context live in Settings; the bar above the composer holds the context meter. The meter is a context meter, and it says so: the figure is the window the model reports, which a tokeniser's estimate could not give. The dashboard shows what the turn cost, what the standing prompt costs, memory's budget and what was avoided, and the cache hit rate.

Compaction is visible while it happens. The meter reads `compacting…` and the composer is disabled for
the session doing it, so a prompt typed during a fold cannot land in the transcript the fold is
rewriting (`static/app.js:1866-1873`, refused at `static/app.js:1763`). The state arrives on the same socket as
everything else, from `compacting_notice` in `backend/session_runtime.py:539`, and it is cleared when
the fold is written, not when the model answers: a fold that reclaimed nothing clears too. The figure
the meter shows afterwards is the surviving record, floored at what is actually stored, because the
number that matters is what the next request will pay.

Next: [what every switch does](settings.md).
