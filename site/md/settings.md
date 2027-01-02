# The settings map

Nine tabs, four of them visible until you ask for the rest. Every one of them writes a different file, which matters the moment you want to move your setup to another machine or work out why a change did not take.

| Tab | What it holds | What it writes |
|---|---|---|
| **General** | Profile selector, project roots, permissions, the fallback model, the Interface section with both sound switches, their audition button and transcript density, server, updater, Restart server | `prefs.json`, `.env`, and this browser's `localStorage` for density (`static/app.js:115-122`) |
| **Providers** | Endpoints, keys, per-model capabilities | `models.json`, `.env` |
| **Skills & Tools** | Skills (each with its visibility selector), knowledge, the tool list with a cost figure per tool, shell-overlap mode, and the language servers this machine offers | `~/.tacit/skills/`, `~/.tacit/knowledge/`, `prefs.json`, `~/.tacit/lsp.json` |
| **Appearance** | Twenty theme cards grouped by tone behind an `All / Dark / Light` filter, each card drawing its own colours; transcript density; Report mode with its view control beside it | theme, tone filter and density in this browser's `localStorage` (`tacit.theme`, `tacit.tone`, `tacit.density`), while Report mode lives in `prefs.json` (`backend/config.py:624`), because it changes what the agent is told |
| **Capabilities** | Sandbox backend, container image, PID ceiling, turn timeout | `capabilities.json` |
| **Learning** | The mode selector, the proposal queue, the analyzer | `learning.json` (`backend/config.py:119`) |
| **MCP** | Servers, allow and deny lists, Direct MCP, the audit log | `~/.tacit/mcp.json`, `mcp_audit.jsonl` |
| **Memory** | The mode switch, the token budget, every entry with its provenance | `memory.db` (`backend/config.py:120`), budget in `prefs.json` |
| **Plugins** | Each plugin, what it contributes, what it costs, enabled or not | `plugins.json` |
| **Prompts** | The standing blocks the harness sends, read back from the constants that send them | nothing; it is a viewer |
| **Automation** | Scheduled tasks: the switch, whether the agent may create them, and every task with its next firing, last outcome, run-now, pause and delete | `~/.tacit/schedule.json`, `prefs.json` |

The last seven are hidden behind the `advanced` checkbox (`static/platform.js:51-76`). Nothing else about them changes: a hidden tab is still the only place to edit the thing it owns.

## Where each default lives

Five of the optional systems default to off, and the code is the source of truth:

| System | Default off | In |
|---|---|---|
| Version control tools | `allowVersionControl` absent from `prefs.json` | `backend/config.py:620` |
| Sudo elevation | `sudoEnabled` absent from `prefs.json`, and no password stored | `backend/sudo.py:341` |
| Plugins | empty `enabled` list | `backend/plugin_manager.py:70` |
| Learning | `mode = "learn-off"` | `backend/providers.py:30` |
| Memory | `mode = "off"`, budget 120 | `backend/providers.py:26` |
| MCP | `enabled` false on every added server | `backend/mcp_registry.py:94` |

Cost and containment are separate switches. Turning plugins on does not turn learning on, and a profile that moves the sandbox does not touch either.

## Execution policies

Three policies decide what a turn is allowed to force, and only one of them is a preference. An **interactive** turn follows the delivery guarantee switch, because the person can finish or redirect the work themselves. An **autonomous** turn, one launched by the Assistant's loop with nobody watching, forces the completion contract: the deliverable, the change, or a stated blocker, backed by evidence. A **benchmark** turn is graded after the process exits, so it forces the same machinery regardless of the switch. The resolved policy travels with the turn into its worker and is written into the run manifest, so an artifact names the policy it was produced under.

The autonomous prompt is the only one that differs from the interactive prompt; interactive and benchmark are byte for byte the standing prompt, and new benchmark wording has to earn its place through an ablation before it ships.

## General

The profile selector is here, not on a tab of its own. It shows each profile's measured starting cost against your live configuration, and applying one writes the tools, sandbox, memory and learning choices it carries. "Save current as a profile" takes what you have configured and names it.

Project roots decide which folders the workspace picker offers. Tacit does not guess where your projects live, so the list starts empty: `TACIT_PROJECTS_ROOTS`, or `projectRoots` in `prefs.json`.

Turn budget sets how long one reply runs: tool steps for the main loop, for a sub-agent, for a
research aspect, and for an Assistant reply with its tools armed, plus a token ceiling for the whole
turn. The ceilings exist to keep a runaway turn from filling the context with tool results nobody
asked for, so they are limits, not targets. Each field shows the default under the box; leaving a
field empty puts the default back. A number the environment already set (`TACIT_MAX_STEPS`,
`TACIT_SUBAGENT_STEPS`, `TACIT_RESEARCH_STEPS`, `TACIT_ASSISTANT_STEPS`,
`TACIT_TURN_TOKEN_BUDGET`) is greyed out and carries a note saying so, because a control that looks
editable and then ignores you is worse than one that is missing.

The Assistant's own cap is the one that decides whether a side conversation gets to finish a thought.
It was a constant inside `backend/assistant.py` for as long as the pane existed, six rounds, with
nothing said to the model about it, so a reply that went to read something often ended on the read
instead of on an answer. It is a budget now, it is stated in the pane's standing instruction, the
model is told the rounds it has left, and when they run out one more round is asked with no tools
armed so the answer still arrives (`backend/assistant.py:step_budget`).

**Fallback model** is a provider and a model, or nothing at all, and nothing is the default
(`static/platform.js:464-498`). It exists because `resolve_model` used to answer a ref this machine
no longer has with the first model in the registry: a session pointed at a removed provider ran on
something else, at that model's cost, quality and context window, and the transcript said nothing
about it. That substitution is gone. Now a session whose model is missing runs on the model you
chose here, and with no choice it stops and names what it could not find
(`backend/ai/engine.py:14-24`). The value is saved as `fallbackModel` in `prefs.json`
(`backend/routers/api.py:1177-1184`) and read by `backend/config.py:484-497`, where
`TACIT_FALLBACK_MODEL` outranks it. A ref that is stored but no longer in the registry is still shown,
labelled `not in the registry`, because a picker that reports only what would resolve keeps the broken
value invisible (`static/platform.js:470-476`). The compaction summariser is not nominatable and has
no hidden backup either: it writes the summary on the session's own model.

Permissions lists what the agent may do without asking, including the version control switch and, on
Linux and macOS only, the sudo switch: a checkbox, a password field, and a line saying what storing it
does and does not protect. It stays off until you save a password, and a command that asks for
elevation with nothing saved fails with the reason in its output rather than hanging on a prompt
(`backend/sudo.py:200`). Server shows the host and port and holds the restart. The updater checks `VERSION` against the repository and, when you press it, replaces the checkout and runs `pip install -r requirements.txt` again. It never runs `npm install` and never pulls a browser build: those stay yours to decide.

## Providers

Endpoints and keys. A key goes to `~/.tacit/.env`, is masked in the interface, and the agent's own file tools refuse that path. `models.json` holds the base URL, the model list and the per-model numbers: `temperature`, `maxTokens`, `contextWindow`. Those three are what the compactor and the cost meter read, and `backend/model_settings.py` says so out loud.

The numbers are filled from a bundled snapshot of the same catalog OpenCode reads (`backend/model_catalog.json`, from models.dev, with its fetch date in the file). Adding a provider by name fills its endpoint, wire and key variable; adding a model by name fills its context window, output limit and published thinking levels. Nothing is fetched while the server runs or while you fill the form, and the snapshot never overrides a number the provider reported, a probe measured, or you typed: it fills blanks only, including rows written before the snapshot existed. `scripts/refresh_model_catalog.py` rewrites the snapshot when the vendors move, and `--check` reports drift without writing.

The Assistant can be pointed at a different provider from the main agent, including a cheap local one, because it is a separate call with its own cost.

## Capabilities

The sandbox backend: `none`, `tacit-micro`, or `container`. The container fields are the image (default `python:3.12-slim`), whether to pull (default: no, so a run never depends on a registry being reachable), and the PID ceiling (default 256). See [Isolation and audit](isolation-and-audit.md) for what each backend actually enforces.

## Learning

Four modes: `learn-off` (default), `propose`, `auto`, `auto-low-risk`. The queue holds proposals with the exact repeated sentence, the session and turn it came from, and an edit field. Approving is what makes a rule a rule.

The analyzer runs on a daemon thread named `tacit-analyzer` (`backend/analyzer.py:723`), off the request path, and `sync_worker` starts it only while the learning mode needs it (`backend/analyzer.py:683-694`). It pattern-matches, so it spends no API call and sends nothing off the machine. The model pass is a separate module, `backend/proposal_pass.py`, off until a person turns it on (`backend/analyzer.py:8-13`).

## Memory

One switch, four modes: `off` (default), `explicit`, `jit`, `full` (`backend/memory_modes.py:7-13`). The budget is a hard cap on the rendered block, default 120 tokens, and an entry that does not fit is deferred rather than silently dropped. Every entry carries its provenance and is editable, and a pinned entry survives a prune.

`memory_recall` goes through `memory_modes.recall_for` rather than around it, which is what makes a hit count as used and push its expiry out (`backend/agent.py:597-635`). Under `explicit` and `off` it answers with the rule that applied instead of an empty result the model would read as "no memory" (`backend/agent.py:616-624`), and each retrieval is audited as `memory_retrieval` (`backend/agent.py:628-634`).

## MCP

Add a server by name and command (`npx`, `uvx`, `python -m`, or any path) or by HTTP URL. New servers are added **disabled**, and a disabled server costs nothing: its tools stay out of the prompt.

Two lists per server, allow and deny, and they are checked when a tool is *called*, not only when it is offered. A tool with a destructive-looking name asks for confirmation the first time. The audit log records every call with the arguments masked.

**Direct MCP mode**, off by default, puts a server's tools in the prompt as ordinary tool schemas instead of leaving them behind the four discovery helpers.

## Plugins

Each plugin shows what it contributes and what that costs, enabled or not. A plugin you have switched off is still priced, because the cost of a plugin you might switch on is the number you need before you decide.

## Appearance

Theme, transcript density and Report mode: three controls over one question, which is how much
of this screen is working and how much is answer. That is why density lives here and not under
General.

Twenty theme cards is a wall, so the panel groups them by tone (`static/harness.js:121-131`, `static/harness.js:158-164`) and
offers an `All / Dark / Light` segment above them (`static/harness.js:153-157`). The filter is
remembered in `tacit.tone`, it defaults to All so the panel never opens on an empty grid, and a
stored tone that no longer ships falls back rather than showing nothing
(`static/harness.js:128-131`). The theme you are wearing leads its group
(`static/harness.js:134-141`).

Each card draws the world it selects. The card carries `data-theme`, and inside it a sample line
built from that theme's own tokens: a tool name in `--accent-2`, a duration in `--fadetext`, a
sentence in `--muted`, and a filled pill in `--accent` under `--on-accent`
(`static/harness.js:106-116`, `static/style.css:3251`). Nothing is a description of a colour, so
nothing can disagree with the theme it describes. Hovering or keyboard-focusing a card previews
it live in the transcript, and the preview is released before the choice is committed, so a
pointer resting on a card cannot strand the interface in someone else's palette
(`static/harness.js:206-213`).

Density moves the transcript's own rhythm: the reading size, the row size and the space between
turns (`static/style.css:881`), three aliases that leave the type and spacing ladders alone. It
changes nothing the agent sees, and it is stored in this browser, so a fork or a reload of the
same session keeps your choice.

Report mode does change what the agent sees, which is why it is the only switch on this
page stored on the server rather than in this browser. Off, the standing prompt is the
figure the README publishes. On, it gains 317 characters asking for the answer under a
heading reading `## Report`, and the transcript splits each reply at that heading: the
answer in a card that counts its words against a 180-word ceiling, the running commentary
folded beneath it with its counts showing.

A reply with no such heading is not treated as a report. It renders as ordinary output and
the card says `No report written, check the output`. That is the opposite of the first
version of this, which filed an unmarked reply whole inside the card on the grounds that
showing the answer was safer than hiding it; in practice a model that ignored the
instruction produced a 2,400-word card, and a missing deliverable looked like a very long
one. The heading is also only honoured when it is a heading - `## Report`, or `## Report`
with a note after a colon or dash. A line reading merely "Report" in the middle of some
prose no longer splits the reply there, which would have filed everything after it as the
deliverable.

The instruction is asked for last in the prompt rather than fourth, which is the cheap half
of making a model obey a one-line formatting rule in a standing prompt that also contains a
project block, a tool guide, memory rules and a skills listing.

Next: [every knob, with its default](configuration.md).
