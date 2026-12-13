"""Bonsai: low-context, file-at-a-time authoring for Tacit.

The parent model designs the whole job first: an ordered file index, each file's
purpose, and the contracts between files. It then calls `file` once per path with
a small standalone brief. Each such call is a synchronous, fresh model request
with exactly two messages - a fixed one-file authoring rule and that brief - not
a detached subagent and never a concurrent fan-out.

The parent does not receive generated source and does not need to read it back.
The tool writes the response, records its hash and size in the design state, and
returns only progress and the next path. This is deliberate: reading each file
back would recreate the context cost this plugin exists to avoid. "Generated" is
therefore the honest claim; Bonsai does not claim that code was run or verified.

SESSION MEMORY (the second tool, `memory`)
------------------------------------------
The 16k window is a throughput limit, not a memory limit. The real conversation
lives in a per-session SQLite store (backend/session_memory.py); each turn the
most relevant slice is paged into the fresh briefing, and the turn's rows are
recorded back. It is opt-in: the subsystem is off until the Bonsai profile
enables it, so a session that has not asked for it is byte-for-byte unchanged.

The agent sees memory automatically - the turn pipeline records new rows and
injects a budgeted slice before every briefing; nothing needs to be called to
make long sessions survive. The `memory` tool is for the model to work that
store deliberately:
  recall(query)            ranked earlier facts/decisions (FTS + entity + salience)
  remember(fact, kind)     store one atomic fact now
  summarize(scope)         refresh a summary tier (recent | full)
  link(entity, fact_id)    connect a name to a fact (fuels entity retrieval + conflicts)
  task_state(key, value)   record a current slot; always injected first
  query_task_state()       read the slots back
  report()                 sizes, tiers, budget, last retrieval, maintenance state
  maintain()               force a forgetting pass now (see below)

AUTOMATIC MAINTENANCE (forgetting, safely)
------------------------------------------
Every MAINTAIN_EVERY_EVENTS (24) new events, `record()` runs one atomic pass:
merge repeated facts, decay salience with age, archive stale never-retrieved
facts, and flag contradictions (a newer fact that negates an older one about the
same entity marks the older `supersedes`). It never deletes - superseded and
duplicate facts are archived, the raw event stays in the transcript and archive.
`close_session()` runs the same pass forced, for session end. `maintain()`/the
tool run it on demand. The whole path is wrapped so a memory fault can never
break a turn.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import PurePosixPath

from backend import agent, config
from backend.ai import engine
from backend import session_memory as smem

PLUGIN = {
    "id": "bonsai",
    "name": "Bonsai Low Context",
    "description": "Design a multi-file task, then generate each planned file with a fresh "
                   "standalone model brief. Synchronous, sequential, and without source read-back.",
    "version": "1.0",
    "permissions": ["model", "filesystem", "storage"],
    "token_budget": 600,
    "settings": [],
}

MAX_BRIEF_CHARS = 12000
MAX_FILES = 64
# Bonsai's local plain mode decodes slowly by design. A long source file is
# allowed to finish rather than being mistaken for a hung request.
GENERATION_TIMEOUT_S = 600

FILE_SYSTEM = """You write exactly one complete file from one standalone specification.
The user message is the entire context; no other conversation or project files are available.
Return only the complete file content in one fenced code block. Do not explain, ask for
context, refer to missing files, or leave TODO placeholders."""


def mount():
    """Serve the Bonsai harness as a sub-app at /bonsai on the parent server.

    Same process, same Tacit modules - the harness reuses the engine, the session
    store and session_memory, and always runs with memory on. Returns the mount
    contract (prefix, asgi_app) that plugin_manager.collect_mounts() picks up.
    """
    from backend.plugins import bonsai_app
    return "/bonsai", bonsai_app.build_app()


def tools() -> list[dict]:
    return [
        {"type": "function", "function": {
            "name": "bonsai",
            "description": (
                "Low-context builder for multi-file work. First use action='design' with the goal "
                "and an ordered files architecture: each entry has path, purpose and contract "
                "(the exact names and interfaces other files rely on). Then use action='file' once "
                "per planned path with a complete standalone prompt for exactly one file. Every "
                "file request is fresh: only that prompt and the one-file rule are sent, never this "
                "conversation. Calls run synchronously in order. Do not read generated files back; "
                "trust the result and continue with the next path. Use action='status' for progress "
                "without file contents. Replacing a file also takes a fresh standalone prompt."),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["design", "file", "status"]},
                    "goal": {"type": "string",
                             "description": "The whole task, stored with the design, not resent per file."},
                    "conventions": {"type": "string",
                                    "description": "Shared conventions recorded in the design."},
                    "files": {"type": "array", "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "purpose": {"type": "string"},
                            "contract": {"type": "string"},
                        },
                        "required": ["path", "purpose", "contract"]}},
                    "path": {"type": "string",
                             "description": "One path already present in the design."},
                    "prompt": {"type": "string",
                               "description": "A tiny complete brief: file purpose, requirements and every "
                                              "interface it must honor. This is the only task text sent."},
                },
                "required": ["action"]}}},
        {"type": "function", "function": {
            "name": "memory",
            "description": (
                "Persistent per-session memory, so a small-context model behaves as if it "
                "remembers the whole session. The 16k window is only the working prompt; the "
                "real conversation lives in a local store and the relevant slice is paged in "
                "each turn. Actions: recall(query) finds earlier facts/decisions; "
                "remember(fact,kind) stores one; summarize(scope) refreshes a summary tier; "
                "link(entity,fact_id) connects a name to a fact; task_state(key,value) records "
                "a current slot; query_task_state() reads them back; report() shows memory size, "
                "budget and what was last retrieved. Use recall before assuming you have "
                "forgotten something from earlier in the session."),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["recall", "remember", "summarize", "link",
                                        "task_state", "query_task_state", "report",
                                        "maintain"]},
                    "query": {"type": "string", "description": "For recall."},
                    "fact": {"type": "string", "description": "For remember: the atomic fact."},
                    "kind": {"type": "string",
                             "description": "For remember: fact|decision|correction|preference."},
                    "entity": {"type": "string", "description": "For link: the name."},
                    "fact_id": {"type": "integer", "description": "For link: the fact id."},
                    "key": {"type": "string", "description": "For task_state: the slot."},
                    "value": {"type": "string", "description": "For task_state: its value."},
                    "scope": {"type": "string", "description": "For summarize: recent|full."},
                },
                "required": ["action"]}}},
    ]


def _state_path(session: str):
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", str(session or "default"))[:64]
    return config.HOME / "bonsai" / f"{safe or 'default'}.json"


def _load(session: str) -> dict | None:
    try:
        data = json.loads(_state_path(session).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("files"), list) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _save(session: str, state: dict) -> None:
    path = _state_path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1), encoding="utf-8")


def _path(value) -> str:
    text = str(value or "").strip().replace("\\", "/")
    pure = PurePosixPath(text)
    if (not text or pure.is_absolute() or re.match(r"^[A-Za-z]:", text)
            or ".." in pure.parts or "\x00" in text):
        raise ValueError("use a relative path inside the working project")
    clean = "/".join(part for part in pure.parts if part not in ("", "."))
    if not clean:
        raise ValueError("use a relative path inside the working project")
    return clean


def _status(state: dict, heading: str = "Bonsai low-context design") -> str:
    rows = state.get("files") or []
    done = sum(1 for row in rows if row.get("status") == "generated")
    lines = [f"{heading}: {done}/{len(rows)} generated."]
    lines.extend(("[x] " if row.get("status") == "generated" else "[ ] ")
                 + str(row.get("path") or "") for row in rows)
    nxt = next((row.get("path") for row in rows if row.get("status") != "generated"), None)
    lines.append(f"Next: {nxt}" if nxt else "all planned files have been generated.")
    return "\n".join(lines)


def _design(args: dict, session: str) -> str:
    goal = str(args.get("goal") or "").strip()
    files = args.get("files")
    if isinstance(files, str):
        try:
            files = json.loads(files)
        except json.JSONDecodeError:
            files = None
    if not goal:
        return "ERROR: design needs a goal"
    if not isinstance(files, list) or not files:
        return "ERROR: design needs an ordered files array"
    if len(files) > MAX_FILES:
        return f"ERROR: a Bonsai design is limited to {MAX_FILES} files"
    old = {row.get("path"): row for row in (_load(session) or {}).get("files", [])}
    rows = []
    seen = set()
    for item in files:
        if not isinstance(item, dict):
            return "ERROR: every design entry needs path, purpose and contract"
        try:
            path = _path(item.get("path"))
        except ValueError as exc:
            return f"ERROR: {exc}"
        if path in seen:
            return f"ERROR: {path} appears twice in the design"
        seen.add(path)
        purpose = str(item.get("purpose") or "").strip()
        contract = str(item.get("contract") or "").strip()
        if not purpose or not contract:
            return f"ERROR: {path} needs both a purpose and an interface contract"
        row = {"path": path, "purpose": purpose, "contract": contract,
               "status": "pending"}
        previous = old.get(path) or {}
        # A changed contract invalidates the old generated state. Otherwise a
        # design revision can add or reorder work without losing its progress.
        if (previous.get("purpose") == purpose and previous.get("contract") == contract
                and previous.get("status") == "generated"):
            row.update(previous)
        rows.append(row)
    state = {"version": 1, "goal": goal,
             "conventions": str(args.get("conventions") or "").strip(),
             "files": rows, "updated": round(time.time(), 3)}
    _save(session, state)
    return _status(state, "Bonsai low-context design stored")


def _file_content(text: str) -> str:
    """One complete file from a fenced response, or raw source without one."""
    text = str(text or "").strip()
    fenced = re.search(r"```[^\n]*\n(.*)\n```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    text = text.strip()
    return text + "\n" if text else ""


def _file(args: dict, ctx: dict, session: str) -> str:
    state = _load(session)
    if not state:
        return "ERROR: no Bonsai design; call action='design' first"
    try:
        path = _path(args.get("path"))
    except ValueError as exc:
        return f"ERROR: {exc}"
    row = next((r for r in state["files"] if r.get("path") == path), None)
    if row is None:
        return f"ERROR: {path} is not in the design; update the design first"
    brief = str(args.get("prompt") or "").strip()
    if not brief:
        return "ERROR: a complete standalone prompt is required"
    if len(brief) > MAX_BRIEF_CHARS:
        return f"ERROR: the standalone prompt is too long ({len(brief)} > {MAX_BRIEF_CHARS} chars)"
    stop = (ctx or {}).get("stop")
    if stop is not None and stop.is_set():
        return "ERROR: Bonsai generation cancelled"

    # Deliberately no parent messages, goal, architecture, earlier briefs or
    # file content. The path is the only extra fact the brief does not repeat.
    messages = [{"role": "system", "content": FILE_SYSTEM},
                {"role": "user", "content": f"File: {path}\n\n{brief}"}]
    try:
        answer = engine.chat(messages, ref=(ctx or {}).get("ref") or None,
                             timeout=GENERATION_TIMEOUT_S)
        if stop is not None and stop.is_set():
            return "ERROR: Bonsai generation cancelled"
        content = _file_content(answer.get("content")
                                or (answer.get("message") or {}).get("content") or "")
        if not content:
            return f"ERROR: the model returned no file content for {path}"
        agent.t_write_file(path, content, project=(ctx or {}).get("project"),
                           session=session, meta={})
    except (agent.ToolError, OSError, engine.EngineError) as exc:
        return f"ERROR: Bonsai could not generate {path}: {exc}"

    replaced = row.get("status") == "generated"
    row.update({"status": "generated", "prompt": brief, "chars": len(content),
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "generated": round(time.time(), 3)})
    _save(session, state)
    rows = state["files"]
    done = sum(1 for r in rows if r.get("status") == "generated")
    nxt = next((r.get("path") for r in rows if r.get("status") != "generated"), None)
    verb = "replaced" if replaced else "generated"
    result = (f"{verb} {path} ({len(content)} chars), {done}/{len(rows)}; "
              "it was not read back and not run.")
    if nxt:
        result += f" Next: {nxt}"
    else:
        result += " all planned files have been generated."
    return result


def call(name: str, args: dict, ctx: dict):
    if name == "memory":
        return _memory(args or {}, ctx)
    if name != "bonsai":
        return None
    args = args or {}
    session = str((ctx or {}).get("session") or "")
    action = str(args.get("action") or "status").strip().lower()
    if action == "design":
        return _design(args, session)
    if action == "file":
        return _file(args, ctx, session)
    state = _load(session)
    if state is None:
        return "ERROR: no Bonsai design; call action='design' first"
    return _status(state)


def _memory(args: dict, ctx: dict) -> str:
    """Dispatch the session-memory pseudo-tools. Session-scoped; the store is
    SQLite under ~/.tacit and survives restarts. Never calls the model."""
    session = str((ctx or {}).get("session") or "")
    if not session:
        return "ERROR: memory needs a session id"
    action = str(args.get("action") or "recall").strip().lower()
    if action == "recall":
        hits = smem.recall(session, str(args.get("query") or ""))
        if not hits:
            return "no matching memory; try different terms or check report"
        return "\n".join(f"- [{h['kind']} s{h['salience']:.1f}] {h['text']}" for h in hits)
    if action == "remember":
        res = smem.remember(session, str(args.get("fact") or ""),
                            kind=str(args.get("kind") or "fact"))
        return f"remembered (id {res.get('id')})" if res.get("ok") else f"ERROR: {res.get('error')}"
    if action == "summarize":
        res = smem.summarize(session, str(args.get("scope") or "recent"))
        return f"summary refreshed ({res.get('tokens')} tokens)" if res.get("ok") else "ERROR: summarize failed"
    if action == "link":
        if not args.get("entity") or args.get("fact_id") is None:
            return "ERROR: link needs entity and fact_id"
        smem.link(session, str(args.get("entity")), int(args.get("fact_id")))
        return f"linked {args.get('entity')} -> fact {args.get('fact_id')}"
    if action == "task_state":
        if not args.get("key"):
            return "ERROR: task_state needs key and value"
        smem.set_task_state(session, str(args.get("key")), str(args.get("value") or ""))
        return f"task state: {args.get('key')} set"
    if action == "query_task_state":
        rows = smem.get_task_state(session)
        return "\n".join(f"- {r['key']}: {r['value']}" for r in rows) or "task state is empty"
    if action == "maintain":
        r = smem.maintain(session, force=True)
        if not r.get("ok"):
            return f"ERROR: {r.get('error')}"
        return (f"maintenance: merged {r.get('merged', 0)}, archived {r.get('archived', 0)}, "
                f"contradictions flagged {len(r.get('contradictions', []))}")
    if action == "report":
        r = smem.report(session)
        c = r["counts"]
        m = r.get("maintenance", {})
        return (f"memory: {c['events']} events, {c['facts']} facts ({r['active_facts']} active, "
                f"{r['archived_facts']} archived, {r['superseded_facts']} superseded), "
                f"{c['entities']} entities, {c['summaries']} summaries; budget {r['budget']} tokens; "
                f"enabled {r['enabled']}; last maintenance through event {m.get('last_seq', 0)}")
    return f"ERROR: unknown memory action '{action}'"