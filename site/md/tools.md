# Tools

The registry is one list: `backend/agent.py:901-1010`. It holds 23 tools, and each entry is a name, a
description the model reads, and a JSON schema. The handler that runs is looked up by name in `EXECS`
(`backend/agent.py:811-836`).

An oversized tool result is spooled whole instead of being lost at the wire limit: the clipped text names
the spool file under `~/.tacit/spool/<session>/`, and one `read_file` retrieves the tail bounded by the
normal read ceiling (`backend/agent.py:69-89`). The spool keeps the newest 20 files per session and drops
the older ones.

Nothing else in the product adds a tool to that list silently. Plugin tools and activated MCP schemas
are appended at the end of the same function (`backend/agent.py:1220-1246`), and both are off until
you turn them on.

## The 23

| Tool | What it does | Defined at |
|---|---|---|
| `list_files` | list files and folders, relative to the working project | `backend/agent.py:924` |
| `read_file` | read a file as numbered lines, with a range footer | `backend/agent.py:926` |
| `write_file` | create or overwrite a file | `backend/agent.py:929` |
| `edit_file` | replace a snippet that appears exactly once | `backend/agent.py:930` |
| `glob_files` | find files by name pattern | `backend/agent.py:932` |
| `grep_files` | search file contents with a regular expression | `backend/agent.py:933` |
| `run_shell` | run a command in the project directory | `backend/agent.py:936` |
| `skill` | read one skill's full instructions | `backend/agent.py:939` |
| `bg_start` | start a long-running command in the background | `backend/agent.py:956` |
| `bg_output` | read a background job's output | `backend/agent.py:961` |
| `bg_stop` | stop a background job | `backend/agent.py:965` |
| `fetch` | fetch a URL as readable text | `backend/agent.py:966` |
| `browser` | drive a real browser | `backend/agent.py:968` |
| `research` | a bounded multi-source check | `backend/agent.py:978` |
| `evidence` | record or read a citable fact | `backend/agent.py:984` |
| `task` | delegate to a sub-agent with its own context | `backend/agent.py:987` |
| `mcp_list_servers` | list MCP servers and what their tools would cost | `backend/agent.py:991` |
| `mcp_search_tools` | search the MCP catalogue by intent | `backend/agent.py:993` |
| `mcp_activate_tools` | inject MCP schemas for a few turns | `backend/agent.py:996` |
| `mcp_call` | call one MCP tool without paying its schema | `backend/agent.py:999` |
| `memory_recall` | search durable memory | `backend/agent.py:1009` |
| `memory_add` | propose a durable memory, pending review | `backend/agent.py:1012` |
| `session_archive` | read the frozen archive of rows a compaction folded away | `backend/agent.py:1023` |

### Appended only when configured

These are not in the registry, so they are not in the counts above. They appear in a request only
when the `lsp` switch is on and `~/.tacit/lsp.json` names a server that owns the file's extension;
otherwise the model is never told they exist.

| Tool | What it does | Defined at |
|---|---|---|
| `lsp_diagnostics` | what the language server thinks of one file now | `backend/lsp/tools.py:41` |
| `lsp_definition` | where the symbol at a position is defined | `backend/lsp/tools.py:47` |
| `lsp_references` | every place a symbol is used | `backend/lsp/tools.py:51` |
| `lsp_hover` | the documentation and inferred type at a position | `backend/lsp/tools.py:56` |
| `session_search` | search every session's transcript, ranked, with the matched words marked | `backend/session_search.py:259` |
| `run_program` | run a short program against the session's own read-only tools, in one round trip | `backend/ptc.py:40` |

Two more things happen without a tool call at all. A write that lands is sent to the server that owns
that file, so a verdict is in flight while the turn carries on (`backend/agent.py:4163-4168`), and
before a turn that wrote files may call itself finished the pending verdicts settle and ride the
closing call as a briefing (`backend/lsp/tools.py:135-165`). A server that says nothing is reported as
silence, which the model reads as a missing verdict rather than as approval.

Two different numbers describe how many tools you are paying for, and the difference is the gating
above. The profile table publishes 20 for a default install, which is the registry minus the two
memory schemas and the archive reader, each priced in its own bucket instead
(`backend/profiles.py:158-175`, `:271-273`). A fresh install with no MCP server configured actually
sees 16, because the four helpers are also removed at request time (`backend/agent.py:1193-1211`). The
published figure counts what the profile owns; the runtime figure counts what the model is offered.

## Five rules decide whether a tool is offered

**1. A disabled tool is gone.** `disabledTools` in `~/.tacit/prefs.json` removes entries by name
(`backend/agent.py:1147-1151`). The same list is what **Skills & Tools** edits.

**2. A read-only caller loses the tools that can change things.** `READONLY_BLOCKED` holds
`write_file`, `edit_file`, `run_shell`, `bg_start` and `bg_stop`, and adds `task`, `mcp_call`,
`mcp_activate_tools` and `memory_add` (`backend/agent.py:838-846`). `evidence` keeps its read actions
but refuses `add`; `browser` keeps `open`, `text` and `links`, but refuses the mutating `click`,
`type`, `screenshot` and `close` actions (`backend/agent.py:851-877`). Hiding a schema does not stop a
call, so `readonly_guard` runs again at dispatch (`backend/agent.py:876-907`). Every caller also
gets an `allowed_tools` set built from the exact schemas offered for that turn, and dispatch refuses
any other name, including every tool in chat (`backend/agent.py:2883-2909`, `:2367-2369`).

**3. The MCP helpers appear only when a server is configured.** With nothing in `mcp.json` the four
helpers are four dead ends that cost tokens and invite calls that can only fail
(`backend/agent.py:1193-1211`). Presence is the gate, not connectivity: a configured but stopped server
still gets them, because listing and searching are how the model learns what it could start.

**4. Memory tools follow the memory mode.** Both are removed when the mode is off
(`backend/agent.py:1178-1182`). `memory_recall` is removed again in `explicit` mode, because that mode
injects what you approved and leaves retrieval off, so the tool could only ever answer "not enabled"
(`backend/agent.py:1193-1211`, `backend/memory_modes.py:26-29`).

**5. The archive reader follows its own switch.** `session_archive` is removed when the archive
switch is off (`backend/agent.py:1179-1183`), and the same gate is enforced again at dispatch, because
a model that remembers the name from an earlier turn can still emit it and a refusal it can read is
the honest answer (`backend/agent.py:2368-2371`). The switch lives in Settings > Tools and its
default is on: a fold the model cannot read back is the loss the person feels, and the reader is
what makes a fold a reorganisation instead of a deletion (`backend/config.py:638-655`). It shipped
off and paid nothing for it, which was the problem: the fold still happened. `TACIT_ARCHIVE_TOOL=0`
pins it off for an install that wants neither.

## What the tools are told about themselves

The description is the only documentation the model gets, so three of them carry facts that used to
live only in the code.

`run_shell` states the shell and the operating system it is running on, read from config at the
moment the registry is built (`backend/agent.py:940-964`). `research` quotes
its own budget, `RESEARCH_ASPECTS`, `RESEARCH_STEPS` and `RESEARCH_TIMEOUT`, taken from
`backend/config.py:315`, `:309` and `:313` rather than written into the sentence, so the description
cannot drift away from the caps (`backend/agent.py:939-954`). `memory_add` says plainly that a
proposal lands pending review and is injected nowhere until you approve it
(`backend/agent.py:994-1000`).

## Results have to say where they stopped

Two reporting rules exist because a session showed what happens without them
(`backend/agent.py:210-215`, `:310-313`).

`read_file` ends with the range it actually delivered and the offset to continue from, so a partial
read never reads as a whole file. `grep_files` searches exactly what it is pointed at: a file path
searches that file, a directory path searches that tree, and a path that does not exist is an error
rather than a fallback to somewhere else.

The same facts now travel out-of-band as well. The file tools (`read_file`, `write_file`,
`edit_file`, `list_files`, `glob_files`) declare a structured side-channel and write how the
call really went there - status, path, sizes, line counts, an ambiguity's match count - so
"did this succeed" is a fact the harness reads, with the text prefix demoted to the fallback
it always was
(`backend/agent.py`, `_tool_meta`). The reader lifts those facts under one key at the call
boundary (`call_tool`'s `finally`), so both loops, the cards and anything else see the same
shape; the streamed `run_shell` facts land in exactly the same place the streamed path
already wrote them. The text the model reads is unchanged by all of it: a write says
`wrote N chars`, an ambiguous edit is refused with its match count, and the text rule
(`ERROR:` means failure) now only matters for the tools that have not been migrated yet.

Completion is evidence with a shape: the command, the count, the write it followed. "Verified"
means a run whose command actually
exercises, or runs the checker for, the artifacts this turn wrote, happened after the most
recent write, and exited clean (`backend/agent.py`, `_relevant_check`): `pwd`, an unrelated
probe, a pre-edit run and a failing test all verify nothing. Every check record carries the
command, what it exercised, whether the model saw the result, and which earlier failure of
the same call it repaired. Documentation-only turns owe no run at all - a paragraph is
delivered without a forced salvage round - while code files get their verify phase exactly
as before.

## Background jobs outlive their turn

`bg_start` deliberately releases the command from the per-turn worker's process containment
(`backend/extras.py:261-306`). Its stdin is disconnected and its combined stdout/stderr goes to
`~/.tacit/jobs/<id>.log`; the adjacent JSON row records the owning session, root pid, process-group
id on POSIX, the process's birth identity, command, working directory and start time
(`:269-274`). An ordinary turn or worker exit therefore leaves the job running. `bg_output` reads
that log from the end rather than loading it all, so a later worker using the same `TACIT_HOME` can
read a job without owning its original process handle (`backend/extras.py:110-128`, `:350-369`).

`bg_stop` kills the whole tree (`taskkill /T /F` on Windows, the process group on POSIX), waits for it
to die, and returns an error rather than claiming success if it is still running
(`backend/extras.py:139-258`, `:379-384`). A stop from a process that does not own the original
handle first proves the persisted pid is still the process the record registered, by its birth
identity; a reused pid or a record with no identity is refused, not killed
(`backend/extras.py:185-213`). The Stop control stops every persisted job belonging to
that session, without touching another session's jobs (`backend/session_runtime.py:1424-1474`). A
normal server exit stops all remaining jobs (`backend/extras.py:404-415`). Stopped and exited rows
and logs remain available for later `bg_output` calls; stopping a job which has already exited does
not claim to have killed it. Finished records and logs are kept for a week and capped at 200, pruned
on the next start; running jobs are never pruned (`backend/extras.py:309-348`).

**A restart does not lose the ending.** The record and the log already survived a server dying; what
did not survive was knowing how the job ended. At boot the harness takes back the jobs this machine is
still running, notices the ones that finished while nobody was watching, and tells the sessions that
started them (`backend/extras.py:1404`). A job started with `notify=true` posts one line into its
session: the id, how it ended, its command and the last line of its log, with a pointer back to
`bg_output` for the rest (`backend/extras.py:1320`). An idle session gets that as a turn; a busy one
gets it into the prompt queue rather than as a second turn; a session that no longer exists gets
nothing, and the log stays on disk for whoever goes looking. A reaper thread checks every 20 seconds
(`backend/extras.py:1350`), and everything is idempotent through the record's own stamps, so two boots
or two servers deliver nothing twice. A job whose session was deleted is stopped and its record
dropped rather than left running for nobody (`backend/extras.py:1376`). `bg_output` with an empty id
answers the question a restarted server actually faces - what is running here that I did not start -
naming adopted, orphaned and yet-to-report jobs (`backend/extras.py:1463`).

## Which tools can change your files

`MUTATING` is `write_file`, `edit_file` and `run_shell` (`backend/agent.py:1014-1018`). The first use
of any of them in a turn takes a snapshot of the workspace before it runs, and the result says so
(`backend/agent.py:1111-1136`, `:2380-2386`). `run_shell` is in that set because a command can rewrite
the tree, and the sandbox layer reports every file a command changed regardless of which tool ran it.

Snapshots are not agent tools. The agent cannot save its own work or rewind it; the undo belongs to
the person using Tacit (`backend/agent.py:811-836`).

## The repeat guard

The same call with the same arguments runs three times in a turn, and after that it is answered from
cache instead (`backend/agent.py:1033-1062`). Four blocked repeats in a row ends the turn early and
spends the last round on the deliverable rather than counting down to the step cap
(`backend/agent.py:4031-4041`).

`write_file` and `edit_file` are exempt from caching, because a repeated write may be a recovery and
silently skipping a mutation the model asked for would make the harness lie about what it did to the
project (`backend/agent.py:1025-1051`). `run_shell` is deliberately not exempt: the guard exists because
one benchmark cell spent 26 of its 29 shell calls on refused repeats.

## Tools that exist but are not in the registry

The learning analyzer and the migration importer have no tools at all. They are driven from the
interface, so they cost nothing in the schema budget and cannot be invoked by a model
(`backend/analyzer.py:14-16`). Snapshot and restore are the same story: they are server actions, not
agent actions.

Next: [architecture](architecture.md).
