"""Which language servers exist here, and what they say about one file.

The configuration is one plain JSON file (`~/.tacit/lsp.json`):

    {"servers": {
       "python": {"command": ["pyright-langserver", "--stdio"],
                  "extensions": [".py"], "languageId": "python"},
       "rust":   {"command": ["rust-analyzer"],
                  "extensions": [".rs"],  "languageId": "rust"}}}

Tacit ships no servers and installs none: the deployments supply their own
language servers and name them here (`SAFETY`-shaped honesty - if it is not
configured, the verdict does not exist, and the harness says so). With the file
absent or empty, nothing in this module runs: no schema is offered to the model,
no process is spawned, and the turn's stop gate is inert.

Two rules the upstream projects learned the hard way and this module inherits:

- **A URI round-trips its own casing.** On Windows `file:///c%3A/x/y.py` and
  `file:///C%3A/x/y.py` are the same path to the OS and different strings to a
  server, and a server that does not recognise the URI it was sent reports
  nothing at all. So the URI is built once, kept with the document, and sent
  back exactly as it was made.
- **Silence is not a pass.** Diagnostics are pushed when the server gets to
  them. A wait that times out yields "no verdict", never an empty list read as
  clean.
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path

from .. import config
from .client import LspClient, LspError

_LOCK = threading.Lock()
_clients: dict[str, LspClient] = {}
_failures: dict[str, tuple[str, float]] = {}     # language -> (reason, when)
_opened: dict[str, set[str]] = {}                # language -> uris already sent
_uris: dict[str, str] = {}                       # path -> the uri we minted
_RETRY_AFTER = 30.0                              # a dead server is retried slowly

# What a diagnostic's severity number means in the protocol.
SEVERITY = {1: "error", 2: "warning", 3: "info", 4: "hint"}


def servers() -> dict:
    """The configured servers, or {} when there are none. Never raises."""
    try:
        raw = config.read_json(config.LSP_FILE, {})
    except Exception:  # noqa: BLE001 - a broken config file is no config
        return {}
    rows = (raw or {}).get("servers") if isinstance(raw, dict) else None
    if not isinstance(rows, dict):
        return {}
    out = {}
    for lang, spec in rows.items():
        if not isinstance(spec, dict):
            continue
        cmd = spec.get("command")
        cmd = [str(c) for c in cmd] if isinstance(cmd, (list, tuple)) else \
            ([str(c)] if isinstance(cmd, str) and cmd.strip() else [])
        if not cmd:
            continue
        out[str(lang)] = {
            "command": cmd,
            "languageId": str(spec.get("languageId") or str(lang)),
            "extensions": [str(e).lower() if str(e).startswith(".") else "." + str(e).lower()
                           for e in (spec.get("extensions") or [])],
        }
    return out


def configured() -> bool:
    return bool(servers())


def language_for(path: str) -> str:
    """Which configured server owns this file, by extension. '' when none does."""
    suffix = Path(str(path or "")).suffix.lower()
    if not suffix:
        return ""
    for lang, spec in servers().items():
        if suffix in spec["extensions"]:
            return lang
    return ""


def path_to_uri(s: str) -> str:
    """The string-level conversion, with no filesystem touched.

    Split out because the case that broke upstream - a Windows drive letter
    reaching a server in the wrong casing, so the server silently reports
    nothing about a file it does not recognise as its own - has to be testable
    from a Linux box, and `resolve()` would eat the shape before it got here.

    Percent-encoding the colon is what the spec shows (`file:///C%3A/...`); the
    letter's case is whatever the path had, and it is kept, because a server
    compares strings before it compares files.
    """
    s = str(s or "").replace("\\", "/")
    if not s.startswith("/"):
        # Windows: `C:/x` becomes `/C:/x`, the shape the spec's examples use.
        s = "/" + s
    s = s.replace(" ", "%20")
    s = re.sub(r"^(/[A-Za-z]):", r"\1%3A", s)
    return "file://" + s


def to_uri(path: str | Path, root: str | None = None) -> str:
    """A file URI for a path on this machine, absolute and resolved first."""
    p = Path(str(path))
    if not p.is_absolute():
        p = Path(root or os.getcwd()) / p
    try:
        p = p.resolve(strict=False)
    except OSError:
        pass
    return path_to_uri(str(p))


def from_uri(uri: str) -> str:
    """The path a URI we minted came from, casing intact."""
    if not uri.startswith("file://"):
        return str(uri or "")
    body = uri[len("file://"):]
    body = re.sub(r"%3A", ":", body, flags=re.I)
    body = body.replace("%20", " ")
    from urllib.parse import unquote
    body = unquote(body)
    if re.match(r"^/[A-Za-z]:", body):
        body = body[1:]
    return body.replace("/", os.sep)


def _client(lang: str, root: str | None) -> LspClient:
    """The running client for one language, started on first use.

    A failed start is remembered for `_RETRY_AFTER` seconds rather than retried
    on every call: a missing binary is a fact about this machine, and paying a
    fresh spawn attempt per tool call would make a broken config slower than a
    working one.
    """
    spec = servers().get(lang)
    if spec is None:
        raise LspError(f"no language server configured for '{lang}'")
    with _LOCK:
        fail = _failures.get(lang)
        if fail and time.time() - fail[1] < _RETRY_AFTER:
            raise LspError(fail[0])
        c = _clients.get(lang)
        if c is not None and c.alive():
            return c
        if c is not None:
            c.stop()
            _clients.pop(lang, None)
    root = str(root or os.getcwd())
    client = LspClient(spec["command"], cwd=root,
                       timeout=float(config.lsp_timeout()))
    try:
        client.start(to_uri(root))
    except LspError as e:
        # A half-started server is still a running process: stopping it here is
        # what keeps a broken binary from leaving one child per attempt behind.
        client.stop()
        with _LOCK:
            _failures[lang] = (str(e), time.time())
        raise
    with _LOCK:
        _clients[lang] = client
        _opened.setdefault(lang, set())
        _failures.pop(lang, None)
    return client


def _open_doc(client: LspClient, lang: str, path: str | Path, root: str | None,
              text: str | None = None) -> str:
    """Send the document if this server has not seen it; return its URI."""
    uri = _uris.get(str(path)) or to_uri(path, root)
    _uris[str(path)] = uri
    with _LOCK:
        seen = _opened.setdefault(lang, set())
        fresh = uri not in seen
        seen.add(uri)
    if text is None:
        try:
            text = Path(str(path)).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return uri
    if fresh:
        client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": spec_language(lang),
            "version": 1, "text": text}})
    else:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": int(time.time() * 1000) % 10**9},
            "contentChanges": [{"text": text}]})
    return uri


def spec_language(lang: str) -> str:
    spec = servers().get(lang)
    return (spec or {}).get("languageId") or lang


def touch(path: str, root: str | None = None) -> None:
    """Re-send a document the server has open, so its diagnostics are current.

    Called after a write lands. Quiet by design: an edit that a server cannot be
    told about is a missing verdict later, not an error now.
    """
    if not config.lsp_enabled():
        return
    lang = language_for(path)
    if not lang:
        return
    try:
        client = _client(lang, root)
        _open_doc(client, lang, path, root)
    except (LspError, OSError):
        return


def diagnostics(path: str, wait: float | None = None,
                root: str | None = None) -> dict:
    """What the server says about one file right now.

    Returns {"ok": True, "path", "uri", "state": "reported"|"silent",
    "items": [...]} or {"ok": False, "error": ...}. `state: silent` is the honest
    answer when the server had nothing to push inside the wait: it is not a pass.
    """
    if not config.lsp_enabled():
        return {"ok": False, "error": "language servers are off (TACIT_LSP)"}
    lang = language_for(path)
    if not lang:
        return {"ok": False, "error": f"no server configured for {Path(str(path)).suffix or 'this file'}"}
    try:
        client = _client(lang, root)
        uri = _open_doc(client, lang, path, root)
    except (LspError, OSError) as e:
        return {"ok": False, "error": str(e)}
    budget = float(wait if wait is not None else config.lsp_wait())
    got = client.wait_for("textDocument/publishDiagnostics", budget)
    if not client.alive():
        # A server that died mid-question is a broken capability, not a file
        # with nothing wrong with it. Silence from a live server means "no
        # verdict arrived"; this means "there was nobody left to ask", and the
        # two must not reach the model in the same words.
        client.stop()
        with _LOCK:
            _clients.pop(lang, None)
            _failures[lang] = (client.dead_reason or "the server stopped", time.time())
        return {"ok": False, "error": client.dead_reason or "the server stopped"}
    mine = next((p for p in got if str(p.get("uri", "")).split("#")[0] == uri), None)
    if mine is None and got:
        mine = got[-1]
    if mine is None:
        return {"ok": True, "path": str(path), "uri": uri, "state": "silent", "items": []}
    items = []
    for d in (mine.get("diagnostics") or [])[:40]:
        rng = ((d.get("range") or {}).get("start") or {})
        items.append({"severity": SEVERITY.get(d.get("severity"), "report"),
                      "line": int(rng.get("line", -1)) + 1,
                      "message": str(d.get("message") or "").strip()[:400],
                      "source": d.get("source") or ""})
    return {"ok": True, "path": str(path), "uri": uri, "state": "reported",
            "items": items}


def _position_call(method: str, path: str, line: int, char: int,
                   root: str | None, params_extra: dict | None = None):
    if not config.lsp_enabled():
        raise LspError("language servers are off (TACIT_LSP)")
    lang = language_for(path)
    if not lang:
        raise LspError(f"no server configured for {Path(str(path)).suffix or 'this file'}")
    client = _client(lang, root)
    uri = _open_doc(client, lang, path, root)
    pos = {"line": max(0, int(line or 0)), "character": max(0, int(char or 0))}
    params = {"textDocument": {"uri": uri}, "position": pos,
              **(params_extra or {})}
    return client.request(f"textDocument/{method}", params)


def definition(path: str, line: int, char: int, root: str | None = None) -> dict:
    try:
        res = _position_call("definition", path, line, char, root)
    except LspError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "targets": _locations(res)}


def references(path: str, line: int, char: int, root: str | None = None) -> dict:
    try:
        res = _position_call("references", path, line, char, root,
                             {"context": {"includeDeclaration": True}})
    except LspError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "targets": _locations(res)}


def hover(path: str, line: int, char: int, root: str | None = None) -> dict:
    try:
        res = _position_call("hover", path, line, char, root)
    except LspError as e:
        return {"ok": False, "error": str(e)}
    if not res:
        return {"ok": True, "contents": ""}
    contents = res.get("contents")
    if isinstance(contents, dict):
        contents = contents.get("value") or ""
    elif isinstance(contents, list):
        contents = "\n".join(str(c.get("value") if isinstance(c, dict) else c)
                             for c in contents)
    return {"ok": True, "contents": str(contents)[:2000]}


def _locations(res) -> list[dict]:
    out = []
    for item in (res if isinstance(res, list) else [res] if res else []):
        if not isinstance(item, dict):
            continue
        target = item.get("location") or item
        rng = ((target.get("range") or {}).get("start") or {})
        uri = str(target.get("uri") or item.get("uri") or "")
        out.append({"path": from_uri(uri) if uri else "",
                    "line": int(rng.get("line", -1)) + 1,
                    "character": int(rng.get("character", -1))})
    return out[:50]


# Verdicts the servers have pushed, and the files still owed one. A write marks
# a file dirty; a pushed verdict clears it. Without the dirty set a turn could
# read a stale verdict as a fresh one and call a broken file clean.
_latest: dict[str, list[dict]] = {}
_dirty: set[str] = set()


def _drain() -> None:
    """Move every pushed diagnostics notification into the cache."""
    with _LOCK:
        clients = list(_clients.items())
    for lang, client in clients:
        if not client.alive():
            continue
        for params in client.take_notifications("textDocument/publishDiagnostics"):
            uri = str(params.get("uri") or "")
            if not uri:
                continue
            items = []
            for d in (params.get("diagnostics") or [])[:40]:
                rng = ((d.get("range") or {}).get("start") or {})
                items.append({"severity": SEVERITY.get(d.get("severity"), "report"),
                              "line": int(rng.get("line", -1)) + 1,
                              "message": str(d.get("message") or "").strip()[:400],
                              "source": d.get("source") or ""})
            _latest[uri] = items


def note_write(path: str, root: str | None = None) -> None:
    """A file just changed on disk: re-send it and mark it owed a verdict.

    Never waits, never raises. A write that a server could not be told about is
    a missing verdict at the stop gate later, which the gate reports as silence;
    it is never a reason to fail the write that already landed.
    """
    if not config.lsp_enabled():
        return
    lang = language_for(path)
    if not lang:
        return
    try:
        client = _client(lang, root)
        uri = _open_doc(client, lang, path, root)
        _dirty.add(uri)
        _uris[str(path)] = uri
    except (LspError, OSError):
        return


def peek(path: str) -> dict | None:
    """What the server last said about a file, without waiting for anything.

    Returns None when no server owns the file - the ordinary case, and it costs
    the caller nothing. Otherwise `state` is `pending` (the file was written and
    the verdict has not arrived yet), `clean`, `errors`, `warnings`, or
    `unasked` (nothing has been sent about it yet). `pending` is the honest
    answer immediately after a write, and it is worded that way so a card cannot
    be read as a pass the server has not given yet.
    """
    lang = language_for(path)
    if not lang:
        return None
    uri = _uris.get(str(path))
    if uri is None:
        return {"state": "unasked", "path": str(path)}
    with _LOCK:
        if uri in _dirty:
            return {"state": "pending", "path": str(path)}
        items = _latest.get(uri)
    if items is None:
        return {"state": "unasked", "path": str(path)}
    errs = [d for d in items if d["severity"] == "error"]
    warns = [d for d in items if d["severity"] == "warning"]
    return {"state": "errors" if errs else "warnings" if warns else "clean",
            "path": str(path), "errors": len(errs), "warnings": len(warns),
            "first": (errs or warns or items or [{}])[0]}


def settle(paths, wait: float | None = None, root: str | None = None) -> list[dict]:
    """Collect the verdicts owed for these files, waiting only while they are owed.

    Returns one entry per file that a server owns: `state` is `clean` (a verdict
    with nothing in it), `errors` (a verdict with at least one error), `warnings`
    or `silent` (nothing arrived inside the budget). `silent` is the answer the
    caller must not read as a pass, and the wording says so.
    """
    if not config.lsp_enabled():
        return []
    wanted: dict[str, str] = {}
    for path in paths or []:
        uri = _uris.get(str(path))
        if uri is None and str(path) in _dirty:
            uri = str(path)
        if uri is None:
            lang = language_for(path)
            if not lang:
                continue
            try:
                uri = to_uri(path, root)
            except OSError:
                continue
        wanted[uri] = str(path)
    if not wanted:
        return []
    budget = float(wait if wait is not None else config.lsp_wait())
    deadline = time.time() + max(0.0, budget)
    while True:
        _drain()
        if not any(uri in _dirty for uri in wanted) or time.time() >= deadline:
            break
        time.sleep(0.05)
    _drain()
    out = []
    for uri, path in wanted.items():
        with _LOCK:
            items = _latest.get(uri)
            owed = uri in _dirty
            _dirty.discard(uri)
        if items is None:
            out.append({"path": path, "state": "silent", "items": []})
            continue
        errs = [d for d in items if d["severity"] == "error"]
        warns = [d for d in items if d["severity"] == "warning"]
        state = ("errors" if errs else "warnings" if warns else "clean")
        out.append({"path": path, "state": state, "items": items,
                    "errors": errs, "fresh": not owed})
    return out


def status() -> dict:
    """What is configured, what is running, and what failed to start."""
    with _LOCK:
        return {"enabled": bool(config.lsp_enabled()),
                "configured": sorted(servers()),
                "running": sorted(lang for lang, c in _clients.items() if c.alive()),
                "failed": {lang: reason for lang, (reason, _) in _failures.items()}}


def shutdown_all() -> None:
    """Stop every server and drop everything this module remembers.

    Called on server shutdown, and the tests' only way back to a clean slate:
    the failure backoff, the URI cache and the owed-verdict set all outlive one
    request by design, so without this a stopped server would still look broken
    to the next caller.
    """
    with _LOCK:
        clients = list(_clients.values())
        _clients.clear()
        _opened.clear()
        _failures.clear()
        _latest.clear()
        _uris.clear()
    _dirty.clear()
    for c in clients:
        c.stop()
