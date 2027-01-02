# Configuration

Two layers decide how Tacit behaves: the environment, read once when `backend/config.py` is
imported, and `~/.tacit/prefs.json`, read on every request. Where both can set the same thing, the
environment wins and the interface reports that it has been outranked.

## The precedence rule, in code

Four settings are consulted in that order rather than stored as a plain constant:

| Setting | Environment | Preference | Decided at |
|---|---|---|---|
| Delegation model | `TACIT_DELEGATE_MODEL` | `delegateModel` | `backend/config.py:497-507` |
| Fallback model | `TACIT_FALLBACK_MODEL` | `fallbackModel` | `backend/config.py:511-524` |
| Turn worker shape | `TACIT_TURN_WORKER` | none | `backend/config.py:527-541` |
| Delivery guarantee | `TACIT_DELIVER_GUARANTEE` | `deliverGuarantee` | `backend/config.py:681-696` |
| Shell overlap | `TACIT_SHELL_OVERLAP` | `shellOverlap` | `backend/config.py:713-794` |
| Execution policy | `TACIT_POLICY` | none (the caller chooses) | `backend/policy.py` |

The execution policy is not a preference because it is not a personal taste: it names
what the turn is for. `interactive` is a person at the keyboard and follows the delivery
guarantee switch; `autonomous` is an unattended chain and forces completion;
`benchmark` is graded after the process exits and forces the same machinery. An explicit
choice from the caller outranks `TACIT_POLICY`, an autonomy chain implies `autonomous`,
and an unrecognised value reads as `interactive` so a typo cannot stop a turn.

The shell overlap case is the one the interface has to show, because a pinned environment variable
makes the switch in **Skills & Tools** do nothing. `backend/config.py:569-576` exists to answer that
question so the switch can say so instead of lying (`backend/config.py:646-652`).

`TACIT_TEMPERATURE` is the exception to "environment always wins": it is a person typing a number,
so a per-model `temperature` in the catalog beats it for that model
(`backend/config.py:1060-1063`, `backend/ai/engine.py:22`).

## Environment variables

Every name below is read out of `os.environ`, and every default shown here is copied from the
code that reads it, so the code stays the authority when the two disagree.

### Where things live

| Variable | Default | Read at |
|---|---|---|
| `TACIT_HOME` | `~/.tacit` | `backend/config.py:84` |
| `TACIT_USER_HOME` | your home directory | `backend/config.py:84` |
| `TACIT_PROJECTS_ROOTS` | none | `backend/config.py:1085` |

`TACIT_USER_HOME` moves where `~/.tacit` is looked for without moving the state directory itself,
which is what the tests use to keep a run off your real data.

### Server

| Variable | Default | Read at |
|---|---|---|
| `TACIT_HOST` | `0.0.0.0` | `backend/config.py:136` |
| `TACIT_PORT` | `8550` | `backend/config.py:137` |

The default bind is reachable from your network; loopback is a choice you make
explicitly.

### The agent loop

| Variable | Default | Read at |
|---|---|---|
| `TACIT_MAX_STEPS` | `24` | `backend/config.py:143` |
| `TACIT_SUBAGENT_STEPS` | `12` | `backend/config.py:174` |
| `TACIT_ASSISTANT_STEPS` | `16` | `backend/config.py:180` |
| `TACIT_SUBAGENT_RESULT_LIMIT` | `4000` | `backend/config.py:181` |
| `TACIT_SUBAGENT_DEPTH` | `1` | `backend/config.py:182` |
| `TACIT_DELEGATE_MODEL` | session model | `backend/config.py:311`, `:487` |
| `TACIT_FALLBACK_MODEL` | none | `backend/config.py:524` |
| `TACIT_TURN_TOKEN_BUDGET` | `0`, no ceiling | `backend/config.py:263` |
| `TACIT_COST_WARN` | `0.25,0.5,0.75` | `backend/config.py:258` |
| `TACIT_TEMPERATURE` | `0.2` | `backend/config.py:158` |
| `TACIT_DELIVER_GUARANTEE` | on | `backend/config.py:692` |
| `TACIT_TURN_WORKER` | `process` | `backend/config.py:541` |
| `TACIT_WORKER_MAX_S` | `3600` | `backend/turn_worker.py:60` |
| `TACIT_DISABLE_JOB_OBJECTS` | off | `backend/proctools.py:129` |
| `TACIT_MANIFEST` | off | `backend/config.py:590` |
| `TACIT_TURN_POOL` | `12` | `backend/config.py:253` |
| `TACIT_TERM_POOL` | `8` | `backend/config.py:254` |
| `TACIT_ARCHIVE_TOOL` | on, pins the archive reader | `backend/config.py:579` |
| `TACIT_QUEUE_BUSY` | off | `backend/config.py:1356` |
| `TACIT_SCHEDULE` | off | `backend/config.py:1431` |
| `TACIT_SESSION_SEARCH` | off | `backend/config.py:1456` |
| `TACIT_PTC` | off | `backend/config.py:1563` |
| `TACIT_PTC_MODELS` | `auto` | `backend/config.py:1580` |
| `TACIT_PTC_STEPS` | `20000` | `backend/config.py:1594` |
| `TACIT_PTC_CALLS` | `12` | `backend/config.py:1599` |
| `TACIT_PTC_ITER` | `2000` | `backend/config.py:1604` |
| `TACIT_FAMILY_GUIDANCE` | `auto` | `backend/config.py:1510` |
| `TACIT_SCHEDULE_TICK` | `20` | `backend/config.py:1426` |
| `TACIT_LSP` | off | `backend/config.py:1396` |
| `TACIT_LSP_TIMEOUT` | `20` | `backend/config.py:1385` |
| `TACIT_LSP_WAIT` | `3` | `backend/config.py:1386` |

A turn's start, a compaction's summariser call, and terminal commands run on two dedicated pools
rather than the default executor, which `asyncio.to_thread` shares with git operations and the
updater (`backend/routers/chat.py:54-57`): a few terminals holding their threads for minutes used to
queue the next turn start behind them, and every session's prompt hung with nothing running. The
split keeps the two long-latency kinds apart: a terminal cannot starve a turn start, and a
compaction cannot starve a terminal. `TACIT_TURN_POOL` sizes the turn pool, `TACIT_TERM_POOL` the
terminal one.

`TACIT_QUEUE_BUSY=1` (or `queueWhileBusy` in prefs) changes what a prompt typed during a running
turn does. Off, it is refused: one session, one running turn, and the person hears "a turn is
already running". On, the message waits in a file of its own
(`backend/session_queue.py:76-93`, one JSON list per session under `~/.tacit/queues`) and starts as
the session's next turn when the running one retires (`backend/session_runtime.py:1833-1862`). The
guard itself is untouched (`backend/session_runtime.py:1138-1150`): queueing never starts a second
turn, and a message whose start was refused goes back to the head of the line rather than being
lost. Twenty messages is the bound; past it the queue refuses and says so. Deleting a session drops
its waiting prompts (`backend/routers/api.py:941`) without touching the running turn, and a restart
changes nothing, because the line lives in a file rather than in the process.

`TACIT_LSP=1` lets the agent ask a language server about the code it writes. The second condition is
yours as well: Tacit ships no language servers and installs none, so the switch does nothing until
`~/.tacit/lsp.json` names at least one (`backend/lsp/manager.py:51-75`). With either half missing the
four `lsp_*` tool schemas are not appended to the request at all
(`backend/agent.py:1232-1237`), which is what keeps the published per-profile figures true for an
install that has no language server - the capability is absent, and so is its cost.

Two of the three settings are patience, not correctness: `TACIT_LSP_TIMEOUT` bounds one request to a
server, and `TACIT_LSP_WAIT` bounds how long a diagnostics question waits for a verdict that arrives
by push rather than by reply (`backend/lsp/manager.py:228-271`). A server that answers too late is
reported as **silence**, never as a clean file - the distinction the whole layer turns on
(`backend/lsp/manager.py:385-430`). A server that dies mid-question is reported as a broken
capability and left out of the way for thirty seconds rather than respawned per call.

The file is one object keyed by a name you choose, and it is plain JSON so an agent can write it when
you ask it to install a server:

```json
{
  "servers": {
    "python": { "command": ["pyright-langserver", "--stdio"], "extensions": [".py"] },
    "rust":   { "command": ["rust-analyzer"], "extensions": [".rs"] }
  }
}
```

`command` is argv, never a shell string, and Tacit runs it as it finds it: nothing is downloaded, and
a command that does not exist on this machine is reported as a failed server rather than retried per
call. `extensions` decides which files the server owns; `languageId` is optional and defaults to the
name. The same table is editable in **Settings > Skills & Tools**, which writes this file.

A write that lands tells the owning server immediately (`backend/agent.py:4163-4168`), so its verdict
is in flight while the turn carries on. Before a turn that wrote files is allowed to call itself
finished, the pending verdicts settle and ride the closing call as a briefing
(`backend/agent.py:3415-3421`, `backend/lsp/tools.py:135-165`): up to three files, their error lines
named, and an explicit note where a server said nothing. The gate buys no extra round and never fails
a write; it makes the last answer honest.

### Scheduled tasks

`TACIT_SCHEDULE=1` (or the `schedule` pref) lets an instruction be delivered at a time rather than
when someone types it. Tacit ships no cron and wants none of its sharp edges: the store is one plain
file (`~/.tacit/schedule.json`), the thread looks every `TACIT_SCHEDULE_TICK` seconds, and the
recurrence language is a deliberate subset of RFC 5545 - `DTSTART` plus `RRULE` with `FREQ`,
`INTERVAL`, `BYDAY`, `COUNT` and `UNTIL` (`backend/scheduler.py:133`). Anything outside that subset is
refused when the task is created rather than discovered when it is due, and a `FREQ=WEEKLY` with no
`BYDAY` is refused outright, because which weekday it meant would be a guess the person only discovers
on the day nothing arrived.

Occurrences are computed, not stepped through (`backend/scheduler.py:185`): `MONTHLY` on the 31st
clamps to February's last day and comes back for the months that have one, `COUNT` ends the task and
marks it finished rather than leaving it scheduled forever, and `UNTIL` bounds it. A machine that was
off for a week owes one message, not forty: catch-up delivers the latest missed occurrence and resumes
from now (`backend/scheduler.py:446`).

Delivery goes through the session's own front door (`backend/scheduler.py:354`). A busy session takes
the instruction into the prompt queue with origin `schedule`; an idle one starts a turn with origin
`autonomous`. One session still runs one turn. A task aimed at a session id that no longer exists is
reported as gone instead of being handed to a fresh session, because delivering an instruction
somewhere nobody is looking is worse than not delivering it.

The agent's four tools (`schedule_create`, `schedule_list`, `schedule_view`, `schedule_edit`) appear
only while the switch is on (`backend/agent.py:1237`), and a read-only caller - a sub-agent, a research
aspect - gets none of them: creating a task is a way to make the harness run work later, which is not
what read-only means. The first create or edit from an agent answers with `CONSENT NEEDED` and points
at `ask()` instead of writing the file (`backend/schedule_tools.py:83`); the grant is one pref, visible
and revocable in **Settings > Automation**. A task the person creates in that panel needs no such
question, because the click is the consent.

### Programmatic tool calling

`TACIT_PTC=1` (or the `ptc` preference) offers the agent one more tool: `run_program`,
which runs a short program against the tools that session already has
(`backend/ptc.py:496`). Three files to read and one line distilled from each is one round
trip instead of three, and every round trip a model does not make is the whole
conversation it does not resend.

It is an AST walk over a small expression language (`backend/ptc.py:90`) rather than
Python: literals, names, assignment, calls, comprehensions, f-strings,
slicing, lambdas and the pure builtins. No imports, no definitions, no attribute reach
into the harness, no `eval`, no file or network of its own. The only effects a program
can have are the tool calls it names, and each one goes back through the same dispatch a
direct call uses - same ids, same result shape, same `is_error`, same stop check, same
policy table. A program that names `write_file` is refused with the policy in the
sentence, because the table that decides what may overlap also decides what may run
inside a loop.

Why an interpreter rather than a subprocess: a spawned Python hands the model the
standard library and the filesystem, which is a different capability and a much bigger
conversation. Stdlib only, so nothing new is installed.

Three bounds stop a runaway program, each naming itself in the answer rather than
returning a truncated nothing - steps (`TACIT_PTC_STEPS`), tool calls
(`TACIT_PTC_CALLS`), and comprehension size (`TACIT_PTC_ITER`) - plus the turn's own
wall deadline from the shared work budget. A program that hits one returns the log of
the calls that did run. Exponentiation is left out of the grammar entirely rather than
bounded at run time: it is the one operator that turns a constant into a denial of
service, and no digest of three files needs it.

The schema is appended at request time like the other gated sets
(`backend/agent.py:1241`), so an install with the switch off publishes the same figures.
`ptcModels` narrows the offer to families you trust to compile a program; a model that
cannot will spend a turn learning it, which is the reason this is not on by default.

### Model-family guidance

Some models fail in ways the standing prompt can head off, and the same words are dead weight or harm
on the models that do not fail that way. So the extra blocks are selected by the model a session is
pointed at rather than shipped to everyone
(`backend/ai/prompts.py:334`, `backend/config.py:1525`):

| Block | What it stops | Which families |
|---|---|---|
| Following through | ending a turn on a described fix instead of the fix | gpt, codex, claude, gemini, gemma, grok, glm, qwen, deepseek, kimi, minimax, mistral |
| Answers and updates | going silent mid-turn and answering in fragments | gpt, codex |

The family comes from the model's name, or from a `family` entry in its per-model settings when the
name is not enough (`backend/config.py:1486`). An unknown model has no family and gets nothing added.

Two things make this safe to turn on by default. The published fixed cost is measured with no model at
all, so a family-gated block cannot move the figure the README quotes - the standing prompt every
profile pays for is byte for byte what it was. And the lists are ported rather than invented: they come
from Hermes' measured gating, whose comments carry the run counts behind them (0 progress notes in 52
runs before the block, 52 of 52 after). This harness has not re-measured that, which is why
`TACIT_FAMILY_GUIDANCE=off` exists, and why the same preference accepts a list of families you trust
instead of a global switch.

An unattended turn gets different wording, because "the person wants the outcome" presumes someone who
can stop you; it does not restate what the autonomous policy directive already says
(`backend/ai/prompts.py:388`). Chat turns and sub-agents get neither block: chat has no tools to fail
with, and a sub-agent's brief is its parent's instruction, not this machine's model history.

### Cross-session search


Searching every session's transcript reads the session files directly: there is no index to build and
no index to fall out of date, which is the same reason Tacit has no database
(`backend/session_search.py:167`). A deleted session therefore cannot reappear in a result, and an
edited one is found by its new words on the next keystroke. A quoted phrase must appear verbatim; bare
words are all required, and words that sit near each other rank above words scattered across a
document. Titles outrank what the agent said, and what you typed outranks both, because that is the
order a person actually remembers things in.

`TACIT_SESSION_SEARCH=1` (or the `sessionSearch` pref) gives the agent the same reach as a tool
(`backend/session_search.py:291`), appended to the request only while it is on
(`backend/agent.py:1237`) and refused at the call when it is not. Your own box needs no such switch:
it is the same machine's files, shown to the person who wrote them
(`backend/routers/api.py:1682`). The scan is bounded by sessions read, characters per row and a wall
clock, and an answer that hit a bound names which one, rather than returning a short list that reads
like a complete one (`backend/session_search.py:217`).

`TACIT_WORKER_MAX_S` is the worker's own hard ceiling, the backstop for a turn that has lost its
parent entirely; a watchdog reports and exits the worker when it is reached
(`backend/turn_worker.py:438-465`). `TACIT_DISABLE_JOB_OBJECTS=1` forces Windows job-object
assignment to fail, an escape hatch in the same shape as `TACIT_TURN_WORKER`: it exists so the
conformance suite can measure what the shell supervisor reports when containment is unavailable,
instead of only testing the happy path (`backend/proctools.py:118-130`).

### Tool output ceilings

| Variable | Default | Read at |
|---|---|---|
| `TACIT_TOOL_OUTPUT_LIMIT` | `6000` | `backend/config.py:163` |
| `TACIT_READ_OUTPUT_LIMIT` | `48000` | `backend/config.py:172` |
| `TACIT_FETCH_LIMIT` | `6000` | `backend/config.py:316` |
| `TACIT_BROWSER_TEXT_LIMIT` | `6000` | `backend/config.py:292` |
| `TACIT_BROWSER_TIMEOUT` | `90` | `backend/config.py:291` |
| `TACIT_BROWSER_SEARCH_TIMEOUT` | `120` | `backend/config.py:292` |
| `TACIT_SHELL_TIMEOUT` | `180` | `backend/config.py:173` |
| `TACIT_SHELL_OVERLAP` | `block` | `backend/config.py:669` |
| `TACIT_SHELL` | bash, or `COMSPEC` | `backend/config.py:60` |
| `TACIT_DEBUG` | off | `backend/debuglog.py:36-49` |
| `TACIT_PLAYWRIGHT_PATH` | auto-detected | `backend/config.py:268` |
| `TACIT_SKILL_INDEX_LIMIT` | `24` | `backend/config.py:314` |
| `TACIT_PARALLEL_CALLS` | `4` | `backend/config.py:1336` |

`TACIT_PARALLEL_CALLS` bounds how many tool calls of one round may run at once, 1 through 8.
It is the concurrency cap of the scheduler (`backend/agent.py:4433-4468`): a model may answer one
round with several calls, and the loop classifies every call by a policy table that stays out of
the model-visible schemas (`backend/agent.py:4367-4430`). Read-only tools and delegations join a
bounded concurrent group; an unknown tool, a mutating tool or any call the table has not judged
runs as a barrier, in the model's order, after the group before it has fully landed. The
`evidence` tool shows how far an argument may reach: `add` (recording a fact) is a barrier while
`get` and `list` join a group, because the same name can be either a read or a write there.

`read_file` has its own, much larger ceiling because a file is the one result the agent may have to
reproduce whole (`backend/config.py:163`, `:164`).

`TACIT_SHELL` overrides the shell every tool runs through: the sandbox, the terminal panel,
background jobs and `sudo` commands all run through this one binary with `-c`, so its
syntax is what commands get. It is resolved once at startup, deliberately set apart from the login shell:
`fish -c` reads a person's whole `config.fish` on every spawn (`backend/config.py:13-56`), so an
interactive plugin crash took down agent commands along with it. Left alone, it resolves to bash where
bash exists and `/bin/sh` where it does not, which is the shell the standing prompt has always
named. Set it to choose a different POSIX syntax such as zsh or dash. On Linux and macOS an
override that names fish is refused with a warning and bash takes the command: the override
picks a syntax contract, and fish's `-c` reads the whole interactive config on every spawn -
the crash class this setting must not re-open.

`TACIT_DEBUG=on` starts the process-activity log: every signal the harness sends or refuses to
send (with the code path that asked for it), every spawn and reap it records, and the exact
moment the shell that launched the server dies, with the surrounding events. It writes
`~/.tacit/debug.log`, capped at the newest 20,000 lines; the startup banner repeats the path.
Use it when a terminal reports a shell crash and the question is whose signal it was.

### Research

| Variable | Default | Read at |
|---|---|---|
| `TACIT_RESEARCH_ASPECTS` | `3` | `backend/config.py:295` |
| `TACIT_RESEARCH_STEPS` | `6` | `backend/config.py:304` |
| `TACIT_RESEARCH_TIMEOUT` | `240` | `backend/config.py:308` |

These three are quoted inside the `research` tool's own description, read from the config rather
than written out, so the sentence cannot drift away from the caps (`backend/agent.py:939-954`).

### Context and compaction

| Variable | Default | Read at |
|---|---|---|
| `TACIT_COMPACT_AT` | `0` | `backend/config.py:184` |
| `TACIT_CONTEXT_RESERVE` | `33000` | `backend/config.py:192` |
| `TACIT_CONTEXT_FILL_FLOOR` | `0.5` | `backend/config.py:198` |
| `TACIT_COMPACT_TAIL_TOKENS` | `200000`, a backstop | `backend/config.py:208` |
| `TACIT_COMPACT_TAIL_MIN` | `4` | `backend/config.py:209` |
| `TACIT_COMPACT_TAIL_MAX` | `40` | `backend/config.py:210` |
| `TACIT_COMPACT_TAIL_SHARE` | `0.4` | `backend/config.py:215` |
| `TACIT_COMPACT_PRUNE_KEEP` | `400` | `backend/config.py:218` |
| `TACIT_COMPACT_PRUNE_MIN` | `1200` | `backend/config.py:219` |
| `TACIT_SUMMARY_INPUT_MAX` | `160000` | `backend/config.py:227` |
| `TACIT_COMPACT_KEEP` | `6` | `backend/config.py:228` |
| `TACIT_COMPACT_MID_TURN` | `1` | `backend/config.py:232` |
| `TACIT_STORE_COMPACT_FACTOR` | `2.0` | `backend/config.py:244` |
| `TACIT_CONTEXT_BUDGET` | `120000` | `backend/config.py:144` |
| `TACIT_CONTEXT_BUDGET_MIN` | `24000` | `backend/config.py:152` |
| `TACIT_CONTEXT_BUDGET_MAX` | `2000000` | `backend/config.py:153` |

The wire budget is derived from the model's window, so the cap and the compaction trigger are the same
number: a 1M window targets 967,000 tokens and the budget is that many tokens in characters.
`TACIT_CONTEXT_BUDGET_MIN` floors a small window and `TACIT_CONTEXT_BUDGET_MAX` bounds the guess used
when no window is known. A fixed ceiling on a *known* window cut a 1M model's wire to 500k tokens
against a 967k trigger, so the fold fired at half the window the meter advertised.

`TACIT_COMPACT_AT` stays at `0` because `0` means "use the reserve model", which is the behavior the
code argues for at `backend/config.py:190` and `:308-359`. Setting it to a fraction opts out of that
model deliberately.

The stored transcript's own trigger gets headroom over the wire's (`backend/config.py:234-244`): the
*billed* measure fires at the plain fill target, the *stored* measure at the target times
`TACIT_STORE_COMPACT_FACTOR`, because a store somewhat over the target makes elision stub rows rather
than make the request over budget; folding the store at the plain target summarised records whose
wire was fine, which is how 1.0.8 came to compact sessions that needed no fold. `1.0` restores the
old behaviour.

The tail is sized by `TACIT_COMPACT_TAIL_SHARE` of the fill target, not by the token ceiling: an
absolute 8,000-token tail bound on every window over 20k tokens and collapsed a 967,000-token
transcript to a summary plus 8k rows (`backend/config.py:200-207`), which is the loss compaction
exists to prevent. The token ceiling is now only a backstop for a window so small the share would
swallow it.

### Snapshots, plans, git, providers

| Variable | Default | Read at |
|---|---|---|
| `TACIT_SNAPSHOT_MAX_FILE` | 2 MB | `backend/config.py:319` |
| `TACIT_SNAPSHOT_MAX_FILES` | `3000` | `backend/config.py:320` |
| `TACIT_PLAN_TASKS` | `4` | `backend/config.py:265` |
| `TACIT_PLAN_QUESTIONS` | `4` | `backend/config.py:266` |
| `TACIT_VCS_TIMEOUT` | `120` | `backend/vcs.py:26` |
| `TACIT_VCS_NAME` | none | `backend/vcs.py:177` |
| `TACIT_VCS_EMAIL` | none | `backend/vcs.py:178` |
| `TACIT_PROMPT_CACHE` | `auto` | `backend/config.py:1264` |
| `TACIT_ANTHROPIC_MAX_TOKENS` | `8192` | `backend/config.py:1266` |
| `TACIT_ANTHROPIC_VERSION` | `2023-06-01` | `backend/config.py:1267` |
| `TACIT_ANTHROPIC_THINKING` | `4096` | `backend/config.py:1268` |

The two git identity variables work only as a pair (`backend/vcs.py:176-180`), and they are read
before the values stored in **Settings**, not after.

`TACIT_PROMPT_CACHE=auto` marks cache breakpoints only on endpoints known to understand them,
because an OpenAI-compatible server that has never seen `cache_control` may reject the request
outright (`backend/config.py:1274-1279`).

### Test and portability hooks

`TACIT_OS` and `TACIT_PLATFORM` let a test report a different operating system to the harness
(`backend/config.py:13`, `:73`). They exist because the shell tool's description states the platform
it runs on (`backend/agent.py:936-937`), and that sentence has to be testable.

## prefs.json

Plain JSON at `~/.tacit/prefs.json` (`backend/config.py:88`), written through
`backend/config.py:676`. These are the keys the backend reads:

| Key | Read at | Notes |
|---|---|---|
| `model` | `backend/routers/api.py:913` | the session default when no ref is given |
| `thinking` | `backend/routers/api.py:74`, `:884` | reasoning level, written at `:891` |
| `delegateModel` | `backend/config.py:507` | overridden by `TACIT_DELEGATE_MODEL` |
| `fallbackModel` | `backend/config.py:524` | the model a session runs on when its own is gone; without it the turn fails and says so |
| `deliverGuarantee` | `backend/config.py:695` | overridden by `TACIT_DELIVER_GUARANTEE` |
| `shellOverlap` | `backend/config.py:713-794` | overridden by `TACIT_SHELL_OVERLAP` |
| `turnSound` | `backend/config.py:545` | on by default |
| `alertSound` | `backend/config.py:598` | off by default |
| `reportMode` | `backend/config.py:624` | off by default. On, the standing prompt gains 317 characters, asked last, for the answer under a `## Report` heading, and the transcript folds everything above it away; a reply with no such heading is shown as working with the card stating that no report was written. Off, those characters are not in the prompt at all and the heading, if a model writes one anyway, is just a heading |
| `allowVersionControl` | `backend/config.py:682` | absent means the agent may not run git |
| `sudoEnabled` | `backend/sudo.py:341` | absent means no elevation; honoured only where `sudo` exists |
| `disabledTools` | `backend/agent.py:1141-1151`, `backend/profiles.py:361` | tool names removed from the registry |
| `archiveTool` | `backend/config.py:576` | the archive reader's switch; absent means on |
| `queueWhileBusy` | `backend/config.py:1347` | a prompt typed during a running turn waits instead of being refused; absent means refused |
| `lsp` | `backend/config.py:1398` | the language-server tools; absent means off, and a named server is still required |
| `schedule` | `backend/config.py:1433` | scheduled tasks; absent means off, which means no thread, no tools and no file |
| `scheduleTick` | `backend/config.py:1441` | seconds between looks, 5 to 3600; overridden by `TACIT_SCHEDULE_TICK` |
| `scheduleConsent` | `backend/schedule_tools.py:85` | whether the agent may create or change tasks; the panel's Allow/Revoke button writes it |
| `sessionSearch` | `backend/config.py:1458` | the agent's `session_search` tool; absent means off, and it changes nothing about your own search box |
| `ptc` | `backend/config.py:1565` | `run_program`, the agent writing a small program against its own tools; absent means off |
| `ptcModels` | `backend/config.py:1582` | `auto`, `off`, or a list of model families the program tool is offered to |
| `ptcMaxSteps` / `ptcMaxCalls` / `ptcMaxIter` | `backend/config.py:1594` | the three bounds a program runs inside, each named in the answer when it fires |
| `familyGuidance` | `backend/config.py:1512` | `auto` (default), `off`, or a list of model families; selects which sessions get the family prompt blocks |
| `projectRoots` | `backend/config.py:1077` | folders the workspace picker offers |
| `noContextFiles` | `backend/routers/api.py:1084-1090` | stop reading `AGENTS.md` and friends |
| `memoryBudget` | `backend/memory_store.py:142` | startup memory ceiling in tokens |
| `memoryBudgetOverride` | `backend/memory_store.py:147` | lifts the 500 ceiling to 100,000 |
| `parallelCalls` | `backend/config.py:1340` | 1 through 8, default 4; overridden by `TACIT_PARALLEL_CALLS` |

The sound switches have no environment variable. That is deliberate: they describe the machine the
server is on, and a person who silenced it wants every device pointed at this install to stay
silent.

## The other files

| File | Written by | Holds |
|---|---|---|
| `~/.tacit/models.json` | `backend/config.py:995`, seeded at `:402-403` | providers, models, the default ref |
| `~/.tacit/.env` | `backend/config.py:87` | API keys, masked in the interface |
| `~/.tacit/secrets.json` | `backend/secrets.py:175`, read at `:192` | encrypted values, one per name; the sudo password is the only one today |
| `~/.tacit/secret.key` | `backend/secrets.py:63` | the key the store is encrypted under, hex, written `0600` |
| `~/.tacit/capabilities.json` | `backend/providers.py:195`, `:214` | the sandbox, memory and learning selections |
| `~/.tacit/profiles.json` | `backend/profiles.py:106-115`, read at `:122-131` | your saved profiles and which is active |
| `~/.tacit/mcp.json` | `backend/mcp_registry.py:62`, read at `:51` | servers, allow and deny lists, MCP settings |
| `~/.tacit/lsp.json` | you by hand, or Settings > Skills & Tools; read at `backend/lsp/manager.py:51-75` | the language servers this machine offers, and which extensions each owns. Absent means the `lsp_*` tools do not exist |
| `~/.tacit/schedule.json` | you by hand, or Settings > Automation; read at `backend/scheduler.py:57` | the scheduled tasks, their rules and their next firings. Absent means nothing is scheduled |
| `~/.tacit/queues/` | the prompt queue, one file per session; read at `backend/session_queue.py:39` | what a person typed while a turn was running. An empty queue is no file |
| `~/.tacit/jobs/` | `bg_start`, one JSON row plus one log per job; read at `backend/extras.py:55` | background commands and how they ended. A row outlives the server that wrote it, and the reaper notices what finished while nobody was watching |
| `~/.tacit/plugins.json` | `backend/plugin_manager.py:80`, read at `:67` | which plugins are enabled |
| `~/.tacit/learning.json` | `backend/learning.py:63`, read at `:51`, bounded at 200 rows (`:38`) | proposals as artifacts |
| `~/.tacit/audit.jsonl` | `backend/audit.py:62-64` | one line per important action |
| `~/.tacit/evidence.jsonl` | `backend/evidence.py:36-37` | citable facts recorded during a turn |

The bundled `backend/model_catalog.json` is not user state. It is a dated snapshot of the models.dev catalog, refreshed with `scripts/refresh_model_catalog.py`, and it is only consulted to fill numbers `models.json` does not state.

Container settings live in `capabilities.json` rather than in the environment because they are a
capability choice: `container_image`, `container_auto_pull` and `container_pids_limit` are read at
`backend/sandbox.py:805-820`.

## Installer variables

Four names are read by the installers and never by the server: `TACIT_REPO_URL` and `TACIT_BRANCH`
choose what to clone (`install.sh:10-11`, `install.ps1:13-14`), `TACIT_APP_DIR` and `TACIT_BIN_DIR`
choose where it lands (`install.sh:14-15`, `install.ps1:16-17`). `TACIT_NO_BROWSER=1` skips the
Playwright download and `TACIT_NO_PATH=1` declines to edit `PATH` (`install.ps1:18`, `:200`).
`TACIT_PORT` is read by the launcher the installer writes (`install.sh:178`, `install.ps1:205`).

Next: [tools](tools.md), or [data and privacy](data-and-privacy.md) for what each file contains.
