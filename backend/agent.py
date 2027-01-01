import collections
from concurrent.futures import ThreadPoolExecutor
import contextvars
import fnmatch
import hashlib
import inspect
import json
import os
import queue
import re
import subprocess
import time
import threading
from pathlib import Path

from . import (archive, audit, brain as brain_mod, budget as budget_mod, config, extras, guidance,
               lsp as lsp_mod, mcp_registry, memory_modes, memory_store, metrics, model_settings,
               plugin_manager, policy as policy_mod, ptc, sandbox, schedule_tools,
               session_memory, session_search, skills, store, sudo, thinking)
from . import tokens as token_mod
from .ai import engine, prompts

# The two files the sudo password lives in are protected with the rest. This stops the
# casual read, and `backend/secrets.py` says in plain terms why it stops nothing
# determined: the agent runs as the same user that can read both.
DENY_NAMES = {".env", "models.json", "secrets.json", "secret.key"}
DENY_PARTS = {".git", "__pycache__", "node_modules", ".venv", "venv"}
BLOCKED_BINARIES = {"git", "gh", "gitk", "tig", "hub"}
MAX_LIST = 300
MAX_GREP = 200


class ToolError(RuntimeError):
    pass


def _root(project: str | None, session: str = "") -> Path:
    """Where this turn's tools work. `config.work_root` owns the rule; see there.

    `session` is what makes a project-less turn land in its own scratch folder
    instead of the user's home directory. It is optional only so the call sites that
    genuinely have no session (a direct `run_terminal` from the API) still resolve
    somewhere sane; every tool reached through `call_tool` gets it injected.
    """
    return config.work_root(project, session)


def _safe(path: str, project: str | None, write: bool = False, session: str = "") -> Path:
    raw = Path(str(path or ".")).expanduser()
    base = _root(project, session)
    p = (raw if raw.is_absolute() else (base / raw)).resolve()
    if p.name in DENY_NAMES:
        raise ToolError(f"{p.name} is protected and cannot be read or written")
    parts = set(p.parts)
    if parts & DENY_PARTS and not p.is_dir():
        raise ToolError("that path is protected")
    if write and p.is_dir():
        raise ToolError("that path is a directory")
    return p


def _rel(p: Path, project: str | None, session: str = "") -> str:
    try:
        return str(p.relative_to(_root(project, session))).replace("\\", "/")
    except ValueError:
        return str(p).replace("\\", "/")


def _clip(text: str, limit: int | None = None, ctx: dict | None = None,
          label: str = "") -> str:
    """Trim a result to its wire limit; oversize it and the whole result is
    spooled to a managed file the model can read back.

    Without a `ctx` there is nowhere to spool to (test fakes, prompt estimates
    and the old callers that bounded already-bounded reads): the plain cut is
    returned and the caller's own recovery hint does the rest. With one, the
    note names the file, because a result the model only knows was long is a
    re-derivation waiting to happen.
    """
    limit = limit or config.TOOL_OUTPUT_LIMIT
    if len(text) <= limit:
        return text
    clipped = text[:limit] + f"\n…(truncated, {len(text)} chars total)"
    if ctx:
        spooled = _spool(label, text, ctx)
        if spooled:
            clipped += (f"\n(full output: {len(text)} chars spooled to {spooled}; "
                        f"call read_file(path='{spooled}') for the rest)")
    return clipped


# Commands whose only job is to print a file. Piping or grepping disqualifies a
# command from the hint, because there the cut is in a derived result, not in a source.
# The verb set is read from the overlap table so there is one vocabulary, not two that
# can disagree: `cat`/`type` arrive from it, while head/tail/less/more/sed are added by
# hand because no tool returns "the last N lines" and `sed` maps to edit_file there
# (printing a range is the one shape where it is a dump). Absorbing the old hint this
# way also fixes a gap: `type` (the file printer on Windows, which this platform runs
# on) was never covered at all.
_DUMPERS = tuple(v for v, (tool, _) in guidance.SHELL_OVERLAP.items()
                 if tool == "read_file") + ("head", "tail", "less", "more", "sed")
_FILE_TOKEN = re.compile(r"[A-Za-z0-9_./\\-]+\.[A-Za-z]{1,6}")


def _dumped_file(cmd: str) -> str:
    """The file a shell command is plainly printing, or '' if it is not just printing."""
    parts = str(cmd or "").split()
    if not parts:
        return ""
    # Anything piped or redirected is a derived result, and the cut in it is not the
    # file's length. Pointing at read_file there would send the agent away from the
    # search it was actually running.
    if any(tok in ("|", ">", ">>", "&&", ";", "2>") for tok in parts):
        return ""
    verb = parts[0].rsplit("/", 1)[-1].lower()
    if verb not in _DUMPERS:
        return ""
    if verb == "sed" and not any(p.startswith("-n") for p in parts[1:3]):
        return ""
    for tok in parts[1:]:
        if tok.startswith("-"):
            continue
        if _FILE_TOKEN.fullmatch(tok):
            return tok
    return ""


def _dump_hint(cmd: str, clipped: str) -> str:
    """Point a clipped file dump at the tool that can deliver the file whole.

    The transcript used to imply that a 17,578-character source file was 6,000 characters
    long, and the measured response was to keep re-probing it with other commands instead
    of ever reading it. `read_file` now returns files whole, so the hint names it.
    """
    name = _dumped_file(cmd)
    if not name or "truncated," not in clipped:
        return ""
    return (f"\n{name} is longer than this result, so it is cut off here. Call read_file "
            f"with path='{name}' to get the whole file (up to "
            f"{config.READ_OUTPUT_LIMIT:,} characters) instead of paging it through the shell.")


def _last_line_number(text: str, fallback: int) -> int:
    """The highest `N\t` prefix in a read_file body, so a clipped read can say
    which line it actually reached rather than which line was asked for."""
    for line in reversed((text or "").splitlines()):
        head, sep, _ = line.partition("\t")
        if sep and head.isdigit():
            return int(head)
    return fallback


def t_list_files(path: str = ".", project: str | None = None, session: str = "",
                 meta: dict | None = None) -> str:
    base = _safe(path, project, session=session)
    if base.is_file():
        if meta is not None:
            meta.update({"is_error": False, "status": "is_file",
                         "path": _rel(base, project, session),
                         "bytes": base.stat().st_size})
        return f"{_rel(base, project, session)} is a file ({base.stat().st_size} bytes)"
    if not base.exists():
        if meta is not None:
            meta.update({"is_error": True, "status": "missing", "path": path})
        return f"ERROR: {path} does not exist"
    rows = []
    for c in sorted(base.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
        if c.name in DENY_NAMES or c.name in DENY_PARTS:
            continue
        rows.append(("DIR  " if c.is_dir() else "FILE ") + _rel(c, project, session))
        if len(rows) >= MAX_LIST:
            rows.append(f"…(more than {MAX_LIST} entries)")
            break
    if meta is not None:
        meta.update({"is_error": False, "status": "listed",
                     "path": _rel(base, project, session),
                     "count": len(rows), "truncated": len(rows) > MAX_LIST})
    return "\n".join(rows) or "(empty)"


def t_read_file(path: str, offset: int = 0, limit: int = 2000, project: str | None = None,
                session: str = "", meta: dict | None = None) -> str:
    p = _safe(path, project, session=session)
    if not p.exists():
        if meta is not None:
            meta.update({"is_error": True, "status": "missing", "path": path})
        return f"ERROR: {path} does not exist"
    if p.is_dir():
        if meta is not None:
            meta.update({"is_error": False, "status": "is_dir", "path": path})
        return t_list_files(path, project, session)
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        if meta is not None:
            meta.update({"is_error": True, "status": "read_error", "path": path})
        return f"ERROR: {e}"
    start = max(0, int(offset or 0))
    if lines and start >= len(lines):
        return (f"ERROR: offset {start} is past the end of {_rel(p, project, session)} "
                f"({len(lines)} lines)")
    chunk = lines[start:start + max(1, int(limit or 2000))]
    if meta is not None:
        meta.update({"is_error": False, "status": "read",
                     "path": _rel(p, project, session), "offset": start,
                     "lines_shown": len(chunk), "lines_total": len(lines)})
    body = "\n".join(f"{start + i + 1}\t{ln}" for i, ln in enumerate(chunk))
    clipped = _clip(body, max(200, config.READ_OUTPUT_LIMIT - 96))
    last = _last_line_number(clipped, start + len(chunk))
    remaining = len(lines) - last
    if remaining > 0:
        tail = (f"\n…(lines {start + 1}-{last} of {len(lines)} shown; "
                f"pass offset={last} for the next {remaining})")
    else:
        tail = f"\n…(lines {start + 1}-{last} of {len(lines)} shown; end of file)"
    if meta is not None:
        held = meta.setdefault("lines_shown", len(chunk))
        meta["clipped"] = bool(len(clipped) < len(body))
        meta["last_line"] = last
        if held != len(chunk):
            meta["lines_shown"] = held  # the clip bit further: say by what
    return clipped + tail


def t_write_file(path: str, content: str, project: str | None = None,
                 session: str = "", meta: dict | None = None) -> str:
    p = _safe(path, project, write=True, session=session)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    if meta is not None:
        meta.update({"is_error": False, "status": "written",
                     "path": _rel(p, project, session), "bytes": len(content)})
    return f"wrote {len(content)} chars to {_rel(p, project, session)}"


def t_edit_file(path: str, find: str, replace: str, project: str | None = None,
                session: str = "", meta: dict | None = None) -> str:
    p = _safe(path, project, write=True, session=session)
    if not p.exists():
        if meta is not None:
            meta.update({"is_error": True, "status": "missing", "path": path})
        return f"ERROR: {path} does not exist"
    text = p.read_text(encoding="utf-8", errors="replace")
    n = text.count(find)
    if n == 0:
        if meta is not None:
            meta.update({"is_error": True, "status": "not_found", "path": path})
        return f"ERROR: search text not found in {path}"
    if n > 1:
        if meta is not None:
            meta.update({"is_error": True, "status": "ambiguous", "path": path,
                         "matches": n})
        return f"ERROR: search text appears {n} times in {path}; make it unique"
    p.write_text(text.replace(find, replace), encoding="utf-8")
    if meta is not None:
        meta.update({"is_error": False, "status": "edited",
                     "path": _rel(p, project, session), "replacements": 1})
    return f"edited {_rel(p, project, session)} (1 replacement)"


def t_glob_files(pattern: str, project: str | None = None, session: str = "",
                 meta: dict | None = None) -> str:
    base = _root(project, session)
    pat = str(pattern or "").strip()
    if not pat:
        if meta is not None:
            meta.update({"is_error": True, "status": "bad_pattern"})
        return "ERROR: pattern required"
    try:
        paths = base.glob(pat) if ("/" in pat or "\\" in pat) else base.rglob(pat)
    except (ValueError, OSError) as e:
        if meta is not None:
            meta.update({"is_error": True, "status": "bad_pattern"})
        return f"ERROR: bad pattern: {e}"
    hits = []
    try:
        for p in paths:
            if not p.is_file():
                continue
            if any(part in DENY_PARTS or part == "node_modules" for part in p.parts):
                continue
            hits.append(_rel(p, project, session))
            if len(hits) >= MAX_LIST:
                break
    except OSError:
        pass
    if meta is not None:
        meta.update({"is_error": False, "status": "matched", "pattern": pat,
                     "count": len(hits), "truncated": len(hits) >= MAX_LIST})
    if len(hits) >= MAX_LIST:
        return "\n".join(sorted(hits)) + f"\n…(more than {MAX_LIST} matches)"
    return "\n".join(sorted(hits)) or "(no matches)"


def _files_under(base: Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in DENY_PARTS and not d.startswith(".")]
        for name in filenames:
            yield Path(dirpath) / name


def t_grep_files(pattern: str, path: str = ".", project: str | None = None,
                 session: str = "") -> str:
    base = _safe(path, project, session=session)
    try:
        rx = re.compile(pattern)
    except re.error as e:
        return f"ERROR: bad pattern: {e}"
    if not base.exists():
        return f"ERROR: {path} does not exist"
    # A file path means that file. The old fallback searched its parent instead,
    # so grepping one module returned matches from its neighbours and a mistyped
    # path silently searched somewhere else entirely. Both read as real answers.
    files = [base] if base.is_file() else _files_under(base)
    rows, full = [], False
    for f in files:
        try:
            if f.stat().st_size > 2_000_000:
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                rows.append(f"{_rel(f, project, session)}:{i}: {line.strip()[:200]}")
                if len(rows) >= MAX_GREP:
                    full = True
                    break
        if full:
            break
    body = "\n".join(rows) or "(no matches)"
    if full:
        body += ("\n…(more matches; the list is capped; narrow the pattern or pass a "
                 "subdirectory)")
    return _clip(body)


_WRAPPERS = {"env", "sudo", "command", "nohup", "time", "nice", "xargs", "doas"}


def _blocked_shell(command: str) -> bool:
    """True if any command in the line invokes a version-control binary.

    Checks every command position (the start of the line and of each `&&`,
    `||`, `;`, `|` segment, after wrappers like sudo/env), so `<vcs>`, `x &&
    <vcs>`, pipes, subshells and absolute paths are all caught, while ordinary
    arguments that merely mention the word (e.g. `grep foo .`) are not.
    A guardrail that keeps the model out of version control, not a jail.
    """
    for segment in re.split(r"[&|;\n]+", str(command or "")):
        words = [w.strip().strip("'\"") for w in re.split(r"[\s()<>`]+", segment)]
        words = [w for w in words if w]
        i = 0
        while i < len(words) and (words[i].lower() in _WRAPPERS or re.match(r"^\w+=", words[i])):
            i += 1
        if i >= len(words):
            continue
        base = os.path.basename(words[i]).lower()
        if base in BLOCKED_BINARIES or base.rsplit(".", 1)[0] in BLOCKED_BINARIES:
            return True
    return False


def _audit_overlap(cmd: str, hit: dict, mode: str, chars: int, session: str) -> None:
    """Put the cost of an overlap line or a refusal in the ledger.

    Guidance is paid for on every step and is otherwise invisible, and "one short
    line" is a claim that needs checking rather than asserting: `run_shell` skips
    the ordinary tool row (`_audit_tool` returns early for it, because the sandbox
    writes a richer one), so without this the added tokens belong to no record.
    """
    audit.record("shell_overlap", session=session, tool="run_shell", mode=mode,
                 status="blocked" if mode == "blocked" else "noted",
                 verbs=",".join(hit.get("verbs") or [])[:60],
                 tools=",".join(hit.get("tools") or [])[:60],
                 chars=int(chars or 0), pure=bool(hit.get("pure")))


def t_run_shell(command: str, project: str | None = None, timeout: int | None = None,
                session: str = "", on_output=None, stop=None,
                meta: dict | None = None) -> str:
    """Run one shell command. `on_output` is injected by `call_tool`, never by the
    model; it is not in the tool schema, so no argument list can bring one in. It
    exists only so a person watching the card sees the run while it is happening;
    the string returned below, which is the model's entire view, is identical with
    or without it.

    `meta` is the structured side-channel (also injected, never model-fed): the
    run's status, exit code, backend and change count land there, so the loop
    does not have to guess success from the text's first characters. The string
    the model reads is unchanged; the caller's view of what happened is no
    longer inferred from it.
    """
    def _set_meta(status: str, is_error: bool, **extra) -> None:
        if meta is not None:
            entry = {"status": status, "is_error": is_error}
            entry.update(extra)
            meta.update(entry)

    cmd = str(command or "").strip()
    if not cmd:
        _set_meta("refused", True, exit_code=None, backend="none")
        return "ERROR: empty command"
    if not config.allow_vcs() and _blocked_shell(cmd):
        _set_meta("refused", True, exit_code=None, backend="none")
        return ("version control is turned off for the agent in this workspace. Use the Git panel "
                "for status, commits, branches, push and pull, or turn the agent's access on in "
                "Settings > Tools.")
    # A command that is nothing but a worse version of a first-class tool is refused
    # before it runs (mode "block"), and a real command that merely contains one gets
    # a line after the result ("advise", or the note block "block" declined to refuse).
    mode = config.shell_overlap()
    hit = guidance.overlap(cmd) if mode != "off" else None
    if hit and mode == "block" and hit["pure"]:
        refusal = guidance.overlap_refusal(hit)
        _set_meta("refused", True, exit_code=None, backend="none")
        _audit_overlap(cmd, hit, "blocked", len(refusal), session)
        return refusal
    # Everything runs through the sandbox layer, so which backend ran it, and what
    # it changed, is recorded whether or not isolation was in force.
    res = sandbox.run(cmd, project=project, timeout=timeout, session=session,
                      on_output=on_output, stop=stop)
    # The structured view, at the only place the sandbox result is still a
    # dict. Everything downstream renders text; the caller's is_error, exit
    # code and backend used to be inferred from that text and was wrong for
    # every exit-1 run whose output did not open with an error marker.
    _set_meta("cancelled" if res.get("code") == 130 else
              "timeout" if res.get("code") == 124 else
              "completed" if res.get("ok") else "failed",
              is_error=bool(res.get("code") in (130, 124)) or not res.get("ok"),
              exit_code=res.get("code"),
              backend=res.get("backend") or "none",
              changed=int((res.get("changed") or {}).get("count") or 0),
              duration_ms=res.get("duration_ms"))
    if not res.get("ok"):
        err = (res.get("stderr") or "ERROR: the command did not run").strip()
        if "timed out" in err:
            # A killed command may already have done something, and the obvious
            # next move (run it again) is the one that hangs again. Say so here,
            # where the model is reading it, rather than only in the step guidance.
            err += ("\nIt was killed, not finished: it may have partial side effects, and "
                    "re-running the same command will usually hang the same way. On Windows a "
                    "piped find/findstr/more can block on a full pipe buffer; use a different "
                    "command shape, or pass a longer timeout if the work is genuinely slow.")
        partial = (res.get("stdout") or "").strip()
        if partial:
            err += ("\n[stdout]\n" if err else "") + partial
        return _clip(err)
    out = res.get("stdout") or ""
    if res.get("stderr"):
        out += ("\n[stderr]\n" if out else "") + res["stderr"]
    _sig = (sandbox._signal_name(res.get("code"))
            if res.get("code") not in (0, None) else "")
    body = (f"exit code {res.get('code', 0)}\n{out.strip()}"
            + (f"\n(the command died by {_sig})" if _sig else ""))
    if res.get("backend") not in ("", "none"):
        changed = res.get("changed") or {}
        if changed.get("count"):
            names = (changed.get("added", []) + changed.get("modified", [])
                     + changed.get("removed", []))[:12]
            body += f"\n\n[{res['backend']}] {changed['count']} file(s) changed: " + \
                    ", ".join(names)
        for note in (res.get("notes") or [])[:2]:
            body += f"\n[{res['backend']}] {note}"
    if (sudo.uses_sudo(cmd) or sudo.complained(out)) and not sudo.armed() and res.get("code"):
        # The command ran as written and sudo answered it however it is configured to.
        # Saying which answer that was is the difference between the model moving on and
        # spending four steps trying to type into a terminal that has no keyboard. A
        # backend that has the switch on but does not feed it carries its own note from
        # the sandbox, so this one stays out of that case.
        # Two ways in, because a false positive turned up by running the thing: a command
        # carrying the word sudo only inside a string literal is not a sudo command, and was
        # being told about a password nobody asked for. Either sudo sits at a command
        # position, where it was going to be asked, or the output already contains sudo's
        # own line, which is how `sh -c "sudo …"` reaches it. A non-zero code is the third
        # gate, so `grep sudo auth.log` succeeding stays quiet.
        body += ("\n[sudo] Tacit supplied no password: the switch is off, or it is on with "
                 "nothing saved. If this failed asking for one, that is why. Settings > "
                 "Tools, Sudo.")
    clipped = _clip(body, ctx={"session": session, "project": project}, label="run_shell")
    hint = _dump_hint(cmd, clipped)
    # A clipped file dump already gets a precise sentence naming read_file and the
    # file; a second line saying the same thing is the bloat this exists to remove.
    if hint and hit and hit["tools"] == ["read_file"]:
        hit = None
    note = guidance.overlap_note(hit) if hit else ""
    if hit:
        _audit_overlap(cmd, hit, mode, len(note), session)
    return clipped + hint + note


def t_bg_start(command: str, project: str | None = None, cwd: str | None = None,
               session: str = "", notify: bool = False, meta: dict | None = None) -> str:
    if meta is not None:
        meta.clear()
    text = extras.bg_start(command, project=project, cwd=cwd, session=session,
                           notify=bool(notify))
    _set_bg_meta(text, meta, start=True)
    return text


def t_bg_output(id: str, tail: int = 4000, meta: dict | None = None) -> str:
    text = extras.bg_output(id, tail)
    _set_bg_meta(text, meta)
    return text


def t_bg_stop(id: str, meta: dict | None = None) -> str:
    text = extras.bg_stop(id)
    _set_bg_meta(text, meta, stop=True)
    return text


def t_fetch(url: str, max_chars: int | None = None,
            meta: dict | None = None) -> str:
    text = extras.fetch(url, max_chars)
    if meta is not None:
        meta.clear()
        failed = text.startswith("ERROR:")
        meta.update({"is_error": failed, "status": "fetched",
                     "url": str(url or ""), "chars": len(str(text or ""))})
    return text


def _set_bg_meta(text: str, meta: dict | None, *, start: bool = False,
                 stop: bool = False) -> None:
    """The job's facts, out of band: an id quoted in the text is not a key.

    `bg_start` replies "started [b7c3] in <cwd>: <cmd>", and reading that
    string back for the id is exactly the ERROR-prefix guess P2.4 exists to
    retire - so the three bg tools parse their one line once, HERE, and the
    loop and the ledger read structured values. is_error stays False even
    for "already stopped", because the model asked for the state it got.
    """
    if meta is None:
        return
    meta.clear()
    text = str(text or "")
    failed = text.startswith("ERROR:")
    import re as _re
    m = _re.search(r"\[([0-9a-f]+)\]", text)
    meta.update({"is_error": failed, "url": "",
                 "status": ("started" if start else
                            "stopped" if stop else "output"),
                 "job": m.group(1) if m else "",
                 "chars": len(text)})


def t_browser(action: str, url: str = "", selector: str = "", text: str = "",
              path: str = "", full: bool = False, project: str | None = None,
              meta: dict | None = None) -> str:
    from . import browser as B

    def _browser_meta(status: str, is_error: bool) -> None:
        if meta is not None:
            meta.clear()
            meta.update({"is_error": is_error, "status": status,
                         "action": act, "url": str(url or ""),
                         "selector": str(selector or "")})

    act = str(action or "").strip().lower()
    if act == "open":
        _browser_meta("open", False)
        return B.open_page(url)
    if act == "text":
        _browser_meta("text", False)
        return B.page_text(selector)
    if act == "links":
        _browser_meta("links", False)
        return B.page_links()
    if act == "click":
        _browser_meta("click", False)
        return B.click(selector)
    if act == "type":
        _browser_meta("type", False)
        return B.type_into(selector, text)
    if act == "screenshot":
        _browser_meta("screenshot", False)
        return B.screenshot(path, full)
    if act == "close":
        _browser_meta("close", False)
        return B.close()
    _browser_meta("bad_action", True)
    return "ERROR: action must be open|text|links|click|type|screenshot|close"


def t_evidence(action: str, source: str = "", note: str = "", snippet: str = "",
               id: str = "", project: str | None = None) -> str:
    from . import evidence as E
    act = str(action or "").strip().lower()
    if act == "add":
        return E.add(source, note, snippet)
    if act == "get":
        return E.get(id)
    if act in ("list", ""):
        return E.listing()
    return "ERROR: action must be add|get|list"


def t_memory_recall(query: str, limit: int = 5, project: str | None = None,
                    session: str = "", meta: dict | None = None) -> str:
    """Search durable memory on request; the retrieval half of jit and full.

    ``memory_modes.recall_for`` is what the mode was designed to route this
    through, and nothing called it: a session in jit mode promised per-turn
    retrieval and had none, because retrieval needs the question, which only
    the model has. So the tool is the missing caller, and it goes through the
    mode rather than around it, which is what makes a hit count as used and
    push its expiry out.
    """
    res = memory_modes.recall_for(query, project=project or "",
                                  limit=max(1, min(int(limit or 5), 20)))
    items = res.get("items") or []
    if meta is not None:
        meta.clear()
    if not items:
        # explicit and off retrieve nothing by design; say which rule applied
        # rather than reporting an empty search the model reads as "no memory".
        if memory_modes.mode() in ("explicit", "off"):
            if meta is not None:
                meta.update({"is_error": False, "status": "mode-off",
                             "mode": memory_modes.mode(), "count": 0})
            return ("memory retrieval is not enabled for this mode, only the notes "
                    "injected at startup are available")
        if meta is not None:
            meta.update({"is_error": False, "status": "no-match",
                         "mode": res.get("mode"), "count": 0})
        return "No matching memories."
    if meta is not None:
        meta.update({"is_error": False, "status": "hits",
                     "mode": res.get("mode"), "count": len(items),
                     "tokens": int(res.get("tokens") or 0)})
    audit.record("memory_retrieval", session=session, backend="memory", status="ok",
                 mode=res.get("mode"), count=len(items),
                 tokens=int(res.get("tokens") or 0), query=str(query)[:120])
    return "\n".join(f"[{i['id']}] ({i['type']}, {i['confidence']}) {i['content']}"
                     for i in items)


def t_memory_add(content: str, type: str = "other", scope: str = "global",
                 confidence: str = "medium", project: str | None = None,
                 session: str = "", meta: dict | None = None) -> str:
    """Propose a durable memory. It lands pending review, never enabled.

    This is the same rule the learning system applies to a rule worth keeping:
    Tacit may notice something, it may not decide on its own what the person
    will carry into every future session. An approved memory then goes through
    the same startup budget as everything else; Settings > Memory is where it
    is read, approved and measured.
    """
    res = memory_store.add(content, type=type, scope=scope, confidence=confidence,
                           project=project or "", source="agent_suggestion",
                           source_session=session or "", enabled=False)
    if not res.get("ok"):
        if meta is not None:
            meta.clear()
            meta.update({"is_error": True, "status": "refused"})
        return f"ERROR: {res.get('error')}"
    m = res["memory"]
    if meta is not None:
        meta.clear()
        meta.update({"is_error": False, "status": "proposed",
                     "memory_id": m["id"], "pending": True,
                     "tokens": int(m.get("token_estimate") or 0)})
    audit.record("memory_proposed", session=session, backend="memory", status="ok",
                 memory_id=m["id"], tokens=int(m.get("token_estimate") or 0),
                 type=m.get("type"), scope=m.get("scope"))
    return (f"proposed memory #{m['id']} (~{m['token_estimate']} tokens), pending review; "
            f"it is not injected anywhere until you approve it in Settings > Memory.")


def t_session_archive(action: str = "info", query: str = "", offset: int = 0,
                      limit: int = 20, session: str = "") -> str:
    """Read this session's frozen archive — the rows compaction folded away.

    `session` is injected by call_tool from the turn's context, never taken
    from the model: a tool that could name another session's archive would be
    a cross-session read dressed as a lookup.
    """
    return archive.read(session or "", action=action, query=query,
                        offset=offset, limit=limit)


MEMORY_TOOL_NAMES = ("memory_recall", "memory_add")
# Named because two callers gate on it: tools_for hides it where retrieval is
# refused, and profiles.cost_at prices it only where it is offered.
MEMORY_RECALL = "memory_recall"

# The frozen archive's reader. Named because three callers gate on it: tools_for
# hides the schema while the switch is off, call_tool refuses the call even when
# the schema leaked, and the Tools tab routes its toggle to the archive switch
# rather than the shared disabledTools list.
ARCHIVE_TOOL = "session_archive"


def run_research(args: dict, ctx: dict, out: dict, parent_call_id: str = ""):
    """The research tool, driven like a sub-agent: events stream, result lands.
    Its wall clock and cancellation come from the caller's WorkBudget when one
    is in play: the research call reserves one child slot here, and its own cap
    can only ever shrink the budget's clock, never widen it. The nested aspect
    workers' spend drains the shared pool through their own runs.

    The old version ran the whole investigation and returned one string, which
    meant the interface saw nothing until the report was finished; minutes of
    tool calls with no tool_start, no notify, nothing. This yields the aspects'
    events as they happen, tagged `research: True`, and puts the report in
    ``out["result"]`` at the end, exactly as `run_subagent` does for `task`.

    `parent_call_id` doubles as the research call's own card id, which is what
    the heartbeats inside `research()` tick on; the one event type that stays on
    the main transcript rather than becoming `delegation_activity`, because
    `session_runtime` only redirects text/reason/tool_start/tool_end/notify.
    ``ctx["stop"]`` is handed down too: a Stop press now abandons the call at the
    next second instead of waiting out its wall-clock cap.
    """
    from . import research as R
    parent_work: budget_mod.WorkBudget | None = ctx.get("work")
    if parent_work is not None and not parent_work.reserve_children(1):
        out["result"] = (f"ERROR: the turn's delegation budget is spent; read the "
                        "sources yourself with fetch, or finish and report")
        return
    stop = (parent_work or budget_mod.WorkBudget()).stop or ctx.get("stop")
    deadline = (parent_work.deadline_in(config.RESEARCH_TIMEOUT_S)
                if parent_work is not None else None)
    report: list = []
    for ev in R.research(str(args.get("question") or ""), project=ctx.get("project"),
                         ref=ctx.get("ref"), call_id=parent_call_id or "",
                         stop=stop, deadline=deadline):
        if isinstance(ev, dict):
            yield {**ev, "research": True, "parent_call_id": parent_call_id}
        else:
            report.append(str(ev))
    out["result"] = "".join(report) or "ERROR: research produced nothing"


def t_skill(name: str, project: str | None = None) -> str:
    return skills.read(name)


def run_terminal(command: str, project: str | None = None, timeout: int | None = None,
                 session: str = "") -> dict:
    cmd = str(command or "").strip()
    cwd = _root(project, session)
    if not cmd:
        return {"ok": False, "error": "empty command", "cwd": str(cwd), "shell": config.SHELL}
    limit = max(1, min(int(timeout or config.SHELL_TIMEOUT), 600))
    try:
        # stdin: DEVNULL, same reason as every other spawn site. This one runs in
        # the server process rather than a turn worker, so it inherits the console
        # Tacit was started from: a command that reads input sits there until the
        # timeout kills it, and the person watching the terminal sees a hang with
        # no explanation.
        # POSIX: the explicit list form goes through config.SHELL, the same shell
        # the sandbox uses; shell=True here would have picked /bin/sh, a third
        # shell with subtly different rules from the one every other tool runs.
        windows = os.name == "nt"
        argv = cmd if windows else [config.SHELL, "-c", cmd]
        r = subprocess.run(argv, shell=windows, cwd=str(cwd),
                           stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=limit)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {limit}s", "cwd": str(cwd), "shell": config.SHELL}
    except Exception as e:
        return {"ok": False, "error": str(e), "cwd": str(cwd), "shell": config.SHELL}
    return {"ok": True, "code": r.returncode, "stdout": r.stdout or "", "stderr": r.stderr or "",
            "cwd": str(cwd), "shell": config.SHELL}


# ── MCP helper tools ──────────────────────────────────────────────────────
# These four are always available but tiny. The real MCP tool schemas are only
# injected when the agent activates them (or the user pins them), which is what
# keeps a busy MCP server from inflating the always-on prompt.

def t_mcp_list_servers() -> str:
    rows = mcp_registry.list_servers()
    if not rows:
        return ("No MCP servers configured. Add one in Settings → MCP. Its tools are "
                "discovered but stay out of your prompt until activated.")
    lines = []
    for s in rows:
        state = s["state"] + ("" if s["enabled"] else ", disabled")
        cost = token_mod.label(s["tools_tokens"])
        lines.append(f"- {s['id']}: {s['name']} [{state}] {s['tool_count']} tool(s), "
                     f"{cost} tokens if all injected")
        if s.get("error"):
            lines.append(f"    error: {s['error']}")
    return "\n".join(lines)


def t_mcp_search_tools(query: str = "", limit: int = 8) -> str:
    hits = mcp_registry.search(query, limit)
    if not hits:
        return "No MCP tools match that. Call mcp_list_servers to see what is connected."
    lines = []
    for e in hits:
        lines.append(f"- {e['name']} [{e['server_id']}] {token_mod.label(e['tokens'])} tokens, "
                     f"{e['danger']} risk\n  key: {e['key']}\n  {(e['description'] or '')[:200]}")
    lines.append("\nCall mcp_call(server_id, tool_name, arguments) to use one, or "
                 "mcp_activate_tools([key]) to make its schema callable for a few turns.")
    return "\n".join(lines)


def t_mcp_activate_tools(tool_keys=None, ttl_turns: int = 3) -> str:
    if isinstance(tool_keys, str):
        tool_keys = [tool_keys]
    res = mcp_registry.activate(list(tool_keys or []), ttl_turns)
    parts = [f"activated {len(res['activated'])} tool(s) for {ttl_turns} turn(s): "
             f"{', '.join(res['activated']) or 'none'}"]
    if res.get("unknown"):
        parts.append(f"unknown keys: {', '.join(map(str, res['unknown']))}")
    report = mcp_registry.injection_report()
    parts.append(f"MCP schemas now cost {token_mod.label(report['injected_tokens'])} tokens "
                 f"instead of {token_mod.label(report['discovered_tokens'])}.")
    return "\n".join(parts)


def t_mcp_call(server_id: str = "", tool_name: str = "", arguments=None,
               confirm: bool = False, project: str | None = None,
               session: str = "") -> str:
    if not server_id or not tool_name:
        return "ERROR: server_id and tool_name are required"
    res = mcp_registry.call(server_id, tool_name, arguments or {}, confirmed=bool(confirm))
    if not res.get("ok"):
        return f"ERROR: {res.get('error')}"
    return _clip(res.get("result") or "", config.TOOL_OUTPUT_LIMIT,
                 ctx={"session": session, "project": project}, label="mcp_call")


MCP_HELPER_NAMES = ("mcp_list_servers", "mcp_search_tools", "mcp_activate_tools", "mcp_call")


EXECS = {
    "list_files": t_list_files,
    "read_file": t_read_file,
    "write_file": t_write_file,
    "edit_file": t_edit_file,
    "glob_files": t_glob_files,
    "grep_files": t_grep_files,
    "run_shell": t_run_shell,
    "bg_start": t_bg_start,
    "bg_output": t_bg_output,
    "bg_stop": t_bg_stop,
    "fetch": t_fetch,
    "browser": t_browser,
    "evidence": t_evidence,
    "research": None,         # dispatched through run_research (see call_tool)
    "skill": t_skill,
    "mcp_list_servers": t_mcp_list_servers,
    "mcp_search_tools": t_mcp_search_tools,
    "mcp_activate_tools": t_mcp_activate_tools,
    "mcp_call": t_mcp_call,
    "memory_recall": t_memory_recall,
    "memory_add": t_memory_add,
    "session_archive": t_session_archive,
}

READONLY_BLOCKED = {"write_file", "edit_file", "run_shell", "bg_start", "bg_stop"}

# Read-only callers also lose these. Filtering the schema by name is not the whole
# job: `mcp_call` reaches any external tool including destructive ones, and it can
# be given confirm=true by the model itself, with nobody to ask. `task` opens an
# unbounded nested delegation from a panel that is advertised as a cheap side
# conversation. (Snapshots are not here because they are not agent tools at all:
# the agent's undo is automatic, and restore belongs to the person.)
READONLY_BLOCKED |= {"task", "mcp_call", "mcp_activate_tools", "memory_add"}

# Tools that read in one action and write in another. The guard below refuses the
# writing action rather than dropping the tool, so `evidence get` still works for
# a read-only caller.
READONLY_BLOCKED_ACTIONS = {
    "evidence": {"add"},
    "browser": {"click", "type", "screenshot", "close"},
}


def readonly_guard(name: str, args: dict) -> str:
    """An error string if a read-only caller may not make this call, else ''.

    Hiding a schema does not stop a call: a model that remembers the name can
    still emit it, and `call_tool` will run it. The interface offers a switch
    labelled "read-only tools" and the Assistant's own prompt tells the model it
    cannot change anything, so the refusal has to happen at the call as well.
    """
    if name in READONLY_BLOCKED:
        return f"ERROR: '{name}' is not available to a read-only caller"
    if name.startswith("mcp__"):
        # A direct MCP schema is `mcp_call` under another name, and `mcp_call` is
        # already blocked above. The side effect happens on the far side of a
        # subprocess, where nothing in this process can tell a read from a write,
        # so the read-only caller may not make either kind of call.
        return (f"ERROR: '{name}' is an external MCP tool; a read-only caller may "
                "not invoke one")
    blocked = READONLY_BLOCKED_ACTIONS.get(name)
    if blocked and str((args or {}).get("action") or "").strip().lower() in blocked:
        return (f"ERROR: {name} action='{(args or {}).get('action')}' writes settings, "
                "which a read-only caller may not do")
    return ""


def _fn(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
_I = {"type": "integer"}

# Asking is an action, not a hope. A doubt resolved inside the reasoning never
# reaches the person: they have to read the thinking stream to catch it, and the
# turn carries on with an interpretation nobody approved. `ask` makes the question
# a call the loop can see, and the call ends the turn, so the answer arrives as the
# next message and the work continues from what the person actually said.
ASK = "ask"
ASK_RESULT = ("Question put to the person; the turn ended so they can answer. "
              "Their reply is the next user message.")

# Said only where it is true. On cmd.exe a multi-line quoted body runs, exits 0 and does
# nothing, which is the worst failure an agent can meet: the tool reports success.
_SHELL_NOTE = ("A quoted command cannot span lines here, so write a script file and run it."
               if config.OS == "Windows" else "")

TOOLS = [
    _fn("list_files", "List files and folders. Relative paths resolve against the working project.",
        {"path": _S}, []),
    _fn("read_file", "Read a file as numbered lines. offset is a 0-based line index; the result "
                     "reports the range it showed and the offset to continue from.",
        {"path": _S, "offset": _I, "limit": _I}, ["path"]),
    _fn("write_file", "Create or overwrite a file.", {"path": _S, "content": _S}, ["path", "content"]),
    _fn("edit_file", "Replace a snippet that appears exactly once in a file.",
        {"path": _S, "find": _S, "replace": _S}, ["path", "find", "replace"]),
    _fn("glob_files", "Find files by name pattern, e.g. '*.py'.", {"pattern": _S}, ["pattern"]),
    _fn("grep_files", "Search file contents with a regular expression. path may be a directory "
                      "or a single file.",
        {"pattern": _S, "path": _S}, ["pattern"]),
    _fn("run_shell", f"Run a shell command from the working project directory, in "
                     f"{config.SHELL_KIND} on {config.OS}. Returns exit code, stdout and "
                     f"stderr. {_SHELL_NOTE}", {"command": _S, "timeout": _I}, ["command"]),
    _fn("skill", "Read a skill's full instructions. Skills are listed by name and description in "
                 "your system prompt; call this before following one. Some skills are hidden "
                 "and appear in no list: a skill the person names exists even when the list "
                 "lacks it, so call skill(name) with exactly that name instead of reporting "
                 "it missing. Install one by writing a markdown file with name/description/"
                 "and optional `hidden: true` frontmatter into ~/.tacit/skills/; that line "
                 "is also its visibility switch.", {"name": _S}, ["name"]),
    _fn(ASK, "Ask the person a question and stop. Calling this ENDS the turn: the question is "
             "shown with its options and their reply arrives as the next message. Use it for "
             "anything the request did not settle - an ambiguous instruction, a missing fact, a "
             "choice between approaches, an obstacle whose fix is the person's decision. Asking "
             "early is the correct outcome, not a failure; do not reason your way to a private "
             "answer and act on it. options are short answers they can pick in one click.",
        {"question": _S,
         "options": {"type": "array", "items": {"type": "string"},
                     "description": "Up to 6 short candidate answers."}},
        ["question"]),
    _fn("bg_start", "Start a long-running command in the background (dev server, watcher, slow "
                    "build). Returns an id you can poll. The job outlives this turn, and "
                    "notify=true makes it report how it ended back to this session when it "
                    "finishes - including if the server restarted while it ran.",
        {"command": _S, "cwd": _S, "notify": {"type": "boolean"}}, ["command"]),
    _fn("bg_output", "Read a background job's output and whether it is still running. "
                    "Pass an empty id to list every job this machine knows about, "
                    "including ones that outlived a server restart.",
        {"id": _S, "tail": _I}, ["id"]),
    _fn("bg_stop", "Stop a background job.", {"id": _S}, ["id"]),
    _fn("fetch", "Fetch a URL and return its text (HTML is reduced to readable text). Use it to "
                 "read documentation instead of guessing.", {"url": _S, "max_chars": _I}, ["url"]),
    _fn("browser", "Drive a real browser. action=open|text|links|click|type|screenshot|close. "
                   "open needs url; click/type need selector; type needs text. Use it for pages "
                   "that need JavaScript - plain pages are faster with fetch.",
        {"action": _S, "url": _S, "selector": _S, "text": _S, "path": _S, "full": {"type": "boolean"}},
        ["action"]),
    # Re-scoped on purpose. "Investigate a question across several sources" sold
    # this as deep research, and the only cost hint offered was "slower than a
    # plain fetch", which is true of almost everything. It is a bounded sweep
    # with a stated budget, so the budget goes in the description, read from
    # config so the sentence cannot drift away from the caps.
    _fn("research", f"Bounded multi-source check: up to {config.RESEARCH_ASPECTS} read-only "
                    f"sub-agents sweep in parallel ({config.research_steps()} steps each, "
                    f"{config.RESEARCH_TIMEOUT_S}s wall clock), then one cited report with an "
                    "Uncertainties section. Costs far more than `fetch`; use it when the "
                    "question needs several sources, not one.",
        {"question": _S}, ["question"]),
    _fn("evidence", "Record a citable fact (action=add with source/note/snippet), read one back "
                    "(get, by id) or list what is recorded.",
        {"action": _S, "source": _S, "note": _S, "snippet": _S, "id": _S}, ["action"]),
    _fn("task", "Delegate a focused investigation to a sub-agent with its own fresh context. "
                "Use it to map or search a codebase without filling your own context, only "
                "its report comes back, so ask one narrow question per delegation.",
        {"prompt": _S}, ["prompt"]),
    _fn("mcp_list_servers", "List configured MCP servers: state, tool count and what their "
        "tools would cost if injected. Nothing is injected by default.", {}, []),
    _fn("mcp_search_tools", "Search the tool catalogue of every connected MCP server by "
        "intent, e.g. 'open a github issue'. Returns matches with an activation key.",
        {"query": _S, "limit": _I}, ["query"]),
    _fn("mcp_activate_tools", "Make MCP tools callable for a few turns by injecting their "
        "schemas. Pass keys from mcp_search_tools. They deactivate on their own.",
        {"tool_keys": {"type": "array", "items": _S}, "ttl_turns": _I}, ["tool_keys"]),
    _fn("mcp_call", "Call an MCP tool. Prefer this when you already know what you need; it "
        "costs no schema tokens. Destructive tools require confirm=true.",
        {"server_id": _S, "tool_name": _S,
         "arguments": {"type": "object"}, "confirm": {"type": "boolean"}},
        ["server_id", "tool_name"]),
    # Memory is one system, gated on its own mode (Settings > Memory). These two
    # schemas appear only while that mode is on, so an install with memory off
    # pays nothing for a feature it is not using; the same rule the MCP helpers
    # follow. There is no Memory Vault plugin: the store, the budget and the
    # review live in the backend.
    _fn("memory_recall", "Search durable memory for things the user chose to keep. Use it "
                         "before asking the user to repeat themselves.",
        {"query": _S, "limit": _I}, ["query"]),
    _fn("memory_add", "Propose a durable memory for later sessions. It lands pending review "
                      "and is injected nowhere until the user approves it.",
        {"content": _S, "type": {"type": "string", "enum": list(memory_store.TYPES)},
         "scope": {"type": "string", "enum": list(memory_store.SCOPES)},
         "confidence": {"type": "string", "enum": list(memory_store.CONFIDENCE)}},
        ["content"]),
    # The frozen archive's reader. Off by default (Settings > Tools), so an
    # install that never turns it on pays nothing for it. What it reads is the
    # one thing no other tool can reach: rows a compaction folded away, kept
    # verbatim because a summary is written for the next request, not to be
    # asked questions of.
    _fn("session_archive", "Read this session's frozen archive: every transcript row a "
                           "compaction folded away, kept verbatim and never summarised. "
                           "action=info reports its size; action=search greps it by query; "
                           "action=read pages through it (offset, limit).",
        {"action": _S, "query": _S, "offset": _I, "limit": _I}, ["action"]),
]

SUBTASK = "task"

# Tools whose first use in a turn triggers an automatic snapshot. `run_shell` is
# included: a shell command can rewrite the tree, and a snapshot of this project
# costs about half a second, once per turn. The sandbox layer still reports every
# file a command changed.
MUTATING = {"write_file", "edit_file", "run_shell"}

# The subset that names a file it means to put on disk. `run_shell` mutates too and earns a
# snapshot, but its argument is a command rather than a path, so it can never say which file was
# owed. Only these two calls can turn a guess into evidence.
WRITE_TOOLS = ("write_file", "edit_file")

# Tools the repeat guard never caches: a repeated write may be a recovery, and
# silently skipping a mutation that was asked for would make the harness lie
# about what it did to the project. `run_shell` is deliberately NOT exempt:
# the guard exists because a cell spent 26 of 29 shell calls on refused
# repeats, so an identical command is a loop, not a recovery. Kept separate
# from MUTATING because "triggers a snapshot" is not "may loop freely".
REPEAT_EXEMPT = {"write_file", "edit_file"}

# How many times the same call with the same arguments may actually run in one turn before it is
# answered from cache instead. Two is "you are checking twice"; four is the feal loop, where 59
# shell calls had 10 distinct argument sets and the turn ended with nothing written.
REPEAT_BLOCK_AFTER = 3
REPEAT_ECHO = 1500
# Blocked repeats in a row before the turn stops trying. The cell that started this one spent 26 of
# its 29 shell calls on refused repeats and never reached a file: once the model has been told four
# times that a call is cached, the remaining steps cannot buy new information, so the turn ends
# early and spends its last round on the deliverable instead of counting down to the cap.
REPEAT_STOP_AFTER = 4
# Recovery bounds. Consecutive FAILED calls (any arguments): a warn once the
# model has burned several calls without one success, a hard stop past that.
# A test run that fails then an edit that succeeds resets the counter, so a
# genuine fix loop never trips it; a wall of failing variants does.
FAIL_WARN_AFTER = 6
FAIL_STOP_AFTER = 12
# The deliverable phase gets a few rounds, not one: writing the file is step one, and on a task like
# the Scheme evaluator the model then needs to run it and fix what the run shows. Bounded, because
# an unbounded "one more chance" is how a turn becomes two turns.
SALVAGE_ROUNDS = 3
SALVAGE_TOOLS = ("write_file", "edit_file", "run_shell")
# The uncapped retry rescues a round our own output ceiling severed. It is a
# bound, not a licence: at most MAX_UNCAPPED_RETRIES extra rounds per turn, and
# never on a turn's final step or inside the deadline's last minute, so a model
# that hits the cap every step pays a bounded surcharge, not a doubling.
MAX_UNCAPPED_RETRIES = 4
_REPEAT_REPLY = (
    "BLOCKED: {tool} has already run with exactly these arguments {n} times this turn, and it "
    "will not run again. Its result was:\n\n{prev}\n\nThat answer has not changed. Do something "
    "different: change the arguments, or write down what you have and use it.{advice}")

# This reminder rides on the blocked result rather than only on the guidance block, because the
# guidance block fires once and is then suppressed as a duplicate three steps before the cap.
# The cell that started this one was told once and spent 26 more calls not writing the file.
#
# It names no file. This loop used to guess the deliverable by reading filenames out of the task
# text, and the guess is not sound: `read alpha.py` quoted as a session title, `parser.py throws a
# KeyError` as a bug report, and `write alpha.py` as an order are the same regex match, separated
# only by what the sentence means. A wrong guess in one direction spends a turn demanding a file
# nobody asked for; in the other it drops the guarantee without a sound, which is what a stray
# apostrophe used to do. So this states one fact the harness can actually observe and leaves the
# rest to the agent.
_NOTHING_WRITTEN_REPLY = ("\n\nNothing has been written or edited this turn. If your answer "
                          "contains a file the task asked for, write it with write_file now; "
                          "describing it in your final answer scores nothing. If this task needed "
                          "no files, ignore this.")

# What the turn has to go on is what the turn did, not what the prompt said. The regex that read
# deliverables out of the task text used to live here; `_NOTHING_WRITTEN_REPLY` above carries the
# reason it was removed.


def _turn_msg_index(session: str):
    """The row this turn's answer will be written at, or None.

    The epilogue appends a turn's steps after everything already stored
    (session_runtime.py:610-618) and the person's prompt is saved before the turn
    begins (session_runtime.py:766-769), so while a turn runs the number of stored
    rows *is* the index its first assistant row will land at. Read from the store
    rather than threaded down as an argument because one code path has to answer
    for both drivers, the in-process thread and the worker process, which do not
    share a record. None with no session -- a headless run, a sub-agent -- so the
    snapshot carries no link rather than a wrong one.
    """
    if not session:
        return None
    try:
        rec = store.get(session)
        if rec is None:
            # No record means nothing to anchor to. Returning 0 here would point the
            # undo point at the session's first message, which is a confident wrong
            # answer -- and the renderer cannot tell it apart from a real index 0.
            return None
        return len(rec.get("messages") or [])
    except Exception:  # noqa: BLE001 - a lost link must never cost the snapshot
        return None


def _auto_snapshot(project: str, tool: str, session: str = "") -> str:
    """Snapshot the project once, before the first edit of a turn.

    The README promises the agent takes a snapshot before risky edits. Asking it
    to in the tool description is not the same thing: across two real sessions the
    model never once called `snapshot`, so the undo timeline was empty at exactly
    the moment it would have been needed. Once per turn keeps it cheap, and a
    failure here must never cost the edit.

    The message index rides along as snapshot metadata so the transcript can show
    which reply the undo belongs to; it is written beside the snapshot, never into
    the row, so the transcript sent to the model and the markdown export are
    unchanged.
    """
    try:
        # Snapshot where the edits actually land. Passing the raw `project` meant a
        # session with no project got `ERROR:  is not a directory` back from
        # `extras.snapshot` on every turn, so the promise in the docstring above never
        # held for exactly the sessions that most needed an undo.
        out = extras.snapshot(str(config.work_root(project, session)),
                              f"auto: before {tool}", session=session,
                              message=_turn_msg_index(session))
    except Exception as exc:  # noqa: BLE001
        return f"could not take an automatic snapshot ({exc}); edits are not undoable"
    audit.record("auto_snapshot", session=session, tool=tool, backend="snapshot",
                 status="ok" if not str(out).startswith("ERROR") else "error",
                 detail=str(out)[:200])
    return f"snapshot taken before the first edit: {str(out)[:120]}"


def tools_for(readonly: bool = False, depth: int = 0, ref: str | None = None) -> list[dict]:
    rows = list(TOOLS)
    disabled = set(config.prefs().get("disabledTools") or [])
    if disabled:
        rows = [t for t in rows if t["function"]["name"] not in disabled]
    if readonly:
        rows = [t for t in rows if t["function"]["name"] not in READONLY_BLOCKED]
    if depth >= config.SUBAGENT_MAX_DEPTH:
        rows = [t for t in rows if t["function"]["name"] != SUBTASK]
    # A sub-agent's output goes to its parent, never to the person: a question
    # asked from down there would end a turn nobody is watching and strand it.
    # It reports the uncertainty in its summary and the parent decides.
    if depth > 0:
        rows = [t for t in rows if t["function"]["name"] != ASK]

    # The MCP helper tools only earn their schemas when an MCP server is
    # configured: with none in mcp.json they are four dead ends that cost
    # tokens and invite calls that can only fail. Presence is the gate; a
    # configured-but-stopped server still gets them, because listing and
    # searching are how the model learns what it could start.
    try:
        if not mcp_registry.load()["servers"]:
            rows = [t for t in rows
                    if t["function"]["name"] not in MCP_HELPER_NAMES]
    except Exception:  # noqa: BLE001
        pass

    # The memory tools follow the memory mode, because they are the same
    # feature: a store the agent can read is only offered when the store is
    # allowed to speak. With the mode off the two schemas are not merely
    # useless, they describe a capability that is switched off.
    #
    # `memory_recall` has a second gate. In `explicit` mode the startup block
    # carries every approved note and retrieval is refused by design, so the
    # tool could only ever answer "retrieval is not enabled"; a dead end with
    # a schema attached, which is the thing the MCP helpers are hidden to
    # avoid. Offer it only where retrieval works.
    try:
        if not memory_modes.is_on():
            rows = [t for t in rows if t["function"]["name"] not in MEMORY_TOOL_NAMES]
        elif not memory_modes.retrieval_on():
            rows = [t for t in rows if t["function"]["name"] != MEMORY_RECALL]
    except Exception:  # noqa: BLE001
        pass

    # The archive reader follows its own switch, off by default. Same rule as
    # the MCP helpers: a schema for a capability that is switched off is a
    # dead end that costs tokens and invites calls that can only fail.
    try:
        if not config.archive_tool():
            rows = [t for t in rows if t["function"]["name"] != ARCHIVE_TOOL]
    except Exception:  # noqa: BLE001
        pass

    # Extra capabilities are *appended*, never baked into the base list:
    # plugin tools only from enabled plugins, MCP schemas only when activated or
    # pinned (unless the user turned on direct mode). Failures here must never
    # break an ordinary turn.
    try:
        rows.extend(plugin_manager.collect_tools(readonly=readonly))
    except Exception:  # noqa: BLE001
        pass
    # The direct MCP schemas are appended below every filter above, so the
    # read-only decision has to be made here rather than assumed: a pinned tool
    # of an enabled server would otherwise be handed to a sub-agent that has been
    # told it cannot change anything, and `call_tool` would launch the process.
    # The two read-only helpers stay, which is why the block is filtered and not
    # skipped.
    if not readonly:
        try:
            rows.extend(mcp_registry.schemas_for_prompt())
        except Exception:  # noqa: BLE001
            pass
    # Language-server schemas ride the same rule as the MCP ones: appended, never
    # baked in, and absent entirely unless the switch is on and a server is named
    # (`backend/lsp/tools.py`). That is what keeps the published per-profile
    # figures true for the install that has no language server, which is every
    # install until someone adds one.
    for appended in (lsp_mod.tools, schedule_tools, session_search):
        rows.extend(appended.extra_schemas(readonly))
    # The program tool is gated on the model as well as the switch: a family that
    # cannot compile a program should not pay a schema for one.
    rows.extend(ptc.extra_schemas(readonly, ref))
    return rows


def _size(msg: dict) -> int:
    try:
        return len(json.dumps(msg, ensure_ascii=False))
    except Exception:
        return len(str(msg))


def _pinned(messages: list[dict]) -> list[dict]:
    """The leading prefix that must survive elision: standing prompt, task, summaries.

    Pinning only ``messages[0]`` is what lost a sub-agent its instructions. For a
    sub-agent [0] is the system prompt and [1] is the task, so elision kept the
    persona and dropped the question; the report that came back said in terms
    that it no longer knew what it had been asked. A compaction summary lands in
    the same prefix and is kept for the same reason: it is the only surviving
    record of the work the elision just removed, and the layout that results from
    a fold is ``[standing rows, first user row, summary rows, tail]``, so the
    pin has to reach past the first user row to hold the summary. An ordinary
    post-task system row is still a tail member; only fold notes are pinned.
    """
    out: list = []
    seen_user = False
    i = 0
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "user" and not seen_user:
            out.append(m)
            seen_user = True
        elif role == "system" and (not seen_user
                                   or str(m.get("content") or "").startswith(
                                       prompts.SUMMARISED)):
            out.append(m)
        else:
            break
    return out


def windowed(messages: list[dict], budget: int) -> list[dict]:
    if not messages:
        return messages
    if sum(_size(m) for m in messages) <= budget:
        return messages
    pin = _pinned(messages)
    rest = messages[len(pin):]
    room = budget - sum(_size(m) for m in pin)
    kept, total = [], 0
    for m in reversed(rest):
        sz = _size(m)
        if kept and total + sz > room:
            break
        kept.append(m)
        total += sz
    kept.reverse()
    # A tool result whose call was elided has nothing to answer, and most
    # providers reject the request outright.
    while kept and kept[0].get("role") == "tool":
        kept.pop(0)
    if len(pin) + len(kept) >= len(messages):
        return messages
    return pin + [{"role": "system", "content": prompts.ELIDED}] + kept


def context_budget(ref: str | None = None, rec: dict | None = None) -> int:
    """Characters of transcript to send, derived from the model's real window.

    One flat number is wrong in both directions: 120k characters is about 3% of a
    1M-token window and four times an 8k one. Where the window is known the cap
    follows it, so a large model stops re-reading files the cap had thrown away
    and a small one is never sent a transcript it cannot hold. A per-model
    ``context_budget`` set for the model overrides both.
    """
    try:
        override = int((model_settings.profile_for(ref) or {}).get("context_budget") or 0)
    except Exception:  # noqa: BLE001
        override = 0
    if override > 0:
        return override
    window = 0
    if rec:
        window = int(((rec.get("usage") or {}).get("context") or {}).get("window") or 0)
    if not window and ref:
        try:
            window = int((config.resolve_model(ref) or {}).get("contextWindow") or 0)
        except Exception:  # noqa: BLE001
            window = 0
    if window <= 0:
        # The ceiling bounds the guess, where there is no window to derive from.
        return min(config.AGENT_CONTEXT_BUDGET, config.CONTEXT_BUDGET_MAX)
    # Derived from the same trigger as compaction, so the cap and the summariser
    # agree about how much of the window is ours to fill. A known window IS the
    # bound: clamping its fill target to a fixed character ceiling broke that
    # agreement - a 1M window targets 967k tokens and a 2M-character ceiling cut
    # the wire to 500k, so the fold fired at half the window the meter advertised.
    chars = config.context_fill_target(window) * token_mod.CHARS_PER_TOKEN
    return max(config.CONTEXT_BUDGET_MIN, chars)


def parse_args(raw: str) -> dict:
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except json.JSONDecodeError:
        return {}


# A call whose arguments never finished streaming. The usual victim is a large write_file:
# the round reaches the output cap in the middle of the document, and parse_args turns the
# half-JSON into {} - so the harness runs a write with no path and no content, the transcript
# says it ran, and the model goes on believing the file exists. The cells ended as
# "attack.py does not exist" with 45,000 output tokens behind them. Say plainly that nothing
# happened, and make the note start with ERROR: so the repeat guard never treats it as a
# result worth caching.
SEVERED = ("ERROR: this call was cut off by the output limit while its arguments were still "
           "streaming, so it did NOT run and nothing was written. Break the write into pieces "
           "that fit one round: write_file the first part, then extend the file with edit_file.")


def _drain(stream, got: list, why: list, state: dict):
    """Consume one model round: yield what the interface needs, record what the loop needs.

    `state` collects the tool calls, the finish reason and the round's tokens, so a caller can
    decide whether the round was usable without the event stream leaking back out.
    """
    for ev in stream:
        kind = ev["type"]
        if kind == "text":
            got.append(ev["delta"])
            yield {"type": "text", "delta": ev["delta"]}
        elif kind == "reason":
            why.append(ev["delta"])
            yield {"type": "reason", "delta": ev["delta"]}
        elif kind == "tool_calls":
            state["calls"] = ev["calls"]
        elif kind == "thinking_blocks":
            # Anthropic's signed thinking blocks, captured verbatim. They are
            # replayed on the tool-use continuation row: the API requires the
            # signed block back before the tool_use it precedes.
            state["thinking_blocks"] = ev.get("blocks") or []
        elif kind == "usage":
            u = ev.get("usage") or {}
            state["tokens"] = int(state.get("tokens") or 0) + int(u.get("input") or 0) \
                + int(u.get("output") or 0)
            yield {"type": "usage", "usage": u}
        elif kind == "done":
            state["finish"] = ev.get("finish") or state.get("finish") or ""


def _code_blocks(text: str) -> list[str]:
    """Every fenced block in a reply, in order. The salvage extraction refuses
    to guess when block and file counts disagree, and this is the census."""
    return [m.group(1).strip()
            for m in re.finditer(r"```[ \t]*[\w+#.-]*\n(.*?)```", text or "", re.S)]


def _call_identity(args: dict) -> str:
    """The call's identity: a full canonical hash, never a truncation.

    Two argument sets that agree in their first 400 characters and differ in
    the tail are different calls - a fixture that takes long paths, a prompt
    that ends with a counter - and the old truncated key merged them, so a
    genuine new call was refused as a repeat. Hashing the canonical form keeps
    distinct calls distinct whatever their length.
    """
    return hashlib.sha256(
        json.dumps(args, sort_keys=True, ensure_ascii=False).encode("utf-8", "replace")
    ).hexdigest()[:24]


# Documentation does not need a run to prove anything: a turn whose only
# writes are prose files gets no verify phase and no forced salvage round,
# because "run it" means nothing for a paragraph. Everything else does.
_DOC_SUFFIXES = (".md", ".markdown", ".rst", ".txt", ".adoc", ".cff")

# A check is relevant when its command names one of this turn's artifacts or
# is a checker invocation the harness can recognize: `pwd`, `ls` and an
# unrelated probe answer nothing about a file the turn just changed.
_CHECKER_WORDS = ("pytest", "cargo build", "cargo test", "cargo check",
                  "make ", "ninja", "npm ", "npx ", "yarn ", "pnpm ",
                  "gradle", "mvn", "go test", "tox ", "ruff check",
                  "mypy", "tsc ", "php -l", "rubocop", "eslint")


def _artifact_basenames(artifacts) -> set:
    return {str(a).replace("\\", "/").rsplit("/", 1)[-1].lower()
            for a in (artifacts or []) if str(a or "").strip()}


def _doc_only(name: str) -> bool:
    return str(name or "").lower().endswith(_DOC_SUFFIXES)


def _relevant_check(command: str, artifacts) -> tuple[bool, list]:
    """(relevant, exercised) for one run against this turn's written set."""
    cmd = str(command or "").lower()
    base = {b for b in _artifact_basenames(artifacts) if b and b in cmd}
    if base:
        return True, sorted(base)
    if any(w in cmd for w in _CHECKER_WORDS):
        return True, []     # a checker run exercises the tree, not one name
    return False, []


def _severed(calls: list, required: dict | None = None) -> set:
    """ids of calls that must not run: malformed JSON, or empty arguments a
    tool's schema cannot work with.

    A arguments string that never arrived ("" or "{}") used to be skipped, so a
    dispatch ran the call with an empty dict — the write_file-with-no-path
    failure mode. A call is severed when its JSON cannot parse, or when it
    carries no arguments for a tool whose schema requires some. A tool with no
    required parameters (mcp_list_servers) keeps accepting empty arguments, and
    an unknown name fails closed.
    """
    bad = set()
    for c in calls or []:
        name = str(c.get("name") or "")
        raw = str(c.get("arguments") or "").strip()
        if raw and raw != "{}":
            try:
                json.loads(raw)
                continue
            except Exception:
                bad.add(c.get("id"))
                continue
        # Empty or bare-object arguments: severed unless the tool needs none.
        needs = (required or {}).get(name)
        if needs is None or needs:
            bad.add(c.get("id"))
    return bad


def _chars(msgs: list[dict]) -> int:
    """What a stored transcript costs once it is expanded for the model.

    A stored row carries its tool results and its reasoning alongside the text,
    and both are replayed next turn. Counting only ``content`` measured about a
    twentieth of the real size (on one session, 13,784 characters counted
    against 307,088 actually sent), so compaction never fired and the window cap
    silently elided the work instead of summarising it.
    """
    total = 0
    for m in msgs or []:
        if not isinstance(m, dict):
            total += len(str(m))
            continue
        total += len(m.get("content") or "") + len(m.get("reason") or "")
        for t in m.get("tools") or []:
            if not isinstance(t, dict):
                continue
            total += len(str(t.get("result") or "")) + _size(t.get("args") or {})
    return total


def stored_tokens(msgs: list[dict]) -> int:
    """What the stored transcript itself would cost on the next request.

    Measured in the wire shape, because that is the shape that gets sent: a
    stored row replays its tool results and its reasoning alongside its text.
    """
    return token_mod.estimate_messages_tokens(transcript_messages(msgs, reasoning=False))


def should_compact(rec: dict) -> bool:
    msgs = rec.get("messages") or []
    if len(msgs) <= config.COMPACT_TAIL_MIN_MESSAGES + 1:
        return False
    ctx = (rec.get("usage") or {}).get("context") or {}
    window, billed = ctx.get("window") or 0, ctx.get("tokens") or 0
    if window:
        # Two measures, and the trigger has to answer to the larger. `billed` is
        # the prompt of the last call the provider actually made: it knows about
        # the tool schemas and the standing prompt, which the transcript alone
        # does not. `stored` is what this record would cost if it were sent as it
        # stands: it is the only number that knows about work a *mid-turn*
        # compaction folded away, because that compaction shrinks the request on
        # purpose and leaves the stored record untouched. Reading only the billed
        # figure is how a session carrying 640,000 tokens of transcript sat at 11%
        # on the meter with this check asleep for sixteen turns.
        #
        # The two measures do not share a target. `billed` keeps the plain fill
        # target: it describes the request the provider will actually make, and
        # if that is over budget the fold cannot wait. `stored` gets headroom
        # (config.STORE_COMPACT_FACTOR): the store is what elision serves from,
        # and a store over the target means stubs in the wire, not an
        # over-budget request. Folding the store at the plain target summarised
        # records whose wire was fine — every fold is a model call that replaces
        # verbatim rows with a note, so a trigger that fires on a healthy wire
        # is a trigger that destroys work for nothing.
        target = config.context_fill_target(window)
        return (billed > target
                or stored_tokens(msgs) > target * config.STORE_COMPACT_FACTOR)
    # No window known: compact once the transcript exceeds what we are willing to
    # send, with the same headroom as the stored measure above — elision serves
    # the wire from this record, so being over the budget means stubs, not an
    # over-budget request.
    return _chars(msgs) > context_budget(rec.get("model"), rec) * config.STORE_COMPACT_FACTOR


def _msg_tokens(m: dict) -> int:
    """Token cost of one message, in either the stored or the wire shape."""
    if not isinstance(m, dict):
        return token_mod.estimate_tokens(str(m))
    total = token_mod.estimate_tokens(m.get("content") or "")
    total += token_mod.estimate_tokens(m.get("reason") or "")
    # The wire shape keeps reasoning under its own key; counting only `reason`
    # left a thinking model's replayed chain of thought out of the tail budget.
    total += token_mod.estimate_tokens(m.get("reasoning_content") or "")
    for t in m.get("tools") or []:
        if isinstance(t, dict):
            total += token_mod.estimate_tokens(str(t.get("result") or ""))
    for c in m.get("tool_calls") or []:
        fn = (c or {}).get("function") or {}
        total += token_mod.estimate_tokens(str(fn.get("arguments") or ""))
    return total


def _tail_budget(trigger_tokens: int, target_tokens: int = 0) -> int:
    """Tokens of recent transcript to keep verbatim through a compaction.

    A share of the region being folded, under an absolute ceiling — and, when
    the fill target is known, under a share of that too. The share is the rule
    and the ceiling only a backstop: an 8,000-token ceiling bound for every
    window over 20k tokens and collapsed a 967,000-token transcript to a
    summary plus 8k rows.

    The target share is the bound that was missing. A tail bounded only by the
    region kept 200,000 tokens on a 200k window — the ceiling bound for every
    region over 500k tokens — so the fold's own output re-filled the window it
    emptied, the meter stayed pinned, and the trigger fired again next turn.
    Bounded by both, a small record still folds (the region share governs) and
    a large one leaves the window actually relieved (the target share governs).
    """
    cap = config.COMPACT_TAIL_TOKENS
    if trigger_tokens > 0:
        cap = min(cap, int(trigger_tokens * config.COMPACT_TAIL_SHARE))
    if target_tokens > 0:
        cap = min(cap, int(target_tokens * config.COMPACT_TAIL_SHARE))
    return max(500, cap)


def _carries_reason(m: dict) -> bool:
    """Whether a row carries real reasoning, under either key the two shapes use.

    Stored rows keep it under ``reason``, live wire rows under
    ``reasoning_content``. The elided marker does not count: it is what the
    replay cleaner leaves where a junk block stood, and planting it on purpose
    would hand the imitation loop the exact sample it feeds on.
    """
    for key in ("reason", "reasoning_content"):
        v = m.get(key)
        if isinstance(v, str) and v.strip() and v.strip() != REASON_ELIDED:
            return True
    return False


def _tail_split(rest: list[dict], budget: int | None = None,
                keep_reason: bool = False) -> tuple[list[dict], list[dict]]:
    """Split into (to_summarise, to_keep) by token budget, not message count.

    A fixed count is six huge tool results on one turn and six one-line answers on
    the next: the first overflows the summariser's input and the second discards
    recent work that was cheap to keep. A token budget treats both alike, with a
    message floor so a tail of one enormous result still keeps its neighbours and
    a ceiling so a tail of hundreds of tiny ones cannot eat the summary.

    With ``keep_reason`` the tail is walked back until it contains the most recent
    real reasoning block. A thinking model that sees no reasoning anywhere reads
    the transcript as a fresh conversation and narrates the absence, and a tail
    that is only the newest user message shows it exactly that. The walk never
    reaches index 0, so the fold side always keeps at least one row and
    compaction cannot be starved; the extra cost is bounded by one row's tokens.
    """
    if not rest:
        return [], []
    floor = max(1, min(config.COMPACT_TAIL_MIN_MESSAGES, len(rest)))
    ceiling = max(floor, min(config.COMPACT_TAIL_MAX_MESSAGES, len(rest)))
    budget = config.COMPACT_TAIL_TOKENS if budget is None else max(1, int(budget))
    keep, total = 0, 0
    for i in range(len(rest) - 1, -1, -1):
        cost = _msg_tokens(rest[i])
        if keep >= floor and total + cost > budget:
            break
        keep += 1
        total += cost
        if keep >= ceiling:
            break
    keep = max(keep, floor)
    split = len(rest) - keep
    # A tail may not open on an orphaned tool result: it has no call to answer.
    # Step back to include the assistant message that made the call rather than
    # dropping results; on a tool-heavy transcript dropping them walks the split
    # to the end and empties the tail, which loses more than it saves.
    while 0 < split < len(rest) and rest[split].get("role") == "tool":
        split -= 1
    if split < len(rest) and rest[split].get("role") == "tool":
        return [], list(rest)      # no owning call anywhere: nothing safe to fold
    if keep_reason:
        # Extending backwards only adds rows before the tail, so the tail still
        # opens on a non-tool row and no result is orphaned by the walk.
        for i in range(split - 1, 0, -1):
            if rest[i].get("role") == "assistant" and _carries_reason(rest[i]):
                split = i
                break
    return rest[:split], rest[split:]


_PRUNED = "[older output cleared to save context; the summary below records what it showed]"


def _prune_old_output(old: list[dict]) -> int:
    """Clear bulky tool output from rows that are about to be summarised anyway.

    A cheap pre-pass, and often the whole job: if dropping the bodies of old
    results brings the transcript back under budget there is no need to pay a
    model to summarise them. What is kept is the head of each result, which is
    where the answer usually is, plus the fact that there was more.
    """
    reclaimed = 0
    keep_chars = config.COMPACT_PRUNE_KEEP_CHARS
    for m in old:
        if not isinstance(m, dict):
            continue
        # Wire shape: the result is its own message.
        if m.get("role") == "tool":
            body = str(m.get("content") or "")
            if len(body) > config.COMPACT_PRUNE_MIN_CHARS:
                m["content"] = body[:keep_chars] + _PRUNED
                reclaimed += len(body) - keep_chars
            continue
        # Stored shape: results hang off the assistant row that made the calls.
        for t in m.get("tools") or []:
            if not isinstance(t, dict):
                continue
            body = str(t.get("result") or "")
            if len(body) > config.COMPACT_PRUNE_MIN_CHARS:
                t["result"] = body[:keep_chars] + _PRUNED
                reclaimed += len(body) - keep_chars
    return reclaimed


_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\.{0,2}/)[^\s`'\")\]}<>:,]+")


def _fallback_summary(digest: str, error: str = "") -> str:
    """A deterministic handover note for when the summariser is unavailable.

    Returning nothing here is what made a failed summary call silent and total:
    the transcript stayed full, the window cap then elided it, and the agent lost
    the work with no record of why. Paths, commands and failures are facts that
    can be extracted without a model, and they are the part worth keeping.
    """
    paths = sorted(set(_PATH_RE.findall(digest or "")))[:40]
    lines = ["[automatic digest; the summariser was unavailable"
             + (f": {error[:120]}" if error else "") + "]"]
    if paths:
        lines.append("Files and paths touched: " + ", ".join(paths))
    failed = [ln.strip() for ln in (digest or "").splitlines() if "FAILED" in ln][:20]
    if failed:
        lines.append("Calls that failed:")
        lines.extend("  " + f[:200] for f in failed)
    tools = collections.Counter(
        m.group(1) for m in re.finditer(r"tool (\w+)", digest or ""))
    if tools:
        lines.append("Tool calls: " + ", ".join(f"{k} x{v}" for k, v in
                                                tools.most_common(12)))
    tail = (digest or "")[-config.COMPACT_PRUNE_MIN_CHARS:]
    lines.append("Most recent activity:\n" + tail)
    return "\n".join(lines)[:8000]


def _summarise(transcript: str, ref: str | None = None,
               sref: str | None = None) -> tuple[str, str]:
    """Ask a model for the handover note. Returns (summary, error).

    The model is the summariser nominated in Settings > General, else the
    session's own, else — only when that model is gone — the nominated fallback.
    The fallback is a replacement for a missing model, not a cheap summariser.
    The env-only override that once lived here was removed and stays removed: a
    summary written by a model nobody could see was reported as the session's
    own work. What replaced it is visible twice — the Settings control, and the
    author named in every notice that reports a summary. A fold on a large
    thinking model is minutes of latency, the one call a person waits on with
    nothing else happening, so the call asks the model not to think and caps
    what it may write back. The transcript is capped so this call cannot itself
    overflow the window it is trying to relieve.
    """
    # The digest is oldest-first, so a leading slice keeps the oldest rows and
    # drops the newest — the ones just before the kept tail, usually the most
    # valuable context in the region. Keep the tail of the region instead.
    capped = transcript[-config.SUMMARY_INPUT_MAX_CHARS:]
    # One shared resolution with the notice that reports the note: summariser
    # setting, then the session's own model — which resolve_model lands on the
    # nominated fallback for when it is gone — then the session's own ref raw,
    # so the engine names the model it could not find. A caller that resolved
    # already (the part fold does, once for every part) passes `sref` so all of
    # a fold's calls name the same model even if the setting changes mid-fold.
    sref = sref or config.summariser_ref(ref) or ref
    # A handover note is a compression of text that is already distilled, not a
    # reasoning task, and this is the one call whose latency a person waits on
    # with nothing else happening. A model that thinks by default is the only
    # kind this helps: `supports_off` is False for a model measured to have no
    # off switch, and asking it anyway would be a claim the endpoint may reject.
    effort = "none" if thinking.supports_off(sref) else None
    try:
        try:
            res = _summarise_call(capped, sref, effort)
        except engine.EngineError as e:
            if not (effort and e.status == 400):
                raise
            # A provider that rejects the off switch — an o1-class model never
            # probed for values — gets one retry at its own default: the note is
            # worth one slow call more than a fold that silently degrades to the
            # deterministic digest.
            res = _summarise_call(capped, sref, None)
    except Exception as e:  # noqa: BLE001
        return _fallback_summary(capped, str(e)), str(e)
    summary = (res.get("content") or "").strip()
    if not summary:
        return _fallback_summary(capped, "the summariser returned nothing"), "empty summary"
    return summary, ""


def _summarise_call(text: str, ref: str | None, effort: str | None) -> dict:
    """One summariser request, with the bounds every caller of `_summarise` shares.

    The token cap and the short timeout are what keep a fold from holding a turn
    hostage: a note that runs to the model's full output ceiling is a note nobody
    asked for, and a provider that cannot answer inside SUMMARY_TIMEOUT is not
    going to answer at all — failing into the deterministic digest beats waiting
    out the turn's own read timeout.
    """
    return engine.chat([
        {"role": "system", "content": prompts.COMPACT},
        {"role": "user", "content": text},
    ], ref=ref, reasoning_effort=effort, max_tokens=config.SUMMARY_MAX_TOKENS,
       timeout=config.SUMMARY_TIMEOUT)


# A digest wider than one summariser call is folded in parts, each part
# summarised and the part notes merged into the one note. Past this many parts
# the oldest are dropped, the same newest-kept rule the single slice had; the
# bound keeps a pathological region from turning one fold into dozens of calls.
_SUMMARY_PARTS_MAX = 8


def _chunk_digest(transcript: str, cap: int) -> list[str]:
    """Split a digest into parts of at most `cap` chars, at row boundaries.

    Rows are joined by a blank line, so the cut backs up to the nearest one
    when that keeps the part at least half full; a single row wider than that
    is cut anyway, which fragments one row's digest across two parts without
    dropping any of it.
    """
    if len(transcript) <= cap:
        return [transcript]
    parts, start, n = [], 0, len(transcript)
    while start < n:
        end, skip = min(start + cap, n), 0
        if end < n:
            cut = transcript.rfind("\n\n", start, end)
            if cut > start + cap // 2:
                end, skip = cut, 2
        parts.append(transcript[start:end])
        start = end + skip
    return parts


class _CompactionCancelled(RuntimeError):
    """Startup compaction aborted before paying a model call."""


def _summarise_region(digest: str, ref: str | None = None,
                      stop=None) -> tuple[str, str]:
    """Summarise a folded region: one call when it fits, in parts when not.

    A digest wider than one call used to be sliced to its newest end, and
    everything before the slice was silently absent from the note. Each part
    is summarised on its own and the part notes are then merged, so the whole
    region reaches the note. A part that fails contributes its deterministic
    fallback instead of its note, and the merge still runs if any part
    answered; when every part failed the fallbacks are returned as they are,
    since another model call would fail the same way.

    ``stop`` is a turn's cancellation event: a cancelled turn skips the fold
    instead of waiting out a summariser call nobody wants, and the record is
    left untouched rather than half-folded.
    """
    if stop is not None and stop.is_set():
        raise _CompactionCancelled("compaction cancelled")
    cap = config.SUMMARY_INPUT_MAX_CHARS
    parts = _chunk_digest(digest, cap)
    if len(parts) > _SUMMARY_PARTS_MAX:
        parts = parts[-_SUMMARY_PARTS_MAX:]
    # Resolved once for the whole fold: every part and the merge name the same
    # model, and the parts do not each re-read the settings files mid-flight.
    sref = config.summariser_ref(ref) or ref
    if len(parts) == 1:
        return _summarise(parts[0], ref, sref)
    # The parts are independent of each other; only the merge waits on all of
    # them. Sequentially, a region at the parts cap was nine model calls back
    # to back — minutes a person waits on with nothing else happening — for
    # what a small pool finishes in the time of one part plus the merge.
    notes: list[str] = [""] * len(parts)
    errors: list[str] = [""] * len(parts)
    workers = min(4, len(parts))
    if workers <= 1:
        for i, part in enumerate(parts):
            notes[i], errors[i] = _summarise(part, ref, sref)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_summarise, part, ref, sref) for part in parts]
            for i, fut in enumerate(futs):
                notes[i], errors[i] = fut.result()
    joined = "\n\n".join(notes)
    if all(errors):
        return joined, errors[0]
    summary, err = _summarise(joined, ref, sref)
    # The first part's error is not necessarily the first error: the parts run
    # concurrently, so whichever one failed first is the one to report.
    return summary, err or next((e for e in errors if e), "")


def _digest_row(m: dict) -> str:
    """One transcript row as the summariser should see it.

    Text alone is not the work. The paths read, the commands run and whether they
    failed are the part a handover note has to carry, and they live on the row's
    tool list rather than in its content.
    """
    role = m.get("role", "user")
    body = (m.get("content") or "").strip()
    lines = [f"{role}: {body[:2000]}"] if body else []
    for t in m.get("tools") or []:
        if not isinstance(t, dict):
            continue
        try:
            argtext = json.dumps(t.get("args") or {}, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            argtext = str(t.get("args") or "")
        flag = " FAILED" if t.get("is_error") else ""
        lines.append(f"  tool {t.get('name')}{flag} {argtext[:200]}")
    return "\n".join(lines) or f"{role}: (nothing recorded)"


def _is_summary(m: dict) -> bool:
    return prompts.SUMMARY_MARK in str(m.get("content") or "")


def _stored_pin(msgs: list[dict]) -> int:
    """How many leading stored rows must survive verbatim.

    The task itself, always. A summary written by an earlier compaction is not
    pinned: it falls into the region being summarised, so the next note refines it
    instead of stacking a second summary on top of the first.
    """
    n = 0
    for m in msgs:
        if m.get("role") == "user":
            n += 1
        else:
            break
    return n


def compact_history(rec: dict, ref: str | None = None, force: bool = False,
                    stop=None) -> dict | None:
    msgs = rec.get("messages") or []
    if not force and not should_compact(rec):
        return None
    pin = _stored_pin(msgs)
    rest = msgs[pin:]
    if len(rest) <= config.COMPACT_TAIL_MIN_MESSAGES:
        return None
    # The tail is a share of the region being folded, not of the trigger: a
    # share of the fill target kept 67k tokens on a 200k window whether the
    # record held 900k tokens or 9k, and on a small record the tail covered the
    # whole thing and the fold refused. The ceiling is the only absolute bound.
    # The fill target is passed as a second bound: a tail bounded only by the
    # region kept 200k tokens on a 200k window — the ceiling bound for every
    # region over 500k — so the fold's own output re-filled the window it
    # emptied, the meter stayed pinned, and the trigger fired again next turn.
    ctx = (rec.get("usage") or {}).get("context") or {}
    window = int(ctx.get("window") or 0)
    if window:
        target_tokens = config.context_fill_target(window)
    else:
        target_tokens = (context_budget(rec.get("model") or ref)
                         // token_mod.CHARS_PER_TOKEN)
    old, tail = _tail_split(rest, _tail_budget(_chars(rest) // 4, target_tokens),
                            keep_reason=model_reasons(ref))
    if not old:
        return None
    before = _chars(msgs)
    # Archived before the prune below touches them: the prune clears tool
    # output in place, and an archive taken after it would preserve the head
    # it kept and lose the body it dropped — the exact part the archive
    # exists to keep. Fails silently if it cannot write; the fold must go on.
    archived = archive.append_rows(rec.get("id") or "", old, why="fold")
    # A summary written by an earlier compaction sits at the head of `old`, so it
    # is digested along with everything else and the new note refines it rather
    # than stacking a second summary on top of the first.
    reclaimed = _prune_old_output(old)
    # The prune is often the whole job: clearing the bodies of old tool results
    # can bring the record back under budget on its own, and paying a model to
    # summarise what the prune already reclaimed is minutes of latency for
    # nothing. Fold only when the prune did not clear enough — or when the wire
    # itself is over the fill target, which a prune alone cannot relieve.
    pruned = list(msgs[:pin]) + old + tail
    billed = int(ctx.get("tokens") or 0)
    if (not force and reclaimed and billed <= target_tokens
            and stored_tokens(pruned) <= target_tokens * config.STORE_COMPACT_FACTOR):
        rec["messages"] = pruned
        return {"compacted": 0, "kept": len(tail), "chars_before": before,
                "chars_after": _chars(pruned), "pruned_chars": reclaimed,
                "archived": archived, "pruned_only": True, "error": ""}
    summary, err = _summarise_region("\n\n".join(_digest_row(m) for m in old), ref,
                                     stop=stop)
    rec["messages"] = (list(msgs[:pin])
                       + [{"role": "summary", "content": summary}] + tail)
    return {"compacted": len(old), "kept": len(tail), "chars_before": before,
            "chars_after": _chars(rec["messages"]), "pruned_chars": reclaimed,
            "archived": archived, "error": err}


def apply_stored_summary(rec: dict, summary: str, kept_tokens: int = 0,
                         newer_rows: int = 0) -> int:
    """Write a mid-turn compaction into the stored record. Returns tokens saved.

    A turn runs in a subprocess (:mod:`backend.turn_worker`) and the transcript is
    written by its parent, which rebuilds it from the turn's trace: every step,
    verbatim. So a compaction that happened *during* a turn reclaimed the wire
    request for the rest of that turn and was thrown away at the process boundary
    on the way to disk. Measured on the machine: three sessions, 8.5M and 33M
    tokens reported as "saved by compaction", and not one `summary` row in any of
    them, while their transcripts grew past 600,000 tokens.

    The summary arrives with the width of the tail it stands in for. The stored
    tail is then kept at least that wide *plus* everything the turn appended after
    the compaction, because both are suffixes of the same sequence: a narrower
    stored tail would fold away rows the summary never described. Wider costs a
    little context and loses nothing.

    A summary written by an earlier compaction sits in the region being folded, so
    this refines one handover note rather than stacking a second on top of it.
    """
    msgs = rec.get("messages") or []
    if not (summary or "").strip() or not msgs:
        return 0
    pin = _stored_pin(msgs)
    rest = msgs[pin:]
    if not rest:
        return 0
    # Rows this turn added after the compaction fired: the summary does not know
    # about them, so they are kept whatever their size.
    newer = max(0, min(int(newer_rows or 0), len(rest)))
    i = len(rest) - newer
    total = sum(_msg_tokens(m) for m in rest[i:])
    want = max(1, int(kept_tokens or 0))
    while i > 0 and total < want:
        i -= 1
        total += _msg_tokens(rest[i])
    if i <= 0:
        return 0                      # the tail already covers the whole record
    before = _chars(msgs)
    # Archived before the fold below drops them, verbatim and unpruned: this is
    # the mid-turn path, the one that used to lose everything at the process
    # boundary, so these rows are the ones the archive exists for.
    archive.append_rows(rec.get("id") or "", rest[:i], why="mid-turn fold")
    folded = list(msgs[:pin]) + [{"role": "summary", "content": summary}] + rest[i:]
    after = _chars(folded)
    if after >= before:
        return 0                      # nothing reclaimed: leave the record alone
    rec["messages"] = folded
    return max(0, (before - after) // token_mod.CHARS_PER_TOKEN)


def _digest_wire(m: dict) -> str:
    """One wire message as the summariser should see it.

    The wire shape differs from the stored one: an assistant row carries
    ``tool_calls`` and each result arrives as its own ``tool`` row. Summarising
    those as bare content would throw away the only record of what was done.
    """
    role = m.get("role", "user")
    body = m.get("content") or ""
    if isinstance(body, list):          # multimodal content parts
        # Checked before anything calls .strip() on it: a multimodal row reaching
        # the summariser used to raise here, which turned a fold into an error.
        body = " ".join(p.get("text") or "" for p in body if isinstance(p, dict)).strip()
    else:
        body = str(body).strip()
    lines = [f"{role}: {body[:1500]}"] if body else []
    for call in m.get("tool_calls") or []:
        fn = (call or {}).get("function") or {}
        lines.append(f"  call {fn.get('name')} {str(fn.get('arguments') or '')[:200]}")
    if role == "tool":
        lines.append(f"  result: {body[:400]}" if body else "  result: (empty)")
    return "\n".join(lines) or f"{role}: (nothing recorded)"


# A refusal that names the input ceiling is the most accurate budget statement
# available: it comes from the tokenizer that will actually bill the request, not
# from a character heuristic, and it accounts for the provider's own output reserve
# (one vendor reserves 16,384 of a million, another 33,000). Tacit used to throw it
# away and end the turn, so a session that had grown past the real ceiling could not
# be continued at all - the person was stuck, with the answer in the error message.
_INPUT_CAP_PATTERNS = (
    re.compile(r"input length should be \[\s*\d+\s*,\s*(\d+)\s*\]", re.I),
    re.compile(r"maximum context length is (\d+)", re.I),
    re.compile(r"prompt is too long[^\d]*(\d+)[^\d]*(\d+)\s*maximum", re.I),
    re.compile(r"context (?:window|length) (?:is|of) (\d+)", re.I),
)


def input_cap(err) -> int:
    """The input ceiling a 400 names, or 0 when it names none."""
    # EngineError carries the status as an attribute; RuntimeError.args holds only
    # the message, so reading args[1] silently skipped the 400-only guard.
    status = getattr(err, "status", None)
    text = str(err or "")
    if status is not None and status != 400:
        return 0
    if not re.search(r"length|context|too long|tokens", text, re.I):
        return 0
    for pat in _INPUT_CAP_PATTERNS:
        m = pat.search(text)
        if m:
            return int(m.groups()[-1])
    return 0


def wire_chars(messages: list[dict]) -> int:
    """Size of a live wire transcript, measured the same way it will be sent."""
    return sum(_size(m) for m in messages or [])


def compact_messages(messages: list[dict], ref: str | None = None,
                     budget_chars: int | None = None,
                     session: str = "") -> dict | None:
    """Compact a live transcript in place, keeping the pinned prefix and the tail.

    :func:`compact_history` does this between turns, on the stored record. Nothing
    did it *during* one, so a long turn grew until the window cap started silently
    eliding instead; losing information a summary would have kept. This is the
    same discipline applied mid-turn, and it mutates ``messages`` in place because
    the caller's loop holds that list.
    """
    pin = _pinned(messages)
    rest = messages[len(pin):]
    if len(rest) <= config.COMPACT_TAIL_MIN_MESSAGES:
        return None
    trigger = (int(budget_chars) // token_mod.CHARS_PER_TOKEN
               if budget_chars else config.COMPACT_TAIL_TOKENS)
    old, tail = _tail_split(rest, _tail_budget(trigger, trigger),
                            keep_reason=model_reasons(ref))
    if not old:
        return None
    before = wire_chars(messages)
    reclaimed = _prune_old_output(old)
    # Images go first, before anything is summarised: a pasted picture is the
    # largest thing the folded region holds and the only thing it would destroy.
    # Writing it out reclaims the bytes AND leaves a named path in the row, so the
    # handover note says where the diagram went instead of describing a ghost.
    offloaded, offload_paths, offload_error = offload_images(old, session)
    # The prune is often the whole job here too: if clearing the bodies of old
    # tool results brings the wire back under budget, no model call is needed.
    # The pruned rows are wire-only — the stored record keeps the full bodies
    # and the parent rebuilds the transcript from it — so nothing is lost that
    # the next turn would not have elided anyway.
    pruned = pin + old + tail
    if (reclaimed or offloaded) and budget_chars and wire_chars(pruned) <= int(budget_chars):
        messages[:] = pruned
        return {"compacted": 0, "kept": len(tail), "chars_before": before,
                "chars_after": wire_chars(pruned), "pruned_chars": reclaimed,
                "pruned_only": True, "offloaded": offloaded,
                "offload_paths": offload_paths, "offload_error": offload_error,
                "error": ""}
    summary, err = _summarise_region("\n\n".join(_digest_wire(m) for m in old), ref)
    messages[:] = (pin
                   + [{"role": "system",
                       "content": f"{prompts.SUMMARISED}\n{summary}"}]
                   + tail)
    return {"compacted": len(old), "kept": len(tail), "chars_before": before,
            "chars_after": wire_chars(messages), "pruned_chars": reclaimed,
            # The summary and the width of the tail it stands in for. The turn
            # runs in a subprocess and the transcript is written by its parent,
            # so without these two the reclamation dies with the worker: the
            # session kept every byte and `should_compact` went on reading a
            # prompt that this very compaction had shrunk. The parent keeps a
            # stored tail at least as wide as `kept_tokens`, never narrower.
            "summary": summary, "kept_tokens": sum(_msg_tokens(m) for m in tail),
            "offloaded": offloaded, "offload_paths": offload_paths,
            "offload_error": offload_error, "error": err}


def _clip_report(text: str, limit: int) -> str:
    """Trim a sub-agent report without losing its ending.

    A hard cut at the front-only limit threw away the conclusion, which is the
    part the parent acts on; the parent then re-read the files itself and paid
    for the work twice. Keeping head and tail preserves the opening findings and
    the summary, and says plainly how much went missing in between.
    """
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = limit - head - 120
    dropped = len(text) - head - max(0, tail)
    return (text[:head]
            + f"\n\n…[{dropped} characters of this report were dropped to stay inside the "
              f"{limit}-character delegation budget. Ask for a narrower question if the "
              "missing part matters.]\n\n"
            + (text[-tail:] if tail > 0 else ""))


def delegate_ref(explicit) -> str | None:
    """The model delegated work runs on: the setting first, then the caller's.

    The parent's ref is the fallback, not the rule: a session model at
    thinking=max is a poor default for fetch-and-grep work, and the setting
    exists precisely because that choice has to be reachable from the interface.
    An absent setting resolves back to the parent's ref, which is why delegated
    work still runs when nobody nominated a cheaper model.
    """
    return str(config.delegate_model() or "").strip() or str(explicit or "").strip() or None


def run_subagent(task: str, ctx: dict, out: dict, parent_call_id: str = ""):
    depth = int(ctx.get("depth") or 0)
    if depth >= config.SUBAGENT_MAX_DEPTH:
        out["result"] = "ERROR: sub-agents cannot delegate further"
        return
    # The calling turn's shared budget, when one is in play: a delegation
    # reserves a child slice here, and the nested run charged the shared pool
    # through its own `work`. The depth gate runs first, so a refusal
    # reserves nothing; the reservation is what a refusal must never spend.
    parent_work: budget_mod.WorkBudget | None = ctx.get("work")
    if parent_work is not None and not parent_work.reserve_children(1):
        out["result"] = ("ERROR: the turn's delegation budget is spent; run this "
                        "yourself with the tools you have, or finish and report")
        return
    if not (task or "").strip():
        out["result"] = "ERROR: prompt required"
        return

    # Delegated work runs on the delegation model when one is set, else the
    # session's. The parent's ref is the fallback, not the rule: a session model
    # at thinking=max is a poor default for fetch-and-grep work, and the choice
    # has to be reachable from the interface. The code used to read the parent
    # first and silently ignore the setting; the comment above is what it meant
    # to do, so the helper is the one place both callers share.
    ref = delegate_ref(ctx.get("ref"))
    messages = [
        {"role": "system", "content": prompts.system_prompt(ctx.get("project"), False,
                                                             subagent=True,
                                                             session=ctx.get("session") or "")},
        {"role": "user", "content": task},
    ]
    report: list[str] = []
    spent = 0
    child = (parent_work or budget_mod.WorkBudget()).child(
        model_calls=config.subagent_steps())
    for ev in run_turn(messages, project=ctx.get("project"), ref=ref,
                       max_steps=config.subagent_steps(), depth=depth + 1,
                       readonly=True, nested=True, session=ctx.get("session") or "",
                       stop=ctx.get("stop"), work=child):
        kind = ev.get("type")
        if kind == "text":
            report.append(ev["delta"])
            yield {**ev, "subagent": True, "parent_call_id": parent_call_id}
        elif kind == "reason":
            yield {**ev, "subagent": True, "parent_call_id": parent_call_id}
        elif kind == "usage":
            # The sub-agent's calls are billed too. Dropping these events made
            # the session's token total read low, and left the dashboard's
            # "saved by delegation" row permanently zero.
            u = ev.get("usage") or {}
            spent += int(u.get("input") or 0) + int(u.get("output") or 0)
            # This loop is the reporter, not the biller: the pool is charged
            # exactly once, by the nested run's own loop, whose `work` slice
            # shares this pool by reference.
            yield {**ev, "subagent": True, "delegated": spent, "parent_call_id": parent_call_id}
        elif kind in ("tool_start", "tool_end", "notify"):
            yield {**ev, "subagent": True, "parent_call_id": parent_call_id}

    text = "".join(report).strip() or "(the sub-agent returned no report)"
    result = _clip_report(text, config.SUBAGENT_RESULT_LIMIT)
    out["result"] = result
    out["delegated_tokens"] = spent
    # What the main window avoided: everything the sub-agent spent, less the
    # report that came back into it.
    out["saved_tokens"] = max(0, spent - token_mod.estimate_tokens(result))
    yield {"type": "notify", "level": "info", "subagent": True, "parent_call_id": parent_call_id,
           "message": "sub-agent complete"}


# ── live tool output ──────────────────────────────────────────────────────
# None of this changes what the model sees. The tool's return value is the same
# string it always was, clipped by TOOL_OUTPUT_LIMIT on the way into the
# transcript; what follows only decides when a *person* gets to read it.
PROGRESS_COALESCE_S = 0.25       # one event per tool at most this often...
PROGRESS_COALESCE_CHARS = 4096   # ...or one burst this big, whichever comes first
PROGRESS_MAX_CHUNK = 8192        # bound a single event, however loud the command
PROGRESS_HEARTBEAT_S = 1.0       # a silent run still has to look alive


def _stream_tool(fn, args: dict, name: str, out: dict, call_id: str):
    """Run one tool in a worker thread, yielding its output as it lands.

    Reached only for a tool whose signature declares `on_output` (today
    `run_shell` alone), so every other tool keeps the inline call in `call_tool`.

    The thread is not a refinement, it is the whole idea: output has to be read
    *while* the command runs, and a generator that stays empty until the command
    is finished is precisely the hang the card exists to disprove. The work runs
    under `copy_context().run` so the thread sees the same contextvars the inline
    call would; a tool must not behave differently because someone is watching.

    The events go to the bus and nowhere near the transcript. `trace.append`
    happens at step boundaries out of text/reason/tools, and the parent's loop
    forwards an unrecognised kind straight to the bus, so a viewer joining
    mid-command gets the tail from the replay while the model never sees any of
    it. Exceptions are re-raised here rather than mapped, so the caller's
    ToolError / TypeError / Exception handling stays one block, not two.
    """
    q: queue.Queue = queue.Queue()
    done: dict = {}

    def on_output(kind: str, text: str) -> None:
        # Called from the sandbox's reader threads. A full queue can never
        # happen, this queue is unbounded, but a callback that raised into a
        # reader would silently stop the stream, so it swallows.
        try:
            q.put((kind, text))
        except Exception:  # noqa: BLE001
            pass

    def work():
        try:
            done["result"] = str(fn(**args, on_output=on_output))
        except BaseException as exc:  # noqa: BLE001; mapped by the caller, as inline
            done["error"] = exc
        finally:
            q.put(None)

    t = threading.Thread(target=contextvars.copy_context().run, args=(work,),
                         daemon=True, name=f"tacit-tool-{name}")
    t.start()

    def event(now: float, chunk: str) -> dict:
        return {"type": "tool_progress", "id": call_id, "name": name, "chunk": chunk,
                "elapsed_s": round(now - started, 1), "chars": total[0]}

    started = time.time()
    total = [0]
    pending = ""
    last_flush = started
    last_beat = started

    while True:
        try:
            item = q.get(timeout=PROGRESS_COALESCE_S)
        except queue.Empty:
            item = ()  # nothing arrived; the timers below decide if that is news
        if item is None:
            break  # the tool is finished
        now = time.time()
        if item:
            pending += item[1]
            total[0] += len(item[1])
        # A burst goes out at once, piece by piece; a trickle waits for the
        # window, so a loop printing a line every 50ms costs four events a
        # second rather than twenty. Either way no event is ever larger than
        # PROGRESS_MAX_CHUNK -- including the last one of a loud command, which
        # is where an unbounded tail would otherwise land in one payload.
        while pending and (len(pending) >= PROGRESS_COALESCE_CHARS
                          or time.time() - last_flush >= PROGRESS_COALESCE_S):
            now = time.time()
            yield event(now, pending[:PROGRESS_MAX_CHUNK])
            pending = pending[PROGRESS_MAX_CHUNK:]
            last_flush = now
        if not pending and now - last_beat >= PROGRESS_HEARTBEAT_S:
            last_beat = now
            yield event(now, "")

    # Whatever arrived in the last fraction of a second still belongs to the run.
    # `tool_end` follows and the card replaces the tail with the real result, so
    # this is the last thing a viewer sees of the command itself.
    while pending:
        yield event(time.time(), pending[:PROGRESS_MAX_CHUNK])
        pending = pending[PROGRESS_MAX_CHUNK:]
    t.join()
    if "error" in done:
        raise done["error"]
    out["result"] = done.get("result", "ERROR: the tool produced no result")


def _file_sha(p: Path) -> str | None:
    import hashlib
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def _mutation_before(args: dict, ctx: dict) -> dict | None:
    """The before side of a file mutation's evidence, for run manifests.

    Only called when manifest recording is on, so an ordinary interactive turn
    pays nothing for it. The path resolves through the same guard the tool
    itself uses; a refused path produces no evidence, not a crash.
    """
    try:
        p = _safe(args.get("path"), ctx.get("project"), write=True,
                  session=ctx.get("session") or "")
    except ToolError:
        return None
    return {"path": _rel(p, ctx.get("project"), ctx.get("session") or ""),
            "before": _file_sha(p), "_target": p}


def call_tool(name: str, args: dict, ctx: dict, out: dict, call: dict | None = None):
    if ctx.get("readonly"):
        refusal = readonly_guard(name, args)
        if refusal:
            out["result"] = refusal
            return
    allowed = ctx.get("allowed_tools")
    if allowed is not None and name not in allowed:
        out["result"] = f"ERROR: '{name}' is not available to this caller"
        return
    # The archive reader is refused at the call, not merely hidden from the
    # schema: a model that remembers the name from an earlier turn can still
    # emit it, and a refusal it can read is the honest answer.
    if name == ARCHIVE_TOOL and not config.archive_tool():
        out["result"] = ("ERROR: 'session_archive' is off; enable it in Settings > Tools "
                         "(or set TACIT_ARCHIVE_TOOL=1)")
        return
    parent_call_id = call.get("id") if call else None
    if name == SUBTASK:
        yield from run_subagent(args.get("prompt", ""), ctx, out, parent_call_id=parent_call_id)
        return
    if name == "research":
        yield from run_research(args, ctx, out, parent_call_id=parent_call_id)
        return
    if name.startswith("mcp__"):
        entry = next((e for e in mcp_registry.all_tools() if e["fn_name"] == name), None)
        if entry is None:
            out["result"] = f"ERROR: unknown MCP tool '{name}'; it may have deactivated"
            return
        if not entry["enabled"]:
            # The person switched that server off. Hiding the schema is not the
            # whole guard: a model that remembers the name can still emit the
            # call, and `mcp_registry.call` would then start the process back up
            # through its lazy-launch path. Refuse it here, in the words the
            # person meant when they clicked the switch.
            out["result"] = (f"ERROR: MCP server '{entry['server_id']}' is switched "
                             f"off; its tools are not callable until it is enabled")
            return
        res = mcp_registry.call(entry["server_id"], entry["name"], args or {})
        out["result"] = res.get("result") if res.get("ok") else f"ERROR: {res.get('error')}"
        return
    # The language-server tools are dispatched here rather than through `EXECS`
    # because their schemas are appended at request time and are absent from the
    # registry: a name the model was never shown can still be emitted from memory,
    # and the honest answer is the refusal `tools.run` returns, not "unknown tool".
    if name in lsp_mod.tools.LSP_TOOL_NAMES:
        out["result"] = _clip(lsp_mod.tools.run(name, args or {}, ctx),
                              config.TOOL_OUTPUT_LIMIT, ctx=ctx, label=name)
        return
    # Scheduled tasks are dispatched the same way for the same reason: the schemas
    # are appended at request time, so a name emitted from memory still has to be
    # answered with the real refusal rather than "unknown tool".
    if name in schedule_tools.SCHEDULE_TOOL_NAMES:
        out["result"] = _clip(schedule_tools.run(name, args or {}, ctx),
                              config.TOOL_OUTPUT_LIMIT, ctx=ctx, label=name)
        return
    if name == session_search.TOOL_NAME:
        out["result"] = _clip(session_search.run(args or {}, ctx),
                              config.TOOL_OUTPUT_LIMIT, ctx=ctx, label=name)
        return
    # A program is run here rather than through `EXECS` because it is appended at
    # request time, and because its inner calls have to reach `call_tool` again -
    # through the same policy refusals, the same stop check and the same result
    # shape as if the model had made them one round at a time.
    if name == ptc.PROGRAM_TOOL:
        text, _log = ptc.run_program(str((args or {}).get("program") or ""), ctx)
        out["result"] = _clip(text, config.TOOL_OUTPUT_LIMIT, ctx=ctx, label=name)
        return
    fn = EXECS.get(name)
    if fn is None and name != "research":
        if ctx.get("readonly"):
            safe_plugins = {t["function"]["name"]
                            for t in plugin_manager.collect_tools(readonly=True)}
            if name not in safe_plugins:
                out["result"] = (f"ERROR: plugin tool '{name}' is not declared read-only "
                                 "and is unavailable to this caller")
                return
        plugin_result = plugin_manager.call_tool(name, args, ctx)
        if plugin_result is not None:
            out["result"] = str(plugin_result)
            return
        out["result"] = f"ERROR: unknown tool '{name}'"
        return
    params = inspect.signature(fn).parameters
    if "project" not in args and "project" in params:
        args = {**args, "project": ctx.get("project")}
    if "session" not in args and "session" in params:
        args = {**args, "session": ctx.get("session") or ""}
    if "stop" in params:
        args = {**args, "stop": ctx.get("stop")}
    if "meta" in params:
        # The structured side-channel IS the caller's own out dict: the tool
        # writes how it really went there, and the loop reads is_error from it
        # instead of parsing the text. It is injected here and nowhere else;
        # the schema never offers it, so no argument list can forge one.
        args = {**args, "meta": out}
    try:
        if "on_output" in params and parent_call_id:
            # A tool that can report while it runs, and a card to report to. With
            # no call id there is nothing to place the tail on, so the run stays
            # inline and no events are spent that nobody could attribute.
            # `on_output` is injected here and nowhere else: it is not in the tool
            # schema, so the model cannot pass one, and a `**kwargs` tool never
            # matches this test. The streaming call sits *inside* the try, because
            # a tool that fails while threaded has to produce the same `ERROR:`
            # string the model already knows rather than escape and end the turn:
            # GeneratorExit is a BaseException, so abandoning the tail still
            # unwinds straight past this block instead of waiting on the command.
            yield from _stream_tool(fn, args, name, out, str(parent_call_id))
        else:
            mutation = (_mutation_before(args, ctx)
                        if name in WRITE_TOOLS and config.manifest_mode() == "on"
                        else None)
            out["result"] = str(fn(**args))
            if mutation is not None:
                mutation["after"] = _file_sha(mutation.pop("_target"))
                out["mutation"] = mutation
    except ToolError as e:
        out["result"] = f"ERROR: {e}"
    except TypeError as e:
        out["result"] = f"ERROR: bad arguments for {name}: {e}"
    except Exception as e:
        out["result"] = f"ERROR: {e}"
    finally:
        # P2.4, the one reader at the boundary: facts a tool wrote through
        # its injected `meta` sit one level up on out; lift them under the
        # one key every consumer reads, so the loops, the cards and anything
        # else that cares see the same shape - and a tool that wrote no
        # facts keeps the text rule it always had.
        if "meta" in params:
            _tool_meta(name, out, str(out.get("result") or ""))


def _spool_dir(ctx: dict):
    session = str((ctx or {}).get("session") or "none")
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", session)[:64] or "none"
    return config.HOME / "spool" / safe


_SPOOL_KEEP = 20
_SPOOL_SEQ = [0]


def _spool(name: str, result: str, ctx: dict) -> str:
    """Write an oversized tool result to a managed file; return its readable path.

    The spool is per session and bounded: past `_SPOOL_KEEP` files the oldest
    are deleted, so a long session cannot grow an unbounded dump of tool output
    the model never asked to keep. Failure to spool degrades to the old clipped
    text only - a missing note is not a new error.

    The name carries a process counter as well as a second, because two oversized
    results can land in the same second (a parallel sub-agent batch does exactly
    that) and a collision would silently replace the file the other note names.
    """
    d = _spool_dir(ctx)
    try:
        d.mkdir(parents=True, exist_ok=True)
        _SPOOL_SEQ[0] += 1
        path = d / (f"{time.strftime('%H%M%S')}-{_SPOOL_SEQ[0]}-"
                    f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)[:40]}.txt")
        path.write_text(result, encoding="utf-8", errors="replace")
        rows = sorted(d.glob("*.txt"), key=lambda p: (p.stat().st_mtime, p.name))
        while len(rows) > _SPOOL_KEEP:
            rows.pop(0).unlink(missing_ok=True)
        rel = _rel(path, (ctx or {}).get("project"), (ctx or {}).get("session") or "")
        return rel
    except OSError:
        return ""


def _run_parallel(specs: list[tuple], ctx: dict, results: dict):
    """Run independent tool calls of one round concurrently, merging their streams.

    ``specs`` is a list of ``(call_id, name, args)``; each result lands in
    ``results`` keyed by call id, so the caller can still report them in the order
    the model asked for them. The caller only puts a call in ``specs`` when its
    policy says it is independent of its siblings (``_round_rung``, with the
    policy table at this file's end), so overlap is the whole point, never the
    mechanism the results rely on.

    Sub-agents are read-only and independent, so there is nothing to serialise
    beyond the order results are reported in. Running four of them one after
    another is four times the wall clock for the same tokens, and mapping a
    codebase is exactly the case where a model asks for several at once.
    """
    q: queue.Queue = queue.Queue()
    outs: dict = {}

    def worker(cid: str, name: str, args: dict):
        out: dict = {}
        outs[cid] = out
        # A stopped turn must not start new work. Stop is checked here as well as
        # in the serial loop, because a worker starts out of the planning order
        # and would otherwise launch after the turn it belonged to died.
        stop = (ctx or {}).get("stop")
        if stop is not None and stop.is_set():
            out["result"] = "cancelled before the call started (the turn was stopped)"
            q.put(("end", cid))
            return
        # Timed here, not by the caller: a delegation runs concurrently, so by the
        # time the main loop picks the result up the wall clock has moved on and the
        # only honest number is the one the worker saw. A sub-agent sweep is the
        # slowest thing a turn can do and must not render as 0ms.
        _t0 = time.monotonic()
        try:
            # Create a mock call object with the ID so sub-agent events get parent_call_id
            mock_call = {"id": cid}
            for p in call_tool(name, args, ctx, out, mock_call):
                q.put(("ev", p))
        except Exception as exc:  # noqa: BLE001
            out["result"] = f"ERROR: {exc}"
        finally:
            out["elapsed_ms"] = int(round((time.monotonic() - _t0) * 1000))
            q.put(("end", cid))

    threads = [threading.Thread(target=worker, args=spec, daemon=True) for spec in specs]
    for t in threads:
        t.start()
    remaining = len(threads)
    while remaining:
        kind, payload = q.get()
        if kind == "ev":
            yield payload
        else:
            remaining -= 1
    results.update(outs)


def _audit_tool(name: str, args: dict, result, failed: bool, ctx: dict) -> None:
    """One ledger row per tool call, as the README says the ledger holds.

    Arguments go in as a short digest and the result as a length, not as content:
    the ledger is for checking what happened, not for storing the transcript a
    second time. `run_shell` is skipped because the sandbox layer already writes
    a richer row for the same call.
    """
    if name == "run_shell":
        return
    # Passed as a dict, not a JSON string, so audit's own masking still sees the
    # keys inside it: a `url` or an `env` block in the arguments is redacted on
    # the way in exactly as it would be anywhere else in the ledger.
    digest = {}
    for k, v in list((args or {}).items())[:12]:
        try:
            txt = (json.dumps(v, ensure_ascii=False)
                   if isinstance(v, (dict, list)) else str(v))
            key = str(k)[:40]
            if len(txt) > 200:
                # The preview is only a preview, and saying so matters: without the real length a
                # 400-line write reads back as a 200-character file, and I have already mistaken my
                # own truncation for the agent's and announced a root cause from it.
                digest[key] = txt[:200]
                digest[key + "_chars"] = len(txt)
            else:
                digest[key] = txt
        except Exception:  # noqa: BLE001
            digest[str(k)[:40]] = "<unserialisable>"
    audit.record("tool_call", session=ctx.get("session") or "", tool=name,
                 status="error" if failed else "ok",
                 depth=int(ctx.get("depth") or 0), args=digest,
                 result_chars=len(str(result or "")))


def _tool_meta(name: str, out: dict, result: str) -> dict:
    """The structured result, wherever the side-channel left it.

    Tools that declare the `meta` parameter receive the caller's `out` dict
    itself and write their facts on it; the streamed path (`run_shell`, run
    in a worker thread) leaves them one level up. One reader, both shapes,
    with the text rule as the last resort it already was - so a tool's
    structured truth wins, and a tool without any keeps the behavior it had
    before its migration (P2.4 is incremental by design).
    """
    m = out.get("meta")
    if m is None:
        # Tool-declared facts ride one level up on out; everything except
        # the plumbing keys is the tool's own truth, whatever its schema.
        # `elapsed_ms` is the scheduler's own timing, not the tool's: a
        # concurrent worker stamps it on the same dict, and counting it as a
        # declared fact swallowed a failed call's ERROR text forever.
        lifted = {k: v for k, v in out.items()
                  if k not in ("result", "mutation", "meta", "elapsed_ms", "lsp")}
        m = lifted if lifted else {"is_error": str(result).startswith("ERROR:")}
        out["meta"] = m
    return m


def _shell_card_fields(name: str, result, meta: dict | None = None) -> dict:
    """The two facts a run_shell card should show and did not: which sandbox ran the
    command, and how many files it changed on disk.

    Both were already computed. `sandbox.run` returns `backend` on every path and
    keeps a `changed` diff of the project, and the loop forwarded only the result
    *string* the model reads, so the answer sat in a dict one level up and never
    reached the card. The plan asks the card to answer "which sandbox backend ran
    this command, and what changed on disk"; this is that, not a new measurement.

    Only run_shell has them. A count of zero is not a fact worth a badge, so a
    read-only command says nothing about files.
    """
    if name != "run_shell":
        return {}
    # The facts come from the structured side-channel when it ran; the old
    # result-text parse stays as the fallback so a path that never lifted
    # its keys behaves exactly as before.
    d = meta if isinstance(meta, dict) and meta else None
    if d is None:
        try:
            d = json.loads(result) if isinstance(result, str) else result
        except Exception:  # noqa: BLE001
            return {}
    if not isinstance(d, dict):
        return {}
    fields: dict = {}
    backend = str(d.get("backend") or "")[:24]
    if backend:
        fields["backend"] = backend
    try:
        count = int(((d.get("changed") or {}) if isinstance(d.get("changed"), dict)
                     else {}).get("count") or 0)
    except Exception:  # noqa: BLE001
        count = 0
    if count > 0:
        fields["changed"] = count
    return fields


def model_reasons(ref: str | None = None) -> bool:
    """Whether the chosen model is known to think, so its reasoning can be replayed."""
    try:
        return bool((config.resolve_model(ref) or {}).get("reasoning"))
    except Exception:
        return False


# A thinking model that reads its own replayed reasoning can fall into a loop
# where the "thinking" it produces is a disclaimer about the replay instead of
# reasoning about the task: "There is no previous thinking to reproduce. This is
# the start of our conversation...". One such block is a harmless bad sample;
# replayed back, it becomes the example the next step imitates, and a turn can
# spend its whole step budget on it; one session logged 188 consecutive rows.
# The opening sentence is stable across sessions and providers (188 of 188 spam
# rows in that session opened with it), so replay swaps it for a neutral note.
# Replaced rather than dropped because DeepSeek returns 400 for a tools request
# whose assistant turns omit reasoning_content entirely.
REASON_ATTRACTOR = "there is no previous thinking to reproduce"
REASON_ELIDED = "(reasoning elided)"

# Neutralising the exact disclaimer bred a milder family: the same loop now
# produces a block that misreads the conversation as "system setup, no task,
# previous turn was a bare acknowledgement"; 23 rows across six sessions after
# the first fix, whole for short reasons and interleaved between real blocks
# for long ones. It is caught the same way, sentence by sentence, with the same
# replacement. A sentence that QUOTES one of the exact phrases is left alone:
# the attractor wording is exactly what a model quotes when it reasons about
# the bug, and such quotes carry no confusion vocabulary of their own. The
# milder family's sentences that do carry quotes are still caught, by their
# weaker vocabulary.
_CONFUSION_STRONG = (
    re.compile(r"there is no (?:previous|prior) (?:thinking|reasoning) to reproduce", re.I),
    re.compile(r"this is the start of (?:our|this|the) conversation", re.I),
    re.compile(r"the user hasn'?t (?:actually )?asked (?:a question|anything|me)", re.I),
    re.compile(r"the user has sent a system", re.I),
    re.compile(r"understood\.? ?i will follow these instructions", re.I),
)
_CONFUSION_WEAK = (
    re.compile(r"just system (?:setup|instructions|context)", re.I),
    re.compile(r"system[- ]level (?:setup|instruction)", re.I),
    re.compile(r"system setup with instructions", re.I),
    re.compile(r"instruction preamble", re.I),
    re.compile(r"system (?:prompt|message|reminder) says to always invoke", re.I),
    re.compile(r"always invoke a function call in response to user queries", re.I),
    re.compile(r"no actual task", re.I),
    re.compile(r"there'?s no task", re.I),
    re.compile(r"no task to perform", re.I),
    re.compile(r"no real query", re.I),
    re.compile(r"no query here", re.I),
    re.compile(r"nothing to do here", re.I),
    re.compile(r"nothing to reason about", re.I),
    re.compile(r"nothing substantive to reproduce", re.I),
    re.compile(r"no substantive reasoning", re.I),
    re.compile(r"no real thinking content", re.I),
    re.compile(r"no reasoning process to reproduce", re.I),
    re.compile(r"no concrete request to act on", re.I),
    re.compile(r"no substantive request", re.I),
    re.compile(r"acknowledge briefly", re.I),
    re.compile(r"brief acknowledgment", re.I),
    re.compile(r"acknowledgment and (?:to )?wait", re.I),
    re.compile(r"wait for the actual request", re.I),
    re.compile(r"i'?ll keep it to one line", re.I),
    re.compile(r"without fabricating a task", re.I),
    re.compile(r"with no content beyond that", re.I),
    re.compile(r"(?:just|simply) acknowledged the instructions", re.I),
    re.compile(r"i simply responded", re.I),
    re.compile(r"minimal acknowledgment", re.I),
    re.compile(r"my (?:previous )?(?:response|turn) (?:was|had)[^.]{0,120}"
               r"(?:no (?:real |substantive |meaningful )?(?:thinking|reasoning)"
               r"|acknowledg|understood|(?:just|simply) (?:acknowledged|responded))", re.I),
    re.compile(r"the conversation has not yet", re.I),
)
# Sentence boundaries: the usual ones, plus a period glued to the next capital
# ("...29-33.The user..."), which is how the interleaved blocks arrive.
_SENTENCE = re.compile(r"((?<=[.!?])\s+|(?<=[a-z0-9]\.)(?=[A-Z]))")
# An apostrophe between two letters is a contraction, not a quote mark.
_QUOTE = re.compile(r'"|(?<![A-Za-z])\'|\'(?![A-Za-z])')


def _weak_hits(sentence: str) -> int:
    """How many of the milder family's phrases one sentence carries."""
    return sum(1 for op in _CONFUSION_WEAK if op.search(sentence))


def _confusion_class(sentence: str) -> str:
    """'strong', 'weak' or '' for one sentence of a chain of thought."""
    if any(op.search(sentence) for op in _CONFUSION_STRONG) and not _QUOTE.search(sentence):
        return "strong"
    hits = _weak_hits(sentence)
    if hits >= 2 or (hits == 1 and len(sentence) < 200):
        return "weak"
    return ""


# What an intermediate step may carry into the *request*: the prose and the chain of
# thought the next step imitates. The stored transcript keeps the model's own words
# whole - the record is the session, and a harness that edits what the model said
# leaves the person reading a paraphrase of their own conversation. 0 disables a cap.
# The final answer (a step with no calls) is never capped.
STEP_NARRATION_CAP = 1500
STEP_REASON_CAP = 2500


def _cap_step_text(text: str, cap: int) -> str:
    """Bound what an intermediate step replays, keeping a truncation marker.

    The person watching the live stream already saw the whole step; this only
    shortens what is stored and sent back, which is the copy the imitation loop
    feeds on. A non-empty reason stays non-empty (DeepSeek 400s without it).
    """
    if cap <= 0 or len(text) <= cap:
        return text
    return text[:cap].rstrip() + " […]"


def clean_reason(text) -> str:
    """Neutralise attractor text in a chain of thought before it is replayed.

    A block that OPENS with the disclaimer is replaced whole. Any other run of
    confusion sentences (the milder family that replaced it) is replaced by
    the same note, sentence by sentence, so real reasoning between two runs
    survives. A sentence that quotes one of the exact phrases stays untouched,
    and an empty reason stays empty so rows that never reasoned still carry no
    key at all. A stored row can carry a non-string (a malformed row, a
    number), and one bad row must not take the whole transcript build down
    with it.

    This is a WIRE transform, never a storage one. The caller applies it to the
    copy a request is built from; the trace and the record keep the model's text
    verbatim, so what the person reads is what the model said. Repetitive planning
    language is not a fault and is not policed here: a loop is caught where it does
    damage, at the action layer (an identical call repeated) and at the turn's
    liveness (a step that neither says nor does anything)."""
    t = text.strip() if isinstance(text, str) else ""
    if t.lower().startswith(REASON_ATTRACTOR):
        return REASON_ELIDED
    if not t:
        return t
    parts = _SENTENCE.split(t)
    frags, seps = parts[0::2], parts[1::2]
    classes = [_confusion_class(f) for f in frags]
    out: list[str] = []
    i = 0
    while i < len(frags):
        if not classes[i]:
            out.append(frags[i])
            if i < len(seps):
                out.append(seps[i])
            i += 1
            continue
        j = i
        while j < len(frags) and classes[j]:
            j += 1
        # A run is elided when it is more than one sentence, or when its single
        # sentence is condemned outright or carries two of the weaker phrases.
        if j - i > 1 or classes[i] == "strong" or _weak_hits(frags[i]) >= 2:
            out.append(REASON_ELIDED)
            if j - 1 < len(seps):
                out.append(seps[j - 1])
        else:
            out.append(frags[i])
            if i < len(seps):
                out.append(seps[i])
        i = j
    return "".join(out).strip()


def transcript_messages(rows: list[dict], reasoning: bool = False,
                        src_out: list | None = None) -> list[dict]:
    """Expand stored transcript rows into the messages a model should see.

    A stored assistant row carries the calls it made and what came back. Sent as
    plain text those would be invisible to the model, which is how an agent forgot
    its own work between turns and started the same exploration again.

    `reasoning` replays each turn's chain of thought back to a thinking model. It
    is off unless the chosen model is known to reason, because a provider that does
    not know the key may reject the request outright.

    `src_out`, when given, receives one entry per produced message: the `mid` of
    the record row behind it, or None for a row the harness generates. Brain
    Surgeon edits the transcript *by that identity* rather than by position, so an
    edit names the row it changed and cannot land on the wrong message if the
    transcript moved underneath it. Rows written before `mid` existed carry None
    and are edited by index instead (see session_runtime._apply_brain_edits).
    """
    out = []
    for n, m in enumerate(rows or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        body = m.get("content") or ""
        calls = [t for t in (m.get("tools") or []) if isinstance(t, dict) and t.get("id")]
        if not body.strip() and not calls:
            continue
        if role == "summary":
            out.append({"role": "system", "content": f"{prompts.SUMMARISED}\n{body}"})
            if src_out is not None:
                src_out.append(m.get("mid") or f"i:{n}")
        elif role == "user":
            out.append({"role": "user", "content": body})
            if src_out is not None:
                src_out.append(m.get("mid") or f"i:{n}")
        elif role == "assistant":
            # The record holds the step whole; the request gets the bounded,
            # neutralised copy. An intermediate step is what the next step imitates,
            # so it is capped here rather than at storage time - a final answer is
            # never capped, and the stored row is never edited at all.
            row = {"role": "assistant",
                   "content": _cap_step_text(body, STEP_NARRATION_CAP) if calls else body}
            if reasoning:
                cr = clean_reason(m.get("reason"))
                if calls:
                    cr = _cap_step_text(cr, STEP_REASON_CAP)
                if cr:
                    row["reasoning_content"] = cr
            if calls:
                row["tool_calls"] = [
                    {"id": t["id"], "type": "function",
                     "function": {"name": t.get("name") or "",
                                  "arguments": json.dumps(t.get("args") or {})}}
                    for t in calls]
            out.append(row)
            if src_out is not None:
                src_out.append(m.get("mid") or f"i:{n}")
            for t in calls:
                out.append({"role": "tool", "tool_call_id": t["id"],
                            "content": str(t.get("result") or "(no result recorded)")})
                if src_out is not None:
                    # One record row expands to several wire rows: the assistant
                    # turn and one tool result each. A tool result is addressed as
                    # "mid#call_id" so editing it changes that call's result and not
                    # the message text - which is exactly the "tiny thing" an edit
                    # is for.
                    src_out.append((m.get("mid") or f"i:{n}") + "#" + str(t["id"]))
    return out


def _live_task_block(session: str) -> str:
    """The session's task list as it stands on this step, or '' when there is none.

    Read here rather than passed in because the turn may be running in the worker
    process, which cannot receive a callable from the parent, and both paths must
    inject the same thing. The plugin's own budget bounds the block, so this is a
    small, fixed cost per step, not a growing one.
    """
    if not session:
        return ""
    try:
        from . import plugin_manager
        if not plugin_manager.is_enabled("task_list"):
            return ""
        from .plugins import task_list
        return (task_list.block(session) or {}).get("text") or ""
    except Exception:  # noqa: BLE001
        return ""


def run_turn(messages: list[dict], *, project: str | None, readonly: bool = False,
             max_steps: int | None = None, ref: str | None = None, temperature=None,
             depth: int = 0, nested: bool = False, chat: bool = False,
             stop=None, steer=None, reasoning=None, trace: list | None = None,
             session: str = "", has_instructions: bool = False, deadline: float | None = None,
             work=None, policy: str | None = None, memory: bool = False,
             brain: list | None = None, brain_state: dict | None = None,
             memory_pointer: dict | None = None, invocation_log: list | None = None,
             desk_mode: bool = False):
    """The turn, with its memory commits guaranteed. `desk_mode` runs every
    briefing from the caller's compiled desk (Rung 1: the request is the
    desk, plus rows the step appended, budget-gated).

    `memory` opts a turn into session memory: every row the loop appends is
    indexed, including the tail that outlives the loop - the last step's tool
    calls and the closing narration, which a briefing at some later step never
    reaches if the turn ends first (or is cancelled, fails, or its stream dies
    mid-reply). The `finally` here commits that tail: it runs on return, on
    error, and on a consumer abandoning the generator, which is how a client
    disconnect arrives. `memory_pointer` carries a marker the loop sets so the
    commit only fires where memory is actually on; without it - every
    main-agent and sub-agent path - the behaviour is exactly what it was.
    """
    pointer = memory_pointer if isinstance(memory_pointer, dict) else None
    try:
        yield from _run_turn(messages, project=project, readonly=readonly,
                             max_steps=max_steps, ref=ref, temperature=temperature,
                             depth=depth, nested=nested, chat=chat, stop=stop,
                             steer=steer, reasoning=reasoning, trace=trace,
                             session=session, has_instructions=has_instructions,
                             deadline=deadline, work=work, policy=policy,
                             memory=memory, brain=brain, brain_state=brain_state,
                             memory_pointer=pointer, invocation_log=invocation_log,
                             desk_mode=desk_mode if not memory else False)
    finally:
        if pointer is not None and callable(pointer.get("commit_tail")):
            pointer["commit_tail"]()


def _run_turn(messages: list[dict], *, project: str | None, readonly: bool = False,
              max_steps: int | None = None, ref: str | None = None, temperature=None,
             depth: int = 0, nested: bool = False, chat: bool = False,
             stop=None, steer=None, reasoning=None, trace: list | None = None,
             session: str = "", has_instructions: bool = False, deadline: float | None = None,
             work=None, policy: str | None = None, memory: bool = False,
                   brain: list | None = None, brain_state: dict | None = None,
             memory_pointer: dict | None = None, invocation_log: list | None = None,
             desk_mode: bool = False):
    """`work` is the caller's WorkBudget (backend/budget.py): a nested run
    derives its slice from it, shares its deadline, cancellation and token
    pool, and everything it spends is charged to the caller. A turn driven
    from the server, the terminal or headless passes nothing and carries the
    default allowances - unbounded except by its own step and context caps.

    `policy` is backend/policy.py: which of interactive, autonomous or
    benchmark this turn is. The delivery guarantee is the one behaviour it
    decides here; autonomous and benchmark force it on, interactive follows
    the person's switch.

    `brain` is where a transcript edit lands (backend/brain.py) - the same list
    shape `steer` uses, filled by the worker's control stream - and `brain_state`
    carries the turn's pins and mutes across steps. There is no mode and no gate:
    an edit that arrived since the last step is applied before this step's call is
    composed, so the call is built from the transcript as the session holds it.
    Identity is the parent's business; the loop only receives a list."""

    mode = policy_mod.active(policy)
    brain_state = brain_state if brain_state is not None else {}
    if brain is None:
        brain = []
    # Each block the loop injects for this step is recorded by object identity,
    # because that is the only thing that distinguishes it from a transcript row
    # once the lists have been concatenated.
    block_kinds: dict = {}

    def inject(kind: str, text: str) -> None:
        """Append one generated block, without touching the caller's list.

        `windowed()` returns the incoming list itself when the transcript already
        fits, so appending in place would push a step's guidance block into the
        turn's real transcript: injected twice on step two, and compounding into
        the record. The list is rebound instead, exactly as the inline `+` this
        replaced did, and the new object is recorded by identity for the snapshot.
        """
        nonlocal ctx_msgs
        row = {"role": "system", "content": text}
        ctx_msgs = ctx_msgs + [row]
        block_kinds[id(row)] = kind

    def pinned(kind: str, text: str):
        """A per-step block after pins and mutes; None means do not inject it."""
        return brain_mod.block(kind, text, brain_state)
    work = work or budget_mod.WorkBudget()
    # The budget caps the model rounds BEFORE the loop starts: a nested worker
    # cannot be granted more calls than its slice carries.
    steps = min(max_steps or config.max_steps(), work.calls_left) \
        if work.calls_left > 0 else (max_steps or config.max_steps())
    full_tools = [] if chat else tools_for(readonly, depth, ref)
    tools = full_tools
    ctx = {"project": project, "ref": ref, "depth": depth, "readonly": readonly,
           "session": session, "stop": stop, "work": work,
           # Schemas advertise intent; this set is the dispatch-time boundary.
           # Chat therefore carries an empty set rather than merely tools=None.
           "allowed_tools": frozenset(t["function"]["name"] for t in full_tools)}
    # Severed-call detection needs the schema's required list per turn: an
    # arguments string that never arrived must not run against a tool that
    # needs arguments.
    required = {t["function"]["name"]:
                t["function"].get("parameters", {}).get("required") or []
                for t in full_tools}
    # One budget for the whole turn, derived from the model's real window rather
    # than a flat constant that suits neither a 1M-token model nor an 8k one.
    budget = config.AGENT_CONTEXT_BUDGET if chat else context_budget(ref)
    try:
        window = int((config.resolve_model(ref) or {}).get("contextWindow") or 0)
    except Exception:  # noqa: BLE001
        window = 0

    def _account(kind: str, msgs: list[dict], offered_tools) -> dict:
        """One row per model call the turn makes: what the request carried.

        Opt-in (`invocation_log`): the row is the P0 telemetry line - messages,
        tool schemas, reserved output and the verbatim conversation rows that
        rode the request, which is the number BonsaiBench judges Rung 1 by.
        Never raises: instrumentation must not break the call it measures.
        """
        if invocation_log is None:
            return {}
        try:
            row = token_mod.account_request(msgs, tools=offered_tools,
                                            max_tokens=prof_tokens, window=window,
                                            kind=kind, budget_chars=budget)
            invocation_log.append(row)
            return row
        except Exception:  # noqa: BLE001 - never break the call being measured
            return {}
    # A shared wall clock wins: a nested worker's own deadline can only be
    # tighter than its parent's, never wider.
    if work.deadline is not None:
        deadline = (deadline if deadline is not None
                    else work.deadline)
    # Live cost accounting. Tacit's claim is that it shows you what it costs, and
    # a figure you can only read after the turn is over is half that promise: one
    # session billed 1.9M tokens without the interface saying a word until the end.
    turn_tokens = 0
    warned: set = set()
    compactions = 0
    prof = model_settings.profile_for(ref)
    if temperature is None and prof.get("temperature") is not None:
        temperature = prof["temperature"]
    prof_tokens = prof.get("max_tokens")

    # Guidance is turn-scoped: what failed, what is being repeated, what was
    # already said to the model on a previous step.
    last_errors: list = []
    last_block = ""
    # Counts, not a set: "have I seen this exact call" is only useful if the answer can grow.
    # The feal cell that issued 59 shell calls with 10 distinct arguments was not exploring, it
    # was re-running one probe and paying full price for the same bytes each time.
    seen_calls: dict = {}
    # Repeat-guard cache: key -> {"result": str, "meta": structured or {}}. A
    # BLOCKED reply never overwrites the recorded result, and a mutation clears
    # the cache rather than letting an identical re-read answer stale evidence.
    call_cache: dict = {}
    repeats: list = []
    # Consecutive identical calls refused this turn. Reset by any call that actually runs, because
    # "stuck" means nothing changed, not that the same tool was used twice.
    blocked_run = 0
    # Consecutive failed calls: the distinct-failure breaker. Reset by any
    # success, so a fix loop (test fails, edit lands, test passes) never trips.
    consecutive_failures = 0
    failures_warned = False
    # Only what this turn actually did: the basenames that landed, and the paths whose own write
    # attempt did not. Neither is inferred from the wording of the task, which is the whole point.
    guarantee = policy_mod.deliver(mode)
    written: set = set()
    pending: list = []
    # Full paths this turn wrote that a configured language server owns. The stop
    # gate asks those servers what they think of them before the turn is allowed
    # to call itself finished; with no server configured the set stays empty and
    # the gate is inert, costing no call and no time.
    lsp_written: list = []
    # Verification evidence, not a boolean: every successful shell run records
    # its identity, exit outcome and time, and "verified" means a recorded run
    # happened AFTER the most recent successful write. Two facts follow from the
    # structure: a run that exits non-zero is not verification, whatever its
    # text says, and a run from before the last edit verifies nothing about the
    # current state of the file.
    evidence: dict = {"checks": [], "verified": False, "last_write": 0.0,
                      "last_write_seq": 0}
    # Logical event order for verification, not wall time: a fast turn's write
    # and the run that follows it can land on the same clock tick (this
    # platform's time.time() is coarser than the model loop), and a strict ts
    # comparison then reads a run that FOLLOWED its write as if it preceded it.
    # A sequence cannot tie.
    seq = [0]

    def _reverify() -> None:
        """Verified means: a RELEVANT check - a run whose command exercises,
        or runs the checker for, the artifacts this turn wrote - happened
        after the most recent successful write and passed. `pwd`, an
        unrelated probe, a run from before the write and a failing test all
        verify nothing; a documentation-only turn has nothing to verify, and
        ``verified`` stays False without costing its deliverable phase."""
        evidence["verified"] = bool(evidence["last_write"]) and any(
            chk["seq"] > evidence["last_write_seq"]
            and chk.get("relevant") and not chk["is_error"]
            for chk in evidence["checks"])
    demanded = [0]
    forced = 0
    snapped = False
    uncapped_retries = stream_resumes = 0
    # The over-narration directive fires once per turn: a step that called a tool but
    # narrated past the cap sets the flag, and the directive is not repeated after it.
    narration_nudged = False
    narration_over = False

    def _salvage(names, run_check=False, kind="salvage"):
        """One round whose only tools are the ones that can write the deliverable.

        (Signature: `kind` rides in for the invocation accounting — a verify
        salvage and a deliver salvage are different rows in the same budget.)

        The closing call deliberately offers no tools, which is right for a report and wrong for a
        task whose score comes from a file: the checker reads the disk, not the answer. This is the
        one exception, and it is still one round, so it cannot become a second step budget.
        """
        nonlocal turn_tokens
        schemas = [t for t in tools if t["function"]["name"] in SALVAGE_TOOLS]
        if not schemas or chat:
            return
        # P3.2: the salvage directive speaks in the harness voice.
        extra = [{"role": "system",
                  "content": (guidance.verify(names) if run_check
                              else guidance.salvage(names))}]
        if capsule_on:
            ask = _capsule.view(caps.get("standing"), caps["goal"],
                                caps.get("state") or "",
                                messages[caps["tail_start"]:],
                                int(budget * 0.65), extra_user=extra,
                                memory=caps.get("memory"))
        else:
            ask = windowed(messages + extra, budget)
        got: list[str] = []
        why: list[str] = []
        calls: list = []
        _account(kind or "salvage", ask, schemas)
        # Two attempts, and the second one is the interesting case. A salvage round exists to
        # produce one large file, which is exactly what an output cap severs: the round comes back
        # with finish_reason=length and half a write_file in it. That is our ceiling failing, not
        # the model, so the retry sends the same request with no max_tokens at all and lets the
        # provider finish the document. Only ever one extra attempt, and only when the round was
        # actually cut off.
        for attempt, cap in enumerate((prof_tokens, 0)):
            got, why, calls = [], [], []
            state: dict = {}
            try:
                yield from _drain(engine.stream_chat(ask, ref=ref, tools=schemas,
                                                     temperature=temperature, max_tokens=cap,
                                                     reasoning_effort=reasoning), got, why, state)
            except engine.EngineError as exc:
                yield {"type": "error", "message": "no salvage round: " + str(exc)[:160]}
                return
            turn_tokens += int(state.get("tokens") or 0)
            calls = list(state.get("calls") or [])
            # Only 0 means "send no max_tokens". None does not: the payload falls back to the
            # model card, so None is a real ceiling worth escalating away from.
            if cap == 0 or state.get("finish") != "length" or not _severed(calls):
                break
            yield {"type": "notify", "level": "info",
                   "message": "salvage round hit the output cap mid-write; retrying without one"}
        if not calls:
            # The phase exists because a cell that ends with nothing on disk scores zero however
            # well it argued. If the reply to "write it now" is prose with the code in it, that
            # code is the deliverable and the only thing between 0 and a chance is who puts it on
            # disk. Extraction is not authorship - the content is the model's, unedited.
            #
            # `names` has to be non-empty, and it only ever holds a path the agent's own write call
            # named. That is the line this is allowed to cross: writing the model's bytes to a path
            # the model chose is delivery, inventing a path from the prompt wording and writing
            # something into it is authorship, and the harness does not do that any more.
            prose = "".join(got)
            blocks = [b for b in _code_blocks(prose) if b]
            if blocks and names:
                if len(blocks) > 1 and len(blocks) != len(names):
                    # Extraction is not authorship, and neither is pairing: with
                    # three fenced blocks and two intended files the match is a
                    # guess, and a guess writes somebody's code into somebody
                    # else's file. Refuse, loudly, and let the round be asked
                    # again by the phase that led here.
                    yield {"type": "notify", "level": "warn",
                           "message": (f"that reply holds {len(blocks)} fenced blocks against "
                                       f"{len(names)} intended file(s); nothing was written "
                                       "because the pairing is ambiguous")}
                    return
                pairs = ([(names[0], blocks[0])] if len(blocks) == 1
                         else [(names[i], blocks[i]) for i in range(len(blocks))])
                recorded: list[dict] = []
                for name, block in pairs:
                    out: dict = {}
                    try:
                        for _p in call_tool("write_file", {"path": name,
                                                          "content": block}, ctx, out, None):
                            pass
                    except Exception:
                        return
                    result = str(out.get("result") or "")
                    if not result or result.startswith("ERROR:"):
                        # A failed extraction write is intent, not delivery,
                        # the same rule the main loop applies: the target stays
                        # unfinished and the phase keeps its licence.
                        continue
                    written.add(str(name).replace("\\", "/").rsplit("/", 1)[-1])
                    recorded.append({
                        "id": f"salvage-extract-{len(recorded)}",
                        "args": json.dumps({"path": name, "content": block}),
                        "result": result,
                        "path": name,
                    })
                if not recorded:
                    return
                # Protocol-valid history: the assistant row carries the calls it
                # made and the tool rows answer exactly those ids. A bare tool
                # message after a plain assistant used to make the next request
                # fail the provider's own shape check.
                messages.append({"role": "assistant", "content": prose, "tool_calls": [
                    {"id": c["id"], "type": "function",
                     "function": {"name": "write_file", "arguments": c["args"]}}
                    for c in recorded]})
                for c in recorded:
                    messages.append({"role": "tool", "tool_call_id": c["id"],
                                     "content": c["result"]})
                yield {"type": "notify", "level": "info",
                       "message": f"no tool call in that reply: wrote "
                                  f"{', '.join(c['path'] for c in recorded)} from the code in it"}
            return
        messages.append({"role": "assistant", "content": "".join(got), "tool_calls": [
            {"id": c["id"], "type": "function",
             "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
            for c in calls]})
        if state.get("thinking_blocks"):
            messages[-1]["thinking_blocks"] = state["thinking_blocks"]
        step_tools: list[dict] = []
        for c in calls:
            args = parse_args(c["arguments"])
            yield {"type": "tool_start", "name": c["name"], "args": args, "id": c["id"]}
            # Measured around the call, not around the model's turn: "how long did
            # this take" is a fact about the tool. A severed call never executes, so
            # it honestly reads ~0ms rather than the time the model spent inventing it.
            _t0 = time.monotonic()
            if c.get("id") in _severed(calls, required):
                out = {"result": SEVERED}
                yield {"type": "notify", "level": "info",
                       "message": f"discarded a {c['name']} call cut off mid-arguments"}
            else:
                out = {}
                for p in call_tool(c["name"], args, ctx, out, c):
                    yield p
            result = out.get("result", "ERROR: the tool produced no result")
            meta = _tool_meta(c["name"], out, result)
            failed = bool(meta.get("is_error"))
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            # The same evidence rule the main loop applies: a real execution of
            # the shell with a non-failed outcome is verification, and only one
            # recorded after the most recent successful write counts.
            if c["name"] == "run_shell" and meta.get("status") not in ("blocked_repeat",
                                                                       "severed"):
                seq[0] += 1
                _cmd = str(args.get("command") or "")
                _ident = _call_identity(args)
                _relevant, _hit = _relevant_check(_cmd, written)
                _failed_before = [c["seq"] for c in evidence["checks"]
                                  if c["identity"] == _ident and c["is_error"]]
                evidence["checks"].append({
                    "ts": time.time(),
                    "seq": seq[0],
                    "identity": _ident,
                    "exit": meta.get("exit_code"),
                    "is_error": bool(meta.get("is_error")),
                    "command": _cmd[:240],
                    "relevant": _relevant,
                    "exercised": _hit,
                    "seen_by_model": True,
                    "repair_of": _failed_before[-1] if _failed_before else None,
                })
                _reverify()
            _audit_tool(c["name"], args, result, failed, ctx)
            path = str(args.get("path") or args.get("file") or "")
            if path and c["name"] in WRITE_TOOLS:
                # The same rule as the main loop: a write that failed is intent, not delivery.
                base = path.replace("\\", "/").rsplit("/", 1)[-1]
                if failed:
                    if base not in written and path not in pending:
                        pending.append(path)
                else:
                    written.add(base)
                    pending[:] = [p for p in pending if p.rsplit("/", 1)[-1] != base]
                    seq[0] += 1
                    evidence["last_write_seq"] = seq[0]
                    evidence["last_write"] = time.time()
                    _reverify()
                    # The salvage path writes real files too, so it tells the
                    # server and gets the same card fact as the main loop.
                    lsp_fact = lsp_mod.tools.note_write(path, project)
                    if lsp_fact:
                        out["lsp"] = lsp_fact
                        if path not in lsp_written:
                            lsp_written.append(path)
            _ms = int(round((time.monotonic() - _t0) * 1000))
            # `backend`/`changed` ride the same path as `elapsed_ms`: onto the stored
            # record (so a reload keeps them) and onto the live event.
            _card = _shell_card_fields(c["name"], result, meta=meta)
            if out.get("mutation"):
                _card["mutation"] = out["mutation"]
            if out.get("lsp"):
                _card["lsp"] = lsp_mod.tools.fact_line(out["lsp"])
            step_tools.append({"id": c["id"], "name": c["name"], "args": args,
                               "result": result, "is_error": failed,
                               "elapsed_ms": _ms, **_card})
            yield {"type": "tool_end", "name": c["name"], "result": result,
                   "id": c["id"], "is_error": failed, "elapsed_ms": _ms, **_card}
        if trace is not None:
            trace.append({"text": "".join(got), "reason": "".join(why).strip(),
                          "tools": step_tools})

    def _report(unfinished=(), closing=True, verify=()):
        """One closing call with no tools offered, so it can only say where things
        stand. Used whenever the turn would otherwise end with no answer. `closing=False`
        keeps the deliverable phase but skips the summary, for a turn that already said
        something and left its own write unfinished.

        Both arguments are evidence, never guesses: `unfinished` is paths this turn's own
        write_file/edit_file calls aimed at and missed, `verify` is basenames that actually
        landed. A turn that wrote nothing and attempted nothing gets the closing summary and
        nothing else, because there is no file the harness can claim it owes."""
        nonlocal turn_tokens
        if chat or not tools:
            return
        # The other half of the same failure. schemelike shipped `Missing closing parenthesis`
        # three trials running because the deliverable EXISTED: the salvage loop below only fires
        # for files that are absent, so a written-but-never-run file ended the turn untouched. This
        # asks for the run, on the files this turn wrote, without offering the authoring tools a
        # second time around - nothing here writes a new file from scratch.
        if verify and not unfinished and guidance.mechanism("verify"):
            for _ in range(SALVAGE_ROUNDS):
                yield from _salvage(list(verify), run_check=True, kind="verify")
                if evidence["verified"]:
                    break
            if not closing:
                return
        if unfinished and guarantee and guidance.mechanism("salvage"):
            names = list(unfinished)
            # Landing the file does not end the phase. It ends when the file has landed AND
            # something has been run inside it - otherwise a syntactically broken deliverable
            # counts as done and the cell dies at the checker instead of at a failing run.
            for _ in range(SALVAGE_ROUNDS):
                yield from _salvage(names if names else list(unfinished),
                                    run_check=not names)
                names = [n for n in unfinished if n.rsplit("/", 1)[-1] not in written]
                if not names and evidence["verified"]:
                    break
            if not closing:
                return
        # P3.2: the closing directive speaks in the harness voice.
        extra = [{"role": "system", "content": guidance.closing()}]
        # The stop gate. A turn that wrote files a configured language server
        # owns asks that server one last time before it is allowed to call the
        # work finished: a report of success written while the compiler still
        # sees a syntax error is the failure this whole layer exists to close.
        # It buys no extra round and costs nothing when nothing is configured -
        # the verdict rides the closing call the turn was going to make anyway.
        if lsp_written:
            note = lsp_mod.tools.gate(lsp_written, project)
            if note:
                extra.append({"role": "system", "content": note})
                yield {"type": "notify", "level": "info",
                       "message": "language-server verdicts added to the closing call"}
        if capsule_on:
            ask = _capsule.view(caps.get("standing"), caps["goal"],
                                caps.get("state") or "",
                                messages[caps["tail_start"]:],
                                int(budget * 0.65), extra_user=extra,
                                memory=caps.get("memory"))
        else:
            ask = windowed(messages + extra, budget)
        _account("closing", ask, None)
        got: list[str] = []
        why: list[str] = []
        try:
            for ev in engine.stream_chat(ask, ref=ref, tools=None, temperature=temperature,
                                         max_tokens=prof_tokens, reasoning_effort=reasoning):
                if ev["type"] == "text":
                    got.append(ev["delta"])
                    yield {"type": "text", "delta": ev["delta"]}
                elif ev["type"] == "reason":
                    why.append(ev["delta"])
                    yield {"type": "reason", "delta": ev["delta"]}
                elif ev["type"] == "usage":
                    u = ev.get("usage") or {}
                    turn_tokens += int(u.get("input") or 0) + int(u.get("output") or 0)
                    work.spend(int(u.get("input") or 0) + int(u.get("output") or 0))
                    yield {"type": "usage", "usage": u}
        except engine.EngineError as exc:
            # Swallowing this is how a turn came back empty with no explanation.
            yield {"type": "error", "message": "no closing report: " + str(exc)}
            return
        body = "".join(got).strip()
        if not body and trace is not None:
            # The closing call can come back empty, which would leave the user with
            # a transcript of tool results and no answer again. A count of what
            # actually ran is a fact, so it is better than silence.
            names = [t["name"] for s in (trace or []) for t in (s.get("tools") or [])]
            tally: dict = {}
            for nm in names:
                tally[nm] = tally.get(nm, 0) + 1
            order = ", ".join(f"{k} x{v}" for k, v in
                              sorted(tally.items(), key=lambda x: -x[1]))
            body = ("No report came back from the model. This turn ran "
                    f"{len(names)} tool calls ({order or 'none'}) and concluded nothing "
                    "else. Ask again with a narrower task.")
            yield {"type": "text", "delta": body}
        if trace is not None:
            trace.append({"text": body, "reason": "".join(why).strip(),
                          "tools": []})
    # T1 (PLAN 21): small-context ("fresh call") mode. Chosen here, before
    # the loop, from the model's real window; never for chat turns, sub-agents
    # or nested runs, whose prompts are already small and whose callers own the
    # rules. In this mode every request is a fresh briefing - standing prompt,
    # harness-tracked capsule, the goal, the last step clipped, one action
    # request - and the transcript itself is never sent.
    capsule_on = (not chat and not nested and depth == 0
                  and (config.small_context_mode(window) or memory or desk_mode))
    _capsule = None
    caps: dict = {"tail_start": len(messages), "goal": "", "loaded": {}}
    if capsule_on:
        from . import context_capsule as capsule
        _capsule = capsule
        caps["goal"] = capsule.goal_of(messages)
        caps["loaded"] = capsule.load(session) if session else {}
        # The user's own new turn sits before tail_start (the transcript is
        # already loaded at entry), so the per-step tail never captures it - yet
        # it is exactly the row carrying decisions/corrections. Record it once
        # here; record()'s last-row guard makes a re-record a no-op.
        if session and memory and messages:
            _last = messages[-1]
            if isinstance(_last, dict) and _last.get("role") == "user" \
                    and str(_last.get("content") or "").strip():
                try:
                    session_memory.record(session, [_last], project=project or "")
                except Exception:  # noqa: BLE001 - memory must never break a turn
                    pass
        caps["standing"] = (messages[0]
                            if messages and messages[0].get("role") == "system"
                            else None)

        def _commit_tail() -> None:
            """The tail a briefing never saw, committed to session memory.

            Rows are indexed at the next briefing; a step can end the turn, and
            the tool calls that decide the task must not ride only on a briefing
            that will never come. Idempotent twice over: record()'s last-row
            guard folds a repeat, and the pointer is bumped past the rows it
            just indexed, so committing again is committing nothing.
            """
            if not session:
                return
            unrecorded = messages[caps["tail_start"]:]
            if not unrecorded:
                return
            try:
                session_memory.record(session, unrecorded, project=project or "")
            except Exception:  # noqa: BLE001 - memory must never break a turn
                pass
            # Bumped even after a failed record: this commit is best-effort and
            # must never raise out of the loop's own exit path (a raise here
            # would surface during the consumer's cleanup and kill its stream).
            caps["tail_start"] = len(messages)

        # Armed for a caller that asked for it (memory_pointer) in EITHER
        # mode: memory (session-episodic) or desk_mode (the wrapper still
        # commits the tail to the secondary projection on every exit path,
        # including returns, errors, generator close from a dead stream, and
        # an abandoned request).
        if (memory or desk_mode) and memory_pointer is not None:
            memory_pointer["commit_tail"] = _commit_tail
    # The project context is read once at the start of a task, not on every
    # turn. Repeating it spends the window on advice the model already followed, so
    # discovery is only offered while the transcript holds no assistant work.
    has_prior_work = any(m.get("role") == "assistant" for m in messages)

    for i in range(steps):
        if stop is not None and stop.is_set():
            yield {"type": "notify", "message": "stopped", "level": "info"}
            yield {"type": "done", "status": "cancelled"}
            return
        # The shared budget's verdict, checked before this round starts: a
        # reservation (this round's model call) is made here, so a turn whose
        # slice is spent stops rather than starting one call it cannot pay for.
        if work.calls_left > 0:
            work.consume_call(1)
        broke = work.exhausted()
        if broke and i > 0:
            yield {"type": "notify", "level": "warn",
                   "message": f"the turn's {broke}; stopping and reporting"}
            if trace is not None:
                trace.append({"text": narration if narration else "",
                              "reason": thinking, "tools": step_tools})
            yield from _report()
            yield {"type": "done",
                   "status": "cancelled" if broke == "cancelled" else "budget_exceeded"}
            return
        if steer:
            while steer:
                item = steer.pop(0)
                text = item.get("text") if isinstance(item, dict) else item
                steer_id = item.get("id") if isinstance(item, dict) else None
                if (text or "").strip():
                    # The row says what it is. A plain user row appearing mid-turn
                    # is indistinguishable from a new task, and a model that reads
                    # it as one abandons the work it was doing - which is the
                    # failure steering exists to avoid. The declaration rides the
                    # WIRE copy only: the stored transcript keeps the person's
                    # words exactly as typed (session_runtime writes the record
                    # from the entry, not from this row), and the standing prompt
                    # pays nothing for a note that only matters when someone
                    # steers.
                    messages.append({"role": "user", "content":
                        "[steering - sent while you were working, not a new task. "
                        "Fold it into what you are doing now.]\n" + text})
                    yield {"type": "notify", "message": "steering applied",
                           "level": "info", "steer_id": steer_id}
        calls = []
        model_used = None
        cancelled = False
        # Collected per step, not per turn. A turn is many model calls, and text
        # from different steps must not be glued into one blob: that is what made
        # a transcript read like "...let me do it now.Not yet I only listed...".
        step_text: list[str] = []
        step_reason: list[str] = []
        step_errors: list = []
        try:
            if capsule_on and desk_mode:
                # The DESK briefing (the Rung-1 default): the compiled desk
                # the caller composed IS the fresh briefing, and the rows this
                # step appended (steers, tool pairs) ride after it under the
                # same budget law — oldest tail rows go first, the desk and
                # the user row never drop.
                desk_sys = messages[0]
                if not isinstance(desk_sys, dict) or \
                        desk_sys.get("role") != "system":
                    yield {"type": "error",
                           "message": "desk mode without a system desk row"}
                    yield {"type": "done", "status": "infrastructure_failed"}
                    return
                head_user = messages[1] if len(messages) > 1 and \
                    messages[1].get("role") == "user" else None
                tail = messages[caps["tail_start"]:]
                caps["tail_start"] = len(messages)
                # the audit index receives the rows leaving the desk window,
                # same as the capsule path (in desk mode the session-episodic
                # store is the CONSOLE's secondary projection; the mind is
                # the substrate the endpoint indexes separately)
                if session and (memory or desk_mode) and tail:
                    try:
                        session_memory.record(session, tail,
                                              project=project or "")
                    except Exception:  # noqa: BLE001 - memory never breaks a turn
                        pass
                desk_rows = [desk_sys] + ([head_user] if head_user else []) + tail
                while tail and _chars(desk_rows) > int(budget * 0.75):
                    tail.pop(0)
                    desk_rows = [desk_sys] + (([head_user] if head_user
                                               else []) + tail)
                ctx_msgs = desk_rows
            elif capsule_on:
                # The fresh briefing: tail is whatever this loop appended since
                # the last briefing, so steers land as user turns and complete
                # assistant/tool pairs ride along. The capsule file is saved on
                # every briefing: a turn that dies mid-task leaves its state
                # behind instead of a shrug.
                tail = messages[caps["tail_start"]:]
                caps["tail_start"] = len(messages)
                # Session-episodic memory: persist the rows about to leave the
                # window, and page the relevant slice back in for this briefing.
                # Gated on the subsystem being enabled, so a session that has not
                # asked for it is byte-for-byte unchanged.
                if session and memory:
                    try:
                        session_memory.record(session, tail, project=project or "")
                        caps["memory"] = session_memory.build_context(
                            session, caps["goal"]) or None
                    except Exception:  # noqa: BLE001 - memory must never break a turn
                        caps["memory"] = None
                _state = _capsule.state_text(
                    written=sorted(written), pending=sorted(pending),
                    verified=bool(evidence["verified"]),
                    last_error=(last_errors[-1][1] if last_errors else ""),
                    calls_left=work.calls_left, steps_left=steps - i,
                    seconds_left=(max(0, int(deadline - time.time()))
                                  if deadline else None),
                    loaded=caps["loaded"])
                caps["state"] = _state
                _capsule.save(session, written=written, pending=pending,
                              verified=bool(evidence["verified"]))
                ctx_msgs = _capsule.view(
                    caps.get("standing"), caps["goal"], _state, tail,
                    budget_chars=int(budget * 0.65), memory=caps.get("memory"))
            else:
                ctx_msgs = windowed(messages, budget)
            # Only in the last few steps, and only on something the harness can see: this turn has
            # put nothing on disk. It does not claim a file is owed, because it cannot know that,
            # and it says so in the block itself. A turn that already wrote something is not told
            # to write one.
            nothing_written = steps - i <= 3 and not written
            block = ("" if capsule_on else guidance.for_step(
                step=i, steps=steps, errors=last_errors,
                repeated=repeats, nothing_written=nothing_written,
                first=(i == 0 and not has_prior_work),
                project=bool(project) and not has_instructions,
                previous=last_block))
            block = pinned("guidance", block) if block else block
            if block:
                # Appended at the point of use instead of folded into the standing
                # prompt, so the cached prefix stays intact and the block is only
                # paid for on the step that needs it.
                inject("guidance", block)
                last_block = block
            # The over-narration directive, once per turn: a step that called a
            # tool but spent its prose budget narrating gets told to stop, the way
            # plan_like tells a no-call step to act. Unstored, point-of-use, and
            # gated on the same guidance switch as every other block.
            if (narration_over and not narration_nudged
                and guidance.mechanism("narration")
                    and not chat and not nested and depth == 0
                    and not capsule_on):
                narr = pinned("narration", guidance.narrating())
                if narr:
                    inject("narration", narr)
                    narration_nudged = True
            # The task list is the one standing block that changes *during* a turn.
            # It lives outside the transcript on purpose, which means a snapshot
            # taken at turn start is stale by step three: the model has already
            # finished items it can no longer see, and the remaining work (the
            # only part worth showing) vanishes exactly when compaction would
            # summarise what is left into prose. So it is re-read per step and
            # appended at the point of use, like the project block: the cached
            # prefix stays intact, an empty list costs nothing, and a turn that
            # never uses the plugin pays for nothing at all.
            if not chat and session and not capsule_on:
                live_tasks = _live_task_block(session)
                live_tasks = pinned("tasks", live_tasks) if live_tasks else live_tasks
                if live_tasks:
                    inject("tasks", live_tasks)
            # The wall clock is part of the task. Until now the loop could not see it: headless
            # checked the deadline between events and simply abandoned the turn, so a cell with
            # twelve turns of real work in it ended with nothing on disk and no credit at all.
            left = (deadline - time.time()) if deadline else None
            if (guarantee and not capsule_on and left is not None
                    and left <= guidance.LATE_S):
                late_block = pinned("late", guidance.time_left(left))
                if late_block:
                    inject("late", late_block)
            # Late enough that another probe is not affordable, early enough that a file can still
            # land. Write it with what is already known rather than being cut off mid-thought: a
            # rough artifact that exists beats a perfect plan that never landed. This fires only on
            # a write this turn aimed at and missed. Ending a turn early to force out a file the
            # harness inferred from the wording of the prompt is exactly the behaviour that went.
            if (guarantee and left is not None and left <= guidance.EMERGENCY_S
                    and not chat and not nested and depth == 0):
                late = tuple(n for n in pending if n.rsplit("/", 1)[-1] not in written)
                if late:
                    yield {"type": "notify", "level": "info",
                           "message": f"{max(0, int(left))}s of wall budget left and "
                                      f"{', '.join(late)} never landed: delivering now"}
                    yield from _report(unfinished=late, closing=False)
                    return

            finish = ""
            # Brain Surgeon (backend/brain.py): hand over the list this call is
            # about to send. Not a copy kept for later - the same object the model
            # would receive, so what the panel shows cannot disagree with what was
            # sent. An edit of a record row is written back to the record (the main
            # window follows); an edit of a generated block pins it, so the next
            # step injects the person's text instead of regenerating it, and a
            # deleted block stays deleted for the turn.
            # Brain Surgeon (backend/brain.py): the transcript is the session, so
            # this loop does not stop to ask whether it may be edited - an edit that
            # arrived since the last step is simply taken here, before this call is
            # composed. The parent wrote the record first and handed the result down,
            # so what is applied is what is on disk, and the next call and the session
            # cannot disagree. Nothing is captured, armed or logged: there is no
            # second copy of this list for the panel to be looking at.
            if not nested and depth == 0 and brain:
                for n, msg in enumerate(list(brain)):
                    if not (isinstance(msg, dict) and msg.get("kind") == "brain"):
                        continue
                    del brain[n]
                    if msg.get("pins") or msg.get("muted"):
                        brain_state.setdefault("pins", {}).update(msg.get("pins") or {})
                        brain_state.setdefault("muted", set()).update(
                            set(msg.get("muted") or ()))
                    live = msg.get("live")
                    if isinstance(live, list) and live:
                        # The list the record now holds becomes the turn's list.
                        messages[:] = live
                        ctx_msgs = live
                    break

            _account("step", ctx_msgs, tools)
            # One retry, and only against a ceiling the provider itself named.
            overflow_tried = False
            while True:
                try:
                    stream = engine.stream_chat(ctx_msgs,
                                                ref=ref, tools=tools, temperature=temperature,
                                                max_tokens=prof_tokens, reasoning_effort=reasoning)
                    for ev in stream:
                        if stop is not None and stop.is_set():
                            cancelled = True
                            break
                        if ev["type"] == "text":
                            step_text.append(ev["delta"])
                            yield {"type": "text", "delta": ev["delta"]}
                        elif ev["type"] == "reason":
                            step_reason.append(ev["delta"])
                            yield {"type": "reason", "delta": ev["delta"]}
                        elif ev["type"] == "tool_calls":
                            calls = ev["calls"]
                        elif ev["type"] == "usage":
                            u = ev.get("usage") or {}
                            turn_tokens += int(u.get("input") or 0) + int(u.get("output") or 0)
                            yield {"type": "usage", "usage": u}
                        elif ev["type"] == "done":
                            model_used = ev.get("model")
                            finish = ev.get("finish") or finish
                        elif ev["type"] == "error":
                            # Engine yielded an error event (e.g., encoding warning);
                            # treat as non-fatal: notify and continue the turn
                            msg = ev.get("message", "")
                            if "utf-8" in msg.lower() and "decode" in msg.lower():
                                yield {"type": "notify", "level": "warn",
                                       "message": "model stream had encoding issues; continuing"}
                            else:
                                yield ev
                    break
                except engine.EngineError as e:
                    # A stream that died after part of the round had arrived, with
                    # nothing executed, is the one case where resending the round is
                    # safe: the transcript is unchanged, so the resend is the same
                    # request rather than a replay of a half-done one. Bounded per
                    # turn, and only for the kinds a resend can fix.
                    partial = bool(step_text or step_reason) and not calls
                    if (partial and getattr(e, "retryable", False)
                            and stream_resumes < MAX_STREAM_RESUMES and not cancelled):
                        stream_resumes += 1
                        got_chars = len("".join(step_text)) + len("".join(step_reason))
                        # The words already streamed for this round are taken back
                        # from the card as well as from the transcript: two attempts
                        # at one step spliced into one bubble is the bug this file has
                        # already been written around twice.
                        yield {"type": "text_reset", "chars": got_chars}
                        # The half-round is discarded, not carried: what the model
                        # said before the drop was never a finished thought, and
                        # keeping it would splice two attempts of the same step into
                        # one transcript row.
                        step_text.clear()
                        step_reason.clear()
                        yield {"type": "notify", "level": "warn",
                               "message": (f"the stream dropped {got_chars} characters into a "
                                           f"round that executed nothing; resending it "
                                           f"({stream_resumes} of {MAX_STREAM_RESUMES})")}
                        continue
                    cap = input_cap(e)
                    if cap and not overflow_tried and not nested and depth == 0:
                        overflow_tried = True
                        # Nine tenths of the stated ceiling: the fold is measured
                        # with the same heuristic that missed it the first time.
                        budget = min(budget, int(cap * 0.9) * token_mod.CHARS_PER_TOKEN)
                        folded = compact_messages(messages, ref, budget_chars=budget, session=session)
                        if folded:
                            ctx_msgs = windowed(messages, budget)
                            yield {"type": "notify", "level": "warn",
                                   "message": (f"the provider refused the input length "
                                               f"(ceiling {cap:,} tokens): folded "
                                               f"{folded.get('compacted') or 0} rows, retrying")}
                            continue
                    # The category travels with the failure, because "HTTP 429" is a
                    # symptom and the person needs the cause: an exhausted credit
                    # balance and a rate limit share the number and share nothing else.
                    yield {"type": "error", "message": e.describe(),
                           "kind": getattr(e, "kind", "unknown"),
                           "summary": getattr(e, "summary", "")}
                    yield {"type": "done", "status": "infrastructure_failed"}
                    return
        except Exception as e:
            # Catch any other exception from the engine stream (e.g., UnicodeError)
            yield {"type": "error", "message": f"engine stream error: {e}", "kind": "unknown"}
            yield {"type": "done", "status": "infrastructure_failed"}
            return

        if cancelled:
            yield {"type": "notify", "message": "stopped", "level": "info"}
            yield {"type": "done", "status": "cancelled"}
            return

        if capsule_on and len(calls) > 1:
            # Micro-steps: one action per call. A tiny model that batches five
            # calls usually means five half-thoughts; the first is the one it
            # committed to, and the transcript keeps the protocol valid.
            yield {"type": "notify", "level": "info",
                   "message": (f"small-context mode: kept the first of "
                               f"{len(calls)} tool calls")}
            calls = calls[:1]
        if model_used and not nested:
            yield {"type": "state_delta", "model": model_used["ref"]}

        # Our own output ceiling is the one failure the harness causes on the hard set. When a
        # round is cut off, the tool arguments arrive half-written, _severed() refuses to execute
        # them, and the model gets an ERROR note for work it genuinely tried to do. So ask for the
        # same round once more with no ceiling at all and let the provider finish it. Only on a
        # real length cut with a broken call, and only once per step - 0 omits max_tokens, None
        # would fall back to the model card and still be a ceiling.
        if (finish == "length" and _severed(calls) and not cancelled and not chat
                and not nested and uncapped_retries < MAX_UNCAPPED_RETRIES
                and guidance.mechanism("uncapped_retry")
                and not (deadline and time.time() > deadline - 60)):
            uncapped_retries += 1
            yield {"type": "notify", "level": "info",
                   "message": "output ceiling severed that call; retrying the round uncapped"}
            step_text, step_reason, calls = [], [], []
            retry: dict = {}
            _account("uncapped_retry", ctx_msgs, tools)
            try:
                yield from _drain(engine.stream_chat(ctx_msgs, ref=ref, tools=tools,
                                                     temperature=temperature, max_tokens=0,
                                                     reasoning_effort=reasoning),
                                  step_text, step_reason, retry)
            except engine.EngineError:
                pass
            calls = list(retry.get("calls") or [])
            turn_tokens += int(retry.get("tokens") or 0)

        # Two copies, and the difference between them is the whole design. The
        # trace keeps the model's own words: it is what the pane renders and what
        # the parent writes to the record, so the session stays the conversation
        # that happened. The wire copy is what the next step imitates, and only it
        # is neutralised and bounded - attractor text about the replay would
        # otherwise teach the next step to produce more of it, and one spammy step
        # could burn the turn's budget on the disclaimer.
        narration = "".join(step_text).strip()
        thinking = "".join(step_reason).strip()
        narration_wire = narration
        thinking_wire = clean_reason(thinking)
        narration_over = False
        if calls and not chat and not nested and depth == 0:
            narration_over = len(narration) > STEP_NARRATION_CAP > 0
            narration_wire = _cap_step_text(narration, STEP_NARRATION_CAP)
            thinking_wire = _cap_step_text(thinking_wire, STEP_REASON_CAP)

        if not calls:
            # A step that announces intent and runs nothing is deliberation, not
            # progress. It gets one directive to act and another chance, which is
            # how the loop stops describing work it was supposed to be doing.
            # Below four the person has asked to be consulted, so a step that
            # stops to talk is the behaviour they want and must not be ordered back
            # into acting. The question exemption in plan_like covers every level;
            # this covers the rest of the talking shapes at low latitude.
            if (not chat and tools and not nested and depth == 0 and not capsule_on
                    and guidance.mechanism("plan_like")
                    and config.autonomy_level() > 3
                    and guidance.plan_like(narration)
                    and forced < 2 and i + 1 < steps):
                forced += 1
                messages.append({"role": "assistant", "content": narration_wire})
                # P3.2: the harness addresses the model in the harness voice;
                # a synthetic "user" row is a lie about who spoke.
                messages.append({"role": "system", "content": guidance.nudge()})
                if trace is not None:
                    trace.append({"text": narration, "reason": thinking, "tools": []})
                yield {"type": "notify", "level": "info",
                       "message": "planning detected: guided back to action"}
                continue
            if steer and i + 1 < steps and not (stop is not None and stop.is_set()):
                # Drain before final (P2.2). A steer that arrived while this
                # answer was streaming supersedes it: the turn is not over
                # while there is direction left to apply. What was said stays
                # in the transcript; the steer rides on top of it.
                messages.append({"role": "assistant", "content": narration_wire})
                if trace is not None:
                    trace.append({"text": narration, "reason": thinking, "tools": []})
                while steer:
                    item = steer.pop(0)
                    text = item.get("text") if isinstance(item, dict) else item
                    steer_id = item.get("id") if isinstance(item, dict) else None
                    if (text or "").strip():
                        messages.append({"role": "user", "content": text})
                        yield {"type": "notify", "message": "steering applied",
                               "level": "info", "steer_id": steer_id}
                continue
            stopped = stop is not None and stop.is_set()
            # Ending the turn on its own with a write still unfinished is the most
            # common hard-set failure there is: the model thinks out loud, says something
            # sensible, and leaves nothing for a checker to read. Waiting for the step cap
            # never reaches these cells (the ones that stopped at 13 turns had 45,000
            # output tokens and no artifact), so the deliverable phase runs here too.
            # What starts it is a write this turn aimed at and missed, never a filename the
            # harness read out of the prompt: a turn that wrote nothing and attempted nothing
            # owed nothing as far as this loop can tell, and it gets the closing summary only.
            unfinished = tuple(n for n in pending if n.rsplit("/", 1)[-1] not in written)
            if unfinished and not stopped and not chat and guarantee:
                yield from _report(unfinished=unfinished, closing=bool(narration))
            elif (guarantee and written and not stopped and not chat and not nested
                    and not evidence["verified"]
                    and (not deadline or time.time() < deadline - 60)):
                # The files this turn wrote are on disk and nothing was ever executed. Ship it to
                # the checker anyway and the cell dies on a syntax error the model could have seen
                # for one `python3 interp.py`. Documentation-only turns are the
                # exception: a paragraph needs no run, and forcing one spends a
                # model call to teach the model nothing (P2.5).
                code_written = {b for b in written if not _doc_only(b)}
                if code_written:
                    yield from _report(verify=tuple(sorted(code_written)),
                                       closing=bool(narration))
            elif not narration and not stopped:
                # It stopped calling tools and said nothing on the way out. Left as
                # is, the user got a transcript of results with no answer at all.
                yield from _report()
            elif trace is not None:
                trace.append({"text": narration, "reason": thinking, "tools": []})
            yield {"type": "done", "status": "completed"}
            return

        assistant = {"role": "assistant", "content": narration_wire, "tool_calls": [
            {"id": c["id"], "type": "function",
             "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
            for c in calls]}
        if thinking_wire:
            # On a thinking model the chain of thought has to travel back with the
            # rest of the transcript. DeepSeek returns 400 for a tools request that
            # omits it; ollama.com tolerates the omission but reasons less when it is
            # gone. This is the model's own text going back to it, bounded and with
            # attractor wording neutralised - the record still holds it whole.
            assistant["reasoning_content"] = thinking_wire
        messages.append(assistant)
        step_tools: list[dict] = []

        # A model that may issue parallel tool calls can answer with several at once.
        # The scheduler decides where overlap is safe: `_round_rung` (with the policy
        # table, at this file's end) picks the leftmost bounded run a turn may run
        # together, and everything else keeps its serial, model-asked order, because
        # each result has to pair back up with the call that requested it and a
        # write's evidence assumes it ran alone.
        parsed = [(c, parse_args(c["arguments"])) for c in calls]
        broken = _severed(calls, required)
        # `ask` is intercepted before anything executes: it is the turn handing a
        # decision back, so the other calls in the same step are not run. Doing
        # work and then asking about it is the behaviour this exists to stop.
        asked = next(((c, a) for c, a in parsed
                      if c["name"] == ASK and c["id"] not in broken), None)
        if asked and not nested and depth == 0:
            c, a = asked
            question = str((a or {}).get("question") or "").strip()
            options = [str(o).strip() for o in ((a or {}).get("options") or [])
                       if str(o).strip()][:6]
            if question:
                step_tools.append({"id": c["id"], "name": ASK,
                                   "args": {"question": question, "options": options},
                                   "result": ASK_RESULT, "is_error": False,
                                   "elapsed_ms": 0})
                messages.append({"role": "tool", "tool_call_id": c["id"],
                                 "content": ASK_RESULT})
                yield {"type": "tool_start", "name": ASK,
                       "args": {"question": question, "options": options}, "id": c["id"]}
                yield {"type": "tool_end", "name": ASK, "id": c["id"],
                       "result": ASK_RESULT, "is_error": False, "elapsed_ms": 0}
                if trace is not None:
                    trace.append({"text": narration, "reason": thinking,
                                  "tools": step_tools})
                yield {"type": "done", "status": "completed"}
                return
        # Calls that may never reach a worker are not classified at all: a severed
        # call executed by a worker while the loop below reports it as cut off would
        # be exactly the lie the `broken` branch exists to prevent. The policy is
        # the harness's own, never the model's claim: whatever the table and the
        # argument split cannot call safe runs `exclusive`, in the model's order,
        # after the concurrent group before it has fully landed.
        specs = [(c["id"], c["name"], a) for c, a in parsed if c["id"] not in broken]
        parallel: dict = {}
        rung: list = []
        if depth == 0:
            rung = _round_rung(specs)
        if rung:
            for cid, name, bargs in rung:
                yield {"type": "tool_start", "name": name, "args": bargs, "id": cid}
            kind = "sub-agents" if all(n == SUBTASK for _, n, _ in rung) \
                else "calls"
            yield {"type": "notify", "level": "info",
                   "message": f"running {len(rung)} {kind} concurrently"}
            yield from _run_parallel(rung, ctx, parallel)

        for c, args in parsed:
            if stop is not None and stop.is_set():
                if trace is not None:
                    trace.append({"text": narration, "reason": thinking,
                                  "tools": step_tools})
                yield {"type": "notify", "message": "stopped", "level": "info"}
                yield {"type": "done", "status": "cancelled"}
                return
            key = (c["name"], _call_identity(args))
            seen = seen_calls.get(key, 0) + 1
            seen_calls[key] = seen
            if seen > 1 and c["name"] not in repeats:
                repeats.append(c["name"])
            if (c["name"] in MUTATING and not snapped and project
                    and not readonly and depth == 0):
                snapped = True
                note = _auto_snapshot(project, c["name"], session)
                if note:
                    yield {"type": "notify", "level": "info", "message": note}
            # A call that never executes here - severed mid-arguments, or one whose
            # result already arrived from the parallel worker - took no measurable
            # time in this loop. Defaulting it keeps every branch honest and keeps
            # the append below from naming a variable that was never set.
            _ms = 0
            if c["id"] in broken:
                # Never execute a call that arrived in pieces.
                yield {"type": "tool_start", "name": c["name"], "args": args, "id": c["id"]}
                out = {"result": SEVERED,
                       "meta": {"status": "severed", "is_error": True}}
                yield {"type": "notify", "level": "info",
                       "message": f"discarded a {c['name']} call cut off mid-arguments"}
            elif c["id"] in parallel:
                out = parallel[c["id"]]
                # The worker's own measurement, not this loop's: the call finished
                # some time ago and the number that matters is how long it ran.
                _ms = int(out.get("elapsed_ms") or 0)
            elif (seen >= REPEAT_BLOCK_AFTER and c["name"] not in REPEAT_EXEMPT
                    and key in call_cache
                    and not str(call_cache[key]["result"]).startswith("ERROR:")
                    and not call_cache[key].get("meta", {}).get("is_error")):
                # Third identical successful call. Running it again is not new information, and
                # the model gets its own previous result back so it cannot claim it was withheld.
                yield {"type": "tool_start", "name": c["name"], "args": args, "id": c["id"]}
                prev = (str(call_cache[key]["result"])[:REPEAT_ECHO]
                        if seen == REPEAT_BLOCK_AFTER
                        else "(its result is already in the transcript above)")
                # The reminder rides here because the guidance block fires once and is then
                # suppressed as a duplicate. It reports only that nothing has landed: which file,
                # if any, is the agent's call, not this loop's. The cache itself is the guard and
                # stays; the extra reminder is the mechanism P3.4 measures.
                advice = "" if written or not guidance.mechanism("repeat_nudge") \
                    else _NOTHING_WRITTEN_REPLY
                out = {"result": _REPEAT_REPLY.format(n=seen, tool=c["name"], prev=prev,
                                                      advice=advice),
                       "meta": {"status": "blocked_repeat", "is_error": False}}
                yield {"type": "notify", "level": "info",
                       "message": f"blocked repeat call #{seen} of {c['name']}"}
                blocked_run += 1
            else:
                yield {"type": "tool_start", "name": c["name"], "args": args, "id": c["id"]}
                _t0 = time.monotonic()
                out = {}
                for p in call_tool(c["name"], args, ctx, out, c):
                    yield p
                blocked_run = 0
                _ms = int(round((time.monotonic() - _t0) * 1000))
            result = out.get("result", "ERROR: the tool produced no result")
            # Tools without a structured side-channel keep the text rule
            # as the last resort (P2.4 is incremental by design); the lifted
            # side-channel wins whenever a tool wrote its facts.
            meta = _tool_meta(c["name"], out, result)
            failed = bool(meta.get("is_error"))
            call_cache[key] = {"result": result, "meta": meta}
            # A mutation invalidates the cache: no cached answer may outlive the
            # state that produced it. The cache exists to stop reruns of calls
            # whose result cannot have changed; a successful write or a shell
            # run is precisely a change, so every entry is dropped and the next
            # identical read executes instead of quoting stale bytes.
            if not failed and (c["name"] in WRITE_TOOLS or c["name"] == "run_shell"):
                call_cache.clear()
                # The current call's own entry survives the sweep: the repeat
                # guard needs it to recognise the next identical call.
                call_cache[key] = {"result": result, "meta": meta}
            here = str(args.get("path") or args.get("file") or "").replace("\\", "/")
            # Two kinds of evidence, both taken from the agent's own call rather than from the
            # wording of the task: a write that landed proves a file exists, a write that did not
            # proves a file was intended. The second is the only licence this loop has for ordering
            # a delivery. A refused write used to fall the other way, added to `written` whatever
            # the result said, which silenced the nag exactly when the file was most certainly
            # absent.
            if c["name"] in WRITE_TOOLS and here:
                base = here.rsplit("/", 1)[-1]
                if failed:
                    if base not in written and here not in pending:
                        pending.append(here)
                else:
                    written.add(base)
                    pending[:] = [p for p in pending if p.rsplit("/", 1)[-1] != base]
                    seq[0] += 1
                    evidence["last_write_seq"] = seq[0]
                    evidence["last_write"] = time.time()
                    # The write re-dates the state: no check from before it
                    # verifies anything about it, which is why verified is
                    # recomputed here and not only when a check lands.
                    _reverify()
                    # Tell the language server now, so its verdict is in flight
                    # by the time the turn tries to end. It never waits here and
                    # it never fails a write that already landed. What comes back
                    # is the card's own fact: usually `pending`, which the card
                    # says as plainly as it would say `clean`.
                    lsp_fact = (lsp_mod.tools.note_write(here, project)
                                if c["name"] in WRITE_TOOLS else None)
                    if lsp_fact:
                        out["lsp"] = lsp_fact
                        if here not in lsp_written:
                            lsp_written.append(here)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            # Verification evidence: only a real execution counts, and only the
            # shell can be one. Reading a file, or listing the directory, is not
            # running eval.scm - a 200-char fragment passed this test before and
            # the cell died on `Unexpected closing parenthesis`. A blocked repeat
            # or a severed call ran nothing and records nothing; the check's exit
            # outcome comes from the structured result, so a test that exits 1 is
            # recorded as failed however clean its text looked.
            if c["name"] == "run_shell" and meta.get("status") not in ("blocked_repeat",
                                                                       "severed"):
                seq[0] += 1
                _cmd = str(args.get("command") or "")
                _ident = _call_identity(args)
                _relevant, _hit = _relevant_check(_cmd, written)
                _failed_before = [c["seq"] for c in evidence["checks"]
                                  if c["identity"] == _ident and c["is_error"]]
                evidence["checks"].append({
                    "ts": time.time(),
                    "seq": seq[0],
                    "identity": _ident,
                    "exit": meta.get("exit_code"),
                    "is_error": bool(meta.get("is_error")),
                    "command": _cmd[:240],
                    "relevant": _relevant,
                    "exercised": _hit,
                    "seen_by_model": True,
                    "repair_of": _failed_before[-1] if _failed_before else None,
                })
                # A run verifies only the state it follows: one recorded after
                # the most recent successful write, and one that did not fail.
                _reverify()
            _audit_tool(c["name"], args, result, failed, ctx)
            if c["name"] == SUBTASK and out.get("saved_tokens"):
                # Delegation is only a saving if it is counted. The sub-agent's
                # tokens were spent out of the main window; without this the
                # dashboard's "saved by delegation" row was permanently zero.
                yield {"type": "delegation", "saved": int(out["saved_tokens"]),
                       "spent": int(out.get("delegated_tokens") or 0)}
            # The call and its result are stored together. This record is what a
            # later turn rebuilds its own history from, so a step that ran tools
            # but said nothing is still a step the model can remember.
            # backend/changed ride the same path as elapsed_ms: onto the stored
            # record, so a reload keeps them, and onto the live event, so the card
            # can say what ran the command while it is still running.
            _card = _shell_card_fields(c["name"], result, meta=meta)
            if out.get("mutation"):
                _card["mutation"] = out["mutation"]
            # The language server's line, same path: stored with the call so a
            # reload shows what the card showed live.
            if out.get("lsp"):
                _card["lsp"] = lsp_mod.tools.fact_line(out["lsp"])
            step_tools.append({"id": c["id"], "name": c["name"], "args": args,
                               "result": result, "is_error": failed,
                               "elapsed_ms": _ms, **_card})
            yield {"type": "tool_end", "name": c["name"], "result": result,
                   "id": c["id"], "is_error": failed, "elapsed_ms": _ms, **_card}
            if failed:
                step_errors.append((c["name"], str(result)[:200]))
                consecutive_failures += 1
            else:
                consecutive_failures = 0

        last_errors = step_errors
        # The distinct-failure breaker. A genuine fix loop resets it on every
        # success; a wall of failing variants keeps it climbing, and past the
        # stop bound the remaining steps cannot buy new information.
        if consecutive_failures >= FAIL_STOP_AFTER:
            yield {"type": "notify", "level": "warn",
                   "message": (f"turn stopped early: {consecutive_failures} calls failed in "
                               "a row and none of them changed the outcome. Change the "
                               "approach before the next turn.")}
            if trace is not None:
                trace.append({"text": narration, "reason": thinking, "tools": step_tools})
            yield {"type": "done", "status": "blocked"}
            return
        if consecutive_failures >= FAIL_WARN_AFTER and not failures_warned:
            failures_warned = True
            yield {"type": "notify", "level": "warn",
                   "message": (f"{consecutive_failures} calls failed in a row. State a new "
                               "hypothesis before the next attempt; the failures and their "
                               "text are in the transcript above.")}

        # Nudge toward delivery in the middle of the turn, not after it.
        # feal trial 2: 16 turns, 38,500 tokens, no write attempted. schemelike trial 3: 34 turns,
        # no file. Both ended because the turn ran out, so the end-of-turn deliverable phase -
        # which only runs when the model chooses to stop - never got to force anything. Halfway in,
        # while there is still budget to write AND to run it, there is.
        #
        # The trigger is the absence of evidence rather than the presence of a guessed name: this
        # turn has put nothing on disk. That is the whole of what the harness knows, the message
        # says as much, and it invites the agent to discard it when the task owed no file.
        if (guarantee and not written and not chat and not nested
                and depth == 0 and not capsule_on):
            # Two triggers, because a turn can run out on either clock. 40% of the steps is the
            # earliest the nudge pays for itself (a real feal run wrote attack.py only after the
            # nudge at 15/30 and then had to be cut short), and half the wall budget left catches
            # turns that burn steps slowly - s2's feal cell died at 1,081s with nothing on disk.
            due = (i + 1 >= max(3, steps * 2 // 5)
                   or (left is not None and left <= guidance.EMERGENCY_S * 2))
            late = (i + 1 >= max(3, steps * 3 // 4)
                    or (left is not None and left <= guidance.EMERGENCY_S))
            if (due or late) and guidance.mechanism("mid_turn_demand") \
                    and demanded[0] < (2 if late else 1):
                demanded[0] += 1
                messages.append({"role": "system",
                                 "content": guidance.advisory(pending, f"{i + 1} of {steps} steps",
                                                              demanded[0])})
                yield {"type": "notify", "level": "info",
                       "message": "nothing on disk yet: advised delivering a file if one is owed"}

        # ── the cost governor ───────────────────────────────────────────
        # Reported live, at fractions of the model's real window, so a turn that
        # is running away is visible while it is still running.
        if window:
            for fraction in config.COST_WARN_FRACTIONS:
                mark = round(fraction, 3)
                if mark in warned:
                    continue
                if turn_tokens >= window * fraction:
                    warned.add(mark)
                    pct = fraction * 100
                    yield {"type": "notify", "level": "warn",
                           "message": (f"this turn has billed {token_mod.label(turn_tokens)} "
                                       f"tokens; {pct:g}% of the "
                                       f"{token_mod.format_token_count(window)} window")}
        turn_cap = config.turn_token_budget()
        if turn_cap and turn_tokens >= turn_cap:
            yield {"type": "notify", "level": "warn",
                   "message": (f"turn budget reached ({token_mod.label(turn_tokens)} of "
                               f"{token_mod.label(turn_cap)} tokens), "
                               "stopping and reporting")}
            # This step's calls are already in messages; record them before the
            # closing report so the transcript does not lose the work just done.
            if trace is not None:
                trace.append({"text": narration, "reason": thinking, "tools": step_tools})
            yield from _report()
            yield {"type": "done", "status": "budget_exceeded"}
            return

        # Compact rather than elide. The window cap is a backstop that throws
        # information away; a summary keeps it. Doing this mid-turn is what stops
        # a long investigation from growing until the backstop is all that is left.
        if (not chat and config.COMPACT_MID_TURN and compactions < 3
                and not capsule_on and wire_chars(messages) > budget):
            # Announced before the summariser is called, not after. A mid-turn
            # compaction is a model call that can take seconds, and "compacting"
            # is only worth showing while it is still true.
            yield {"type": "compaction_start"}
            info = compact_messages(messages, ref=ref, budget_chars=budget, session=session)
            if info and info.get("compacted"):
                # Only a real attempt counts against the cap. Early in a turn
                # there is not yet a tail worth keeping, and charging those
                # no-ops spent the whole budget before anything could compact.
                compactions += 1
                saved = max(0, token_mod.estimate_tokens("x" * info["chars_before"])
                            - token_mod.estimate_tokens("x" * info["chars_after"]))
                yield {"type": "compaction", "saved": saved, **{
                    k: info[k] for k in ("compacted", "kept", "chars_before", "chars_after",
                                         "summary", "kept_tokens", "offloaded")}}
                yield {"type": "notify", "level": "info",
                       "message": (f"compacted {info['compacted']} earlier steps mid-turn "
                                   f"({info['chars_before']} → {info['chars_after']} chars)"
                                   + (f"; {len(info.get('offload_paths') or [])} image(s)"
                                      f" written to disk ({info['offloaded']} picture part(s)"
                                      " replaced)"
                                      if info.get("offloaded") else ""))}
                # An image that could not be written is one the fold still
                # destroys. Said here, where it is true, rather than left for the
                # person to discover as a missing picture.
                if info.get("offload_error"):
                    yield {"type": "notify", "level": "warn",
                           "message": f"image offload: {info['offload_error']}"}
            elif info and info.get("pruned_only"):
                # A prune that sufficed on its own: no model call was made, so
                # it does not count against the cap, but the wire did shrink
                # and the person watching should see why the pause was short.
                yield {"type": "notify", "level": "info",
                       "message": (f"pruned {info['pruned_chars']} characters of old "
                                   "tool output mid-turn; no summary needed"
                                   + (f", {len(info.get('offload_paths') or [])} image(s)"
                                      f" written to disk"
                                      if info.get("offloaded") else ""))}
                if info.get("offload_error"):
                    yield {"type": "notify", "level": "warn",
                           "message": f"image offload: {info['offload_error']}"}
            elif info and info.get("error"):
                # A summariser that failed once will fail again next step; count
                # it so the turn is not billed three more attempts.
                compactions += 1
                yield {"type": "notify", "level": "warn",
                       "message": "mid-turn compaction failed: " + str(info["error"])[:160]}

        if trace is not None:
            trace.append({"text": narration, "reason": thinking, "tools": step_tools})

        if blocked_run >= REPEAT_STOP_AFTER:
            # The same lap again, with nothing learned. Ending here is the only way the guard
            # changes the outcome rather than the cost: those steps go to the deliverable instead.
            yield {"type": "notify", "level": "warn",
                   "message": f"{blocked_run} identical calls refused in a row, ending the turn "
                              "on what is unfinished"}
            yield from _report(unfinished=[n for n in pending
                                           if n.rsplit("/", 1)[-1] not in written])
            yield {"type": "notify", "message": f"stopped after {i + 1} steps", "level": "warn"}
            yield {"type": "done", "status": "blocked"}
            return

    # The step budget ran out while work was still open, so report where it stands.
    if not (stop is not None and stop.is_set()):
        yield from _report(unfinished=[n for n in pending
                                       if n.rsplit("/", 1)[-1] not in written])

    yield {"type": "notify", "message": f"stopped after {steps} steps", "level": "warn"}
    yield {"type": "done", "status": "budget_exceeded"}


# ── parallel tool calls: scheduling policy and the round planner ──────────
# DSH schedules tool calls on the receiving side and never trusts the model's
# compliance: every call is classified by policy, an exclusive call is a
# barrier, and the concurrent pool is bounded however many calls the model
# piled into one round. This whole block sits at the module's end because
# every line below the loop it serves is cited by number in the
# documentation, and an insertion there would walk a hundred `path:line`
# citations off their claims for the sake of a constant's neighbourhood.
#
# The policy is execution metadata, deliberately separate from the tool
# schemas: nothing the model reads says which tool may overlap which, so a
# table cannot become part of a wire cost nobody measured. What the model
# sees instead is one line in the standing prompt telling it that independent
# calls may be batched (the Hermes half of the hybrid), and the receipt is
# this side's scheduler, which stays correct even when it is not believed.
#
#   parallel  - no shared mutable state; may overlap any non-exclusive sibling
#               (delegations and pure network reads)
#   readonly  - reads a store or the tree; may overlap `readonly` and
#               `parallel` siblings, never an exclusive one
#   exclusive - barrier: everything before it must land, then it runs alone
#
# Fail closed: a name the table does not classify is exclusive. Plugin tools,
# direct MCP tools, `research`, `browser`, the background controllers, the
# `ask` tool and every future addition run serially until someone reads the
# tool and says otherwise.
POLICY_PARALLEL = "parallel"
POLICY_READONLY = "readonly"
POLICY_EXCLUSIVE = "exclusive"

# The per-tool table. `evidence` is split by action inside `tool_policy`, so
# it has no row here: recording a fact mutates the ledger, reading one does not.
_TOOL_POLICY = {
    SUBTASK: POLICY_PARALLEL,
    "fetch": POLICY_PARALLEL,
    "read_file": POLICY_READONLY,
    "list_files": POLICY_READONLY,
    "glob_files": POLICY_READONLY,
    "grep_files": POLICY_READONLY,
    "skill": POLICY_READONLY,
    "bg_output": POLICY_READONLY,
    "memory_recall": POLICY_READONLY,
    "session_archive": POLICY_READONLY,
    "mcp_list_servers": POLICY_READONLY,
    "mcp_search_tools": POLICY_READONLY,
    # The language-server tools read a file and ask a server about it; they never
    # write, so they overlap with each other the way two reads do.
    "lsp_diagnostics": POLICY_READONLY,
    "lsp_definition": POLICY_READONLY,
    "lsp_references": POLICY_READONLY,
    "lsp_hover": POLICY_READONLY,
    # Reading the schedule is a read. Writing it is not listed at all: a create or
    # an edit changes what the harness will run later, so it runs alone, in order,
    # which is what the fail-closed default already gives it.
    "schedule_list": POLICY_READONLY,
    "schedule_view": POLICY_READONLY,
    # Reading stored transcripts changes nothing, so it overlaps like any read.
    "session_search": POLICY_READONLY,
    # A program may only bind tools the table already lets overlap, so the program
    # call itself is a read. Its inner calls are checked one by one at dispatch.
    "run_program": POLICY_READONLY,
}

_EVIDENCE_READ_ACTIONS = ("get", "list")


def tool_policy(name: str, args: dict | None = None) -> str:
    """The scheduling policy of one call, by name and - where it matters - by
    arguments. Unknown names return `exclusive`, so a class this table has
    never read runs alone instead of racing something it could disturb."""
    if name == "evidence":
        action = str((args or {}).get("action") or "get").strip().lower()
        return POLICY_READONLY if action in _EVIDENCE_READ_ACTIONS else POLICY_EXCLUSIVE
    return _TOOL_POLICY.get(name, POLICY_EXCLUSIVE)


def _round_rung(specs: list[tuple]) -> list[tuple]:
    """The leftmost contiguous run of non-exclusive calls, bounded.

    DSH walks a round in model order and closes its pool at every exclusive
    call; the same walk here yields the prefix rung, and a rung shorter than
    two is no concurrency at all. Everything past a barrier - and everything
    past the concurrency cap - is left to the serial loop in its model
    position, which is where the ordering guarantee lives. An identical call
    closes the rung as well, at the position its twin opened: two workers
    running one call at once is the failure the serial loop's repeat guard
    exists to prevent, so the twin is answered there, after the group lands.
    """
    if len(specs) < 2:
        return []
    cap = config.parallel_calls()
    rung: list[tuple] = []
    seen: set = set()
    for spec in specs:
        identity = (spec[1], _call_identity(spec[2] or {}))
        if identity in seen or tool_policy(spec[1], spec[2]) == POLICY_EXCLUSIVE:
            break
        seen.add(identity)
        rung.append(spec)
        if len(rung) >= cap:
            break
    return rung if len(rung) > 1 else []


# ── image offload during a fold ────────────────────────────────────────────
# An image in the folded region is the largest thing the fold touches and the
# only one it destroys. A pasted screenshot is a megabyte of base64, which is a
# third of a small window, and when the summariser swept it the picture was gone:
# the note said "the user showed a diagram", and nothing on disk said where the
# diagram had been.
#
# So the fold writes the bytes out first and leaves a reference in their place, in
# the row's own position. The reference is what the summariser reads, so the
# handover note names a path instead of describing a ghost, and the person can
# re-attach the file from where it went. Only the folded region is touched: a
# tail image stays exactly where it is, because the model is still looking at it.
#
# Appended at the file's end because every line above is cited by number in the
# documentation; `compact_messages` resolves the name at call time.

# A decoded image bigger than this is not written: the offload exists to keep
# history recoverable, not to let one paste fill the disk.
OFFLOAD_MAX_BYTES = 20 * 1024 * 1024
# How many offload folders are kept, and how long their contents live. The fold
# is the only writer, so this is the same bounded-retention rule the spool uses.
OFFLOAD_KEEP_DIRS = 40
OFFLOAD_KEEP_S = 7 * 24 * 3600.0

_DATA_URL = re.compile(r"^data:([^;,]+)(?:;base64)?,(.*)$", re.S)
_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
        "image/gif": ".gif", "image/svg+xml": ".svg", "image/bmp": ".bmp"}


def _offload_dir(session: str) -> Path:
    """One session's offload folder, resolved per call like every state path."""
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", str(session or ""))[:64] or "none"
    return config.OFFLOAD_DIR / safe


def offload_images(rows: list[dict], session: str) -> tuple[int, list[str], str]:
    """Move the images in `rows` to disk, leaving a reference in each one's place.

    Returns (count written, paths, error). A row whose bytes cannot be decoded or
    written keeps its image part exactly as it was: the fold proceeds as it did
    before this existed, and the failure is reported rather than hidden. The
    caller turns that into a notify; it must never turn into a lost compaction.
    """
    import base64
    written: list[str] = []
    error = ""
    target_dir = None
    for ri, msg in enumerate(rows or []):
        parts = msg.get("content")
        if not isinstance(parts, list):
            continue
        changed = False
        for pi, part in enumerate(parts):
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            url = str(((part.get("image_url") or {}).get("url")) or part.get("url") or "")
            m = _DATA_URL.match(url)
            if not m:
                continue                      # a remote URL costs nothing to keep
            mime, payload = m.group(1), m.group(2)
            try:
                raw = base64.b64decode(payload, validate=False)
            except Exception:  # noqa: BLE001 - not base64: leave the part alone
                error = error or "an image was not base64 and stayed in the fold"
                continue
            if not raw:
                # Nothing to keep, and nothing to write: the reference still has
                # to say what stood there, or the note describes a picture that
                # left no trace at all.
                parts[pi] = {"type": "text", "text": "[image removed: it was empty]"}
                changed = True
                written.append("")
                continue
            if len(raw) > OFFLOAD_MAX_BYTES:
                error = error or (f"an image of {len(raw)} bytes is past the offload "
                                  "ceiling and stayed in the fold")
                continue
            try:
                if target_dir is None:
                    target_dir = _offload_dir(session)
                    target_dir.mkdir(parents=True, exist_ok=True)
                name = f"r{ri}-{pi}{_EXT.get(mime.lower(), '.bin')}"
                path = target_dir / name
                path.write_bytes(raw)
                rel = _rel(path, None, session or "")
                parts[pi] = {"type": "text",
                             "text": (f"[image offloaded to {rel} ({mime}, "
                                      f"{len(raw)} bytes) - re-attach it from there if "
                                      "it is needed again]")}
                changed = True
                written.append(rel)
            except OSError as e:
                error = error or f"could not write an offload: {e}"
        if changed:
            msg["content"] = parts
    if written:
        _prune_offloads()
    # `written` counts the image parts that no longer carry base64, which includes
    # an empty one that had nowhere to go; only the real files are named.
    return len(written), [p for p in written if p], error


def _prune_offloads() -> None:
    """Keep the offload store bounded: newest folders only, newest contents only."""
    try:
        dirs = [d for d in config.OFFLOAD_DIR.iterdir() if d.is_dir()]
    except OSError:
        return
    dirs.sort(key=lambda d: d.stat().st_mtime if d.exists() else 0, reverse=True)
    for old in dirs[OFFLOAD_KEEP_DIRS:]:
        try:
            for f in old.iterdir():
                f.unlink(missing_ok=True)
            old.rmdir()
        except OSError:
            continue
    now = time.time()
    for d in dirs[:OFFLOAD_KEEP_DIRS]:
        try:
            for f in d.iterdir():
                if f.is_file() and now - f.stat().st_mtime > OFFLOAD_KEEP_S:
                    f.unlink(missing_ok=True)
        except OSError:
            continue


# How many times one turn may resend a round its stream died inside. Two, because a
# provider that drops every attempt has a problem the harness cannot fix by trying a
# third time, and a turn that spent its steps retrying has none left for the work.
MAX_STREAM_RESUMES = 2
