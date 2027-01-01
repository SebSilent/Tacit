# Cost and profiles

Tacit's cost per turn is made of parts you choose, and every one of them is measured before you
choose it. A profile is those choices captured under a name, so moving between "as small as possible"
and "everything on" is one action with a known price (`backend/profiles.py:3-9`).

## What the fixed cost is made of

The standing prompt is assembled in one function (`backend/ai/prompts.py:263`-328`):

| Part | Source | When it appears |
|---|---|---|
| Base instructions | `backend/ai/prompts.py:10-31` | always, or `SUBAGENT` (`:80-87`) for a delegated run |
| The version-control rule | `backend/ai/prompts.py:4-8`, chosen at `:179` | always, and it tracks the setting so the prompt never claims something the shell guard would refuse |
| Project scope | `backend/ai/prompts.py:69`-37`, added at `:167-168` | when the session has a usable project (`backend/config.py:1007`) |
| Scratch-workspace notice | `backend/ai/prompts.py:62`-44`, added at `:169-174` | when there is no usable project and a session id, so the model is told where it is working |
| Read-only or chat notice | `backend/ai/prompts.py:69`-50`, added at `:179-182` | per mode |
| Skill index | added at `backend/ai/prompts.py:310`-195` | only when skills exist; bodies are fetched on demand by the `skill` tool |
| Model-family guidance | added at `backend/ai/prompts.py:329-336`, blocks at `:377-396`, selection at `backend/config.py:1525` | only when the session's model belongs to a family with a measured failure to address. Never in the quoted figure, which is measured with no model at all |

On top of that sits the tool schemas, then plugin tools, then memory, then any eagerly injected MCP
schemas. `cost_of` returns those five numbers separately rather than one total, so a reader can see
which part of the bill moved (`backend/profiles.py:271-275`).

Two sets of schemas are outside the published figure by construction, because they are appended at
request time only when the thing they describe exists: the four MCP helper tools once a server is
configured, and the four `lsp_*` tools once a language server is named
(`backend/agent.py:1232-1237`, `backend/lsp/tools.py:67-74`). Measured against the default profile,
the language-server set is the second one: 22 schemas and 8.4 KB becomes 26 and 10.0 KB, about 416
tokens. An install that has no language server never pays it, and the published row stays true.

The published figures are in the README: 1266 characters of standing instructions, about 841 tokens on
Minimal and 2,466 on Default (`README.md:19-21`). A test reads the table back out of the README and
re-measures it against `cost_of`, because 1,889 stayed published for a while after the schemas grew
past it and nothing noticed.

## How a token figure is produced

There is no assumed tokenizer. `tiktoken` is used when it happens to be installed and a character
heuristic is used otherwise, at 4 characters per token rounded up, because real BPE tokenizers average
about 4 on prose and fewer on code and JSON (`backend/tokens.py:7-19`).

Two rules follow from that:

- **An estimate is never presented as exact.** `exact()` reports which mode the process is in
  (`backend/tokens.py:39-40`), `label()` prefixes an estimate with `~` (`:111-113`), and `estimate_of()`
  appends the word `estimate` for logs (`:116-120`).
- **A schema is priced as it is sent.** `estimate_tool_schema_tokens` serialises the whole tool
  definition, which is what the request `tools` array actually carries (`backend/tokens.py:63-68`), and
  `estimate_tools_tokens` sums it (`:71-72`). A message is content plus tool-call name and arguments
  plus a 4-token envelope (`:74-89`).

A plugin's cost is measured from its real schemas rather than from the number it declares
(`backend/profiles.py:153-155`).

## The built-in profiles

`BUILTIN` is the always-visible list (`backend/profiles.py:23-83`), and `default` is the active one until you
change it (`:85`).

| Profile | Tools | Sandbox | Memory | Learning |
|---|---|---|---|---|
| `minimal` | the seven core tools only | none | off | off |
| `default` | all, nothing extra | none | off | off |
| `safe` | all | tacit-micro | explicit | off |
| `power-isolation` | all | tacit-micro | explicit | off |
| `power-memory` | all | none | full | off |
| `full` | all | tacit-micro | full | off |

`CORE_TOOLS` is `read_file`, `write_file`, `edit_file`, `run_shell`, `grep_files`, `list_files` and
`glob_files` (`backend/profiles.py:20-21`). `tools: None` means the whole registry
(`:39`, `:147-148`). No profile turns learning on, because a profile sets cost and containment and does
not decide what Tacit is allowed to remember on its own (`README.md:174-175`).

**Bonsai** is a conditional built-in (`CONDITIONAL`), not part of `BUILTIN`: it is offered only while the
Bonsai plugin is enabled, and enabling that plugin through the API selects it automatically. It keeps
`tools: None`, so every default tool stays enabled and callable, but sets `prompt: "bonsai"` (a tiny standing
prompt) and `compact: True`. The wire advertises compact core+Bonsai schemas (`profiles.bonsai_advertised`),
while the dispatch boundary stays the full enabled set, so an unadvertised tool can still be called. The whole
standing cost therefore falls below Minimal's. Disabling the plugin hides the profile and restores the standard
prompt (`profiles.active_variant` resolves through `_all`, so a stale active name cannot keep the tiny prompt alive).

Two numbers describe how many tools you pay for and they differ on purpose. `cost_of` publishes 22 for
a default install, which is the registry minus the two memory schemas
(`backend/profiles.py:162-170`, `:268-272`). At request time a fresh install with no MCP server is
offered 18, because the four MCP helpers are also removed (`backend/agent.py:1168-1211`). The first
figure is what the profile owns; the second is what the model sees.

Memory is priced from the mode, not from a plugin, because one switch decides both what is injected and
what the agent may call (`backend/profiles.py:255`). `memory_recall` is counted only for a mode that
would actually offer it (`:278-288`), and the memory schemas are excluded from the base tool set so a
memory-off profile is not billed for tools it does not have (`:131-136`).

## What applying a profile does

`apply` switches and reports honestly what it could not turn on: a profile is a bundle of choices, and
if one cannot be honoured the rest still apply and the failed one is named with its reason, because a
profile must never silently give you less than it claims (`backend/profiles.py:374-379`).

The order matters. Capabilities are applied first so the memory mode and budget are in place before the
plugins and the toolset are decided (`backend/profiles.py:387-412`). A capability that has no adapter or
is unavailable is skipped with the reason from the registry (`:394-400`). Then every known plugin is
enabled or disabled to match the bundle (`:292-298`), the memory budget is written (`:299`), MCP direct
mode is set (`:300-303`), the tool set becomes `disabledTools` in prefs (`:305-307`), the active name is
saved (`:309-311`), and the whole thing is recorded as `profile_applied` with status `partial` when
anything was skipped (`:312`).

`capture` saves the live configuration under a name you choose, refusing a built-in name and resolving
legacy aliases first so a capture cannot shadow a real profile (`backend/profiles.py:405-412`). `delete`
refuses built-ins and falls back to `default` if the deleted profile was active
(`:335-348`). Custom names may not shadow built-ins even when listing (`:109-116`).

`current()` expresses the live state in the same shape as a profile, which is what makes "save current
as" and "what would this cost" the same computation (`backend/profiles.py:321-332`).

The routes are five: list, current, apply, capture, delete (`backend/routers/profiles.py:19-48`). The
list carries the active name, the current state, the memory budget and whether the figures are exact
(`:52-56`). Profiles are stored in `~/.tacit/profiles.json` (`backend/config.py:115`).

## The budget that memory gets

The startup memory block is capped at 120 tokens by default with a hard ceiling of 500
(`backend/memory_store.py:30-31`). The configured figure comes from `memoryBudget` in prefs, and a
value above the hard ceiling needs an explicit override flag, which lifts the ceiling to 100,000
(`backend/memory_store.py:140-149`, written by `backend/memory_store.py:157`). In `jit` and `full` modes half the budget is reserved for mid-turn
retrieval rather than spent at startup (`backend/memory_modes.py:25`).

## Context management, against the alternatives

Prompt size is half of it. The other half is what happens when a session gets long, and that is where
these designs differ most. Everything in this table was read out of the programs themselves on one
machine, not from their documentation.

| | Tacit | Claude Code | Hermes | little-coder | DSH |
|---|---|---|---|---|---|
| Standing prompt | **1266 chars** | large + CLAUDE.md | 23,367 chars | 7,747 chars | 6,195 chars |
| Tool schemas | **8.4 KB / 22** (four more helpers once an MCP server is configured, four more again once a language server is named: +1.6 KB, ~416 tokens) | all sent every turn | 52.5 KB / 32 | 10.4 KB / ~29 | 26.7 KB / 25 |
| External tools | **lazy, 4 helpers** | direct | direct | direct | direct |
| Compaction trigger | **window âˆ’ 33K reserve** | window âˆ’ ~33K reserve | 50% (75% under 512K) | delegated | delegated |
| Trigger at a 1M window | **967,000** | ~967,000 | 500,000 | none | none |
| Tail kept | **token budget, 4-40 msgs** | none | token budget, floor 8 | none | none |
| Cheap pre-pass before summarising | **yes** | none | yes | none | none |
| Summariser model | **the session's own**, or the fallback a person chose | none | cheap auxiliary | none | none |
| Fallback if summarising fails | **deterministic digest** | none | digest + cooldown | none | none |
| Compaction mid-turn | **yes** | none | yes | none | none |
| Task pinned against elision | **yes** | none | head protected | none | none |
| Per-turn guidance, appended | **yes** | none | none | yes (originated it) | none |
| Project instructions | **indexed, not inlined** | inlined always | a prompt section | guidance hint | a prompt section |
| Task state outside the window | **plugin, off by default** | todo list | state store | none | none |
| Concurrent sub-agents | **yes** | yes | yes | up to 4 | none |
| Tools called from a program (one round trip) | **off by default** | none | none | none | yes (PTC runtime) |
| Prompt-cache breakpoints | **sent on Anthropic** | yes | none | none | none |
| Cost reported while running | **yes** | percentage only | none | none | none |

### Where each piece came from

None of this was invented here.

- **The reserve model is Claude Code's.** Its trigger is not a percentage: it is the window minus a
  roughly fixed ~33K-token reserve, which works out at about 83% of a 200K window and 97% of a 1M one.
  Tacit used a flat 0.65 and was wrong at both ends: it compacted a 1M-token model at 650,000, throwing
  away 350,000 tokens of usable context, and an 8K model at 5,200, leaving too little to answer in.
  Adopting the reserve model is worth 317,000 extra usable tokens on a 1M window, and the triggers now
  agree with Claude Code's (`backend/config.py:188-198`).
- **The compaction mechanics are Hermes'.** Its `context_compressor.py` was ahead of what was here: a
  token-budget tail rather than a fixed message count, a cheap pre-pass that clears old tool output
  before paying a model to summarise it, iterative summaries that refine one handover note instead of
  stacking, headings marked *reference only* so the summary is not read as new instructions, and a
  deterministic fallback when the summariser fails. Tacit previously kept a fixed six messages, had no
  pre-pass, and returned nothing at all on a failed summary, which meant the transcript stayed full and
  the window cap silently elided it.
- **The per-turn guidance pattern is little-coder's**, with credit: the cleanest version of the idea,
  fitted here to this architecture.
- **The round-trip savings are DSH's, in two places.** Its `ptc-runtime` lets a model write a program
  against the host's tools instead of calling them one turn at a time; Tacit ports that as an AST walk
  over a small expression language (`backend/ptc.py:1-27`), because a spawned interpreter would hand the
  model the standard library. Its compaction offloads images from the folded region into durable files
  and leaves a reference behind; Tacit does the same (`backend/agent.py:4524`) so a fold reclaims the
  largest thing it touches without destroying the only copy.
- **The batching steer and the receiver-side scheduler are a pair, and neither half works alone.** The
  prompt line that tells a model to send independent calls together is Hermes' shape; the decision about
  which calls may actually overlap is made here, by a policy table the model cannot talk past
  (`backend/agent.py:4417`).

### What the mechanics do, and why each is there

- **The trigger counts the whole transcript**, tool results and reasoning included, which is where the
  size actually is (`backend/agent.py:1469-1502`). It reads two measures and answers to the larger: the
  *billed* prompt of the last provider call, at the plain fill target, and the *stored* record, at twice
  the target (`TACIT_STORE_COMPACT_FACTOR`). The store is what elision serves from: a store over the
  target means stubs in the wire, not an over-budget request, and folding it at the plain target
  summarised records whose wire was fine, which is how 1.0.8 came to compact sessions that needed no
  fold: every fold is a model call that replaces verbatim rows with a note. The billed measure keeps no
  headroom because it describes the request the provider will actually make.
- **A cheap pre-pass clears bulky tool output** from the rows about to be folded away, keeping the head
  of each result plus the fact that there was more (`backend/agent.py:1616-1644`). It shrinks what the
  summariser is sent; it does not replace it, and the summariser is still called.
- **Images in the folded region are written out before anything is summarised**
  (`backend/agent.py:4524`): the bytes go to `~/.tacit/offload/<session>/` and the row keeps a line
  naming the path, the mime type and the size, so the handover note says where the diagram went
  instead of describing a picture that no longer exists. A pasted screenshot is a megabyte of base64,
  which makes it both the largest thing a fold touches and the only thing a fold used to destroy. A
  tail image never moves; a write that fails degrades to the old behaviour with a warning rather than
  costing the compaction.
- **The tail is kept by token budget**, between 4 and 40 messages (`backend/config.py:208-210`). Six
  messages is six huge tool results on one turn and six one-line answers on the next: the first
  overflows the summariser's input and the second discards recent work that was cheap to keep.
- **Repeated compaction refines one handover note** instead of stacking summaries, because an earlier
  note falls into the region being summarised rather than being pinned
  (`backend/agent.py:1955-1962`).
- **A region too wide for one summariser call is summarised in parts**: each part is summarised on its
  own and the part notes are merged into the one note, so the far end of a very long region is not
  silently absent from it (`backend/agent.py:1774-1826`).
- **A failed summary still leaves a note**: a deterministic digest of the paths touched, the calls that
  failed and the most recent activity (`backend/agent.py:1655-1669`).
- **The note is framed as a record, not an instruction.** A handover that reads as a task list gets
  acted on, which is how a compacted session restarts work it already finished.
- **Compaction runs during a turn, not only between them** (`backend/agent.py:2014-2097`). Checking the
  size once before a turn begins is what let one investigation reach 1.9M prompt tokens on a
  108,000-token transcript with nothing reclaimed.
- **The standing prompt and the task are pinned against elision** (`backend/agent.py:1477-1481`). Pinning
  only the first message once lost a sub-agent its instructions: it kept the persona and dropped the
  question.

### Where Tacit is still behind

- **Prompt caching is directed where it can be, and shallowly.** Anthropic does not cache
  automatically: a request has to mark where the cacheable prefix ends, so Tacit speaks the native
  Messages API for Anthropic endpoints and places those breakpoints itself. Everywhere else it adds
  nothing, because OpenAI-compatible servers cache the prefix on their own and an unrecognised field can
  get a request rejected. What it does not do is place breakpoints along the growing transcript for
  Anthropic: two marks cover the stable prefix and the last message, which is the documented pattern,
  but a rolling strategy is possible.
- **The task strip is read-only.** The Task List plugin keeps the remaining work outside the window as
  data and survives compaction because it was never in the transcript, and the strip above the composer
  draws it, open over total, ticking items off. The model owns the list; a person cannot reorder or add
  to it from the strip the way Claude Code's panel allows.
- **Retrieval is keyword-only.** SQLite full-text search where the build has it, plain matching where it
  does not. No embeddings, deliberately, but that is a ceiling as well as a choice.

## What a turn costs as it runs

`backend/metrics.py` keeps the counters that make the cost of context discipline legible: what was
injected, and what was avoided by lazy loading, budgeting, compaction and delegation
(`backend/metrics.py:3-6`). The fields are instructions, task list, tool schemas, memory, injected MCP
schemas, then four savings counters, one per avoidance mechanism (`backend/metrics.py:22-25`).

Two ceilings stop a turn from running away. `TACIT_TURN_TOKEN_BUDGET` is a hard token ceiling that
defaults to no ceiling at all (`backend/config.py:236`), and `TACIT_COST_WARN` is the set of window
fractions at which a turn tells you what it is costing (`:206`). Compaction is decided against a
reserve model rather than a flat fraction by default: `TACIT_CONTEXT_RESERVE` leaves 33,000 tokens free
for the next turn's work (`:108`) and `TACIT_CONTEXT_FILL_FLOOR` refuses to compact below half the
window, so a small model is not starved (`:114`). The machinery itself is in
[architecture](architecture.md).

Next: [memory and learning](memory-and-learning.md).
