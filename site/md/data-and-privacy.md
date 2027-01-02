# Data and privacy

Everything Tacit knows about you is in one directory, and the whole product is a Python program
serving plain pages over it. There are no accounts, no telemetry and no tracking
(`README.md:11-13`). Nothing leaves the machine except the requests you send to the model provider you
configured.

## Where it lives

`TACIT_USER_HOME` decides where the state directory is looked for, and `TACIT_HOME` moves the state
directory itself (`backend/config.py:83-84`). The defaults are your home and `~/.tacit`.

| Path | Declared at | What is in it |
|---|---|---|
| `sessions/index.json` | `backend/config.py:90` | one row per session: id, title, model, mode, thinking, project, created, updated |
| `sessions/<id>.json` | `backend/store.py:20` | the full transcript of that session |
| `sessions/deleted.json` | `backend/store.py:342` | the ids you have deleted, newest last, capped at 400 (`backend/store.py:335`). A delete has to outlive the copies of the list that are still holding it: a browser's `localStorage`, and any process that reopens the store. `create()` refuses an id on this list (`backend/store.py:53`) and the registry hands it to the page (`backend/store.py:317-322`) so a stale copy is dropped rather than created back |
| `prefs.json` | `backend/config.py:88` | interface and behaviour preferences, listed in [configuration](configuration.md) |
| `models.json` | `backend/config.py:86` | providers, base URLs, model list, the default ref |
| `.env` | `backend/config.py:87` | API keys |
| `secrets.json` | `backend/secrets.py:175`, read at `:192` | encrypted values, one per name |
| `secret.key` | `backend/secrets.py:63` | the 32-byte key those values are encrypted under, `0600` |
| `capabilities.json` | `backend/config.py:117` | the sandbox, memory and learning selections |
| `profiles.json` | `backend/config.py:115` | your saved profiles and which is active |
| `mcp.json` | `backend/config.py:114` | MCP servers, allow and deny lists |
| `mcp_audit.jsonl` | written at `backend/mcp_registry.py:119`, read at `:133-135` | every external tool call; arguments are summarized to 160 characters (`:125-130`) and an `env` field is redacted (`:115-116`) |
| `plugins.json` | `backend/config.py:106` | which plugins are enabled |
| `plugins/` | `backend/config.py:107` | user-installed plugins |
| `learning.json` | `backend/config.py:119` | proposals as artifacts, bounded at 200 rows (`backend/learning.py:38`) |
| `memory.db` | `backend/config.py:120` | durable memory, one SQLite file |
| `skills/` and `knowledge/` | `backend/config.py:95-96` | markdown you or Tacit wrote, read on demand |
| `evidence.jsonl` | `backend/config.py:97` | citable facts recorded during turns |
| `workspaces/` | `backend/config.py:94` | one scratch folder per session with no project |
| `checkpoints/` | `backend/config.py:104` | workspace snapshots, one folder per turn that wrote |
| `jobs/` | `backend/config.py:124` | one JSON registry row and combined output log per background job, including stopped and exited jobs |
| `queues/` | `backend/config.py:1344` | what you typed while a turn was running, one JSON file per session; an empty queue is no file (`backend/session_queue.py:9-16`) |
| `offload/` | `backend/config.py:1613` | the images a fold swept out of the wire, one folder per session, each replaced in the transcript by a line naming its path (`backend/agent.py:4524`); newest 40 sessions, contents older than a week dropped (`backend/agent.py:4591`) |
| `plans/` | `backend/config.py:103` | plan artifacts |
| `folders.json` | `backend/config.py:116` | the folder list the workspace picker shows |
| `benchmarks.json` | `backend/config.py:102` | per-model settings; the name predates its current use (`:98-101`) |
| `github.json` | `backend/config.py:89` | the connected GitHub account |
| `audit.jsonl` | `backend/config.py:118` | the ledger |
| `tacit.pid` | `backend/config.py:105` | the server's process id |

## What the browser holds

Nothing in this table reaches the server, and none of it survives a browser profile you delete.
It is listed because "what does Tacit store about me" has two answers, and the second one lives
on the machine that rendered the page (`static/app.js:140-152`, `static/harness.js:129`).

| Key | Written at | What it is, and why it is here rather than in `prefs.json` |
|---|---|---|
| `tacit.theme` | `static/app.js:491` | the world the interface is drawn in. Per browser, so two machines on one install can wear different themes |
| `tacit.tone` | `static/harness.js:244` | the Appearance panel's Dark / Light filter: which half of the picker you are working through |
| `tacit.density` | `static/app.js:152` | the transcript's rhythm. A view preference that changes no stored content, so the common case deletes the attribute instead of writing a third value |
| `tacit.reportView` | `static/app.js:437` | which half of a reply this window shows. The mode itself is server-side; the view is not |
| `tacit.sessions` | `static/app.js:523` | the last 120 messages of each session, so a reload paints before the socket answers |
| `tacit.active` | `static/app.js:526` | the session this window had open |
| `tacit.model`, `tacit.mode`, `tacit.thinking` | `static/app.js:3849`, `static/app.js:3891`, `static/app.js:3786` | this browser's defaults for a new session. The session's own values come from the server; these are what the pickers open on |
| `tacit.seen` | `static/app.js:3820` | that the first-run notice has been dismissed here |
| `tacit.assistantOpen`, `tacit.delegationOpen` | `static/assistant.js:629`, `static/delegation.js:335` | whether those panels were last open in this window |

The two that change what the agent sends are deliberately **not** here: report mode and the
memory budget live in `prefs.json`, because every device pointed at one install should get the
same instruction (`site/md/settings.md:127`), and the memory budget with it (`site/md/settings.md:14`).

## What a session is made of

The index is resolved on every call rather than cached at import (`backend/store.py:9-17`). It used to
be a module constant, which meant redirecting the sessions directory moved the session files and left
the index behind, so the two halves of the store disagreed about where they lived
(`backend/store.py:12-15`).

`merge`, the endpoint that accepts updates arriving from another browser, never creates anything. It
used to invent a session for every unrecognised id, which meant one page load could multiply the list,
because the client pushed its whole local set and the server materialised each one. An unknown id is
now ignored: a session is created by the user, not by a mention of an id (`backend/store.py:311-318`).

## Where a session's tools operate

One rule, shared by every caller (`backend/config.py:1219-1237`):

- a project that exists always wins, because a session with a workdir must never be re-rooted into a
  scratch folder;
- a project that is named but missing counts as no project, because silently working in the home
  folder is worse than working in a scratch folder and stale paths arrive from stored sessions;
- only then does the session get `~/.tacit/workspaces/<sanitized id>`, created on demand
  (`backend/config.py:1168-1183`).

The home directory is not a fallback any more. It used to be, which meant a session with no project,
or with a project that had since been deleted, read and wrote in your home folder with only a short
blocklist in the way (`backend/config.py:1224-1227`). The scratch folder is why
`WORKSPACES_DIR` exists at all (`backend/config.py:91-93`).

Session ids are sanitised to alphanumerics, dot, underscore and hyphen, with anything else replaced by
an underscore and the result capped at 48 characters (`backend/config.py:1165-1166`).

## Deleting

`remove_workspace` deletes one session's scratch folder when the session is removed, because a deleted
session's files would otherwise sit in `workspaces/` forever: nothing else collects them, and they are
the thing the model wrote while nobody had chosen a project for it (`backend/config.py:1186-1209`). It
refuses anything that is not a real per-session folder, since an empty id maps to the shared `default`
and a path outside `WORKSPACES_DIR` is not Tacit's to delete, and it returns false rather than raising,
because a failed cleanup must not make the delete look like it failed (`backend/config.py:1193-1209`).

The audit ledger is the exception. It is append-only and nothing in it is edited or removed, so the
interface action that looks like clearing it is a rotation: the file is renamed, kept, and the rotation
is recorded as the first entry of the new ledger (`backend/audit.py:115-134`). You can of course delete
`~/.tacit` yourself; the file is plain JSONL you can read, grep or remove (`backend/audit.py:8-10`).

## Keys and secrets

A provider key goes to `~/.tacit/.env`, is masked in the interface, and the agent's own file tools
refuse the path: `DENY_NAMES` is `{".env", "models.json", "secrets.json", "secret.key"}` and
`DENY_PARTS` is `.git`, `__pycache__`, `node_modules`, `.venv`, `venv` (`backend/agent.py:26-27`,
enforced at `:48-53`). A protected name is refused whether the call would read or write it
(`backend/agent.py:52`).

**The sudo password is stored encrypted, and that is a smaller claim than it sounds.**
`secrets.json` holds it under an HMAC-SHA256 keystream with an encrypt-then-MAC tag, and `secret.key`
holds the key, created `0600` (`backend/secrets.py:63`). No crypto package was added, because the
runtime is three packages (`requirements.txt:3-5`). What that buys: the password is not in
`prefs.json`, not in any transcript, and not in the `.env` and `prefs.json` copies the updater keeps.
What it does not buy: anything reading both files as this user can decrypt it, and the agent runs as
this user. Its own file tools are stopped by the name list above, and `run_shell` cannot reach
`~/.tacit` at all, because a shell without a project is rooted in a scratch folder rather than in your
home (`backend/config.py:1168-1183`), so `cat ~/.tacit/secret.key` comes back `outside the project`. A
process running as your user with no such rule in the way is not stopped by this.

The ledger masks on the way in rather than on the way out, at any depth, and the MCP layer redacts
before it writes its own log (`backend/audit.py:26-44`, `backend/mcp_registry.py:26-27`).

## Memory is local, and small

One SQLite file under the state directory, with full-text search when the SQLite build has it and
keyword search when it does not. No vector database is required (`backend/memory_store.py:12-14`,
`backend/memory_store.py:92`). Nothing is injected at startup unless it is explicitly enabled and fits
the configured budget, and the default budget is 120 tokens against a ceiling of 500, which an
explicit override pref lifts to 100,000 (`backend/memory_store.py:5-7`, `:30-31`, `:147-149`).

## What is never sent anywhere

The token count is computed locally: `tiktoken` is used if it happens to be installed and a character
heuristic is used otherwise, and an estimate is never labelled exact (`backend/tokens.py:7-10`).
Compaction's summariser call goes to the model you configured, and the model is not asked to find
learning candidates unless you turn that on (`backend/analyzer.py:8-13`). The analyzer reads finished
transcripts on a timer and writes proposals; that is its entire surface (`backend/analyzer.py:14-16`).

Next: [testing and benchmarks](testing-and-benchmarks.md).
