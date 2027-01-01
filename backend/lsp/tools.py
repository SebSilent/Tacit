"""The four language-server tools, and the gate that decides they exist.

These schemas are **appended at request time**, never added to
``agent.TOOLS``: a capability whose absence is free has to cost nothing when it
is absent, and the published per-profile figures are measured from the registry.
The same rule already governs the MCP helper tools and the activated MCP schemas
(`backend/agent.py:1205-1223`). So with `lsp` off, or with `~/.tacit/lsp.json`
absent, none of this reaches the model and the cost table stays true.

Lines are 1-based here, because that is what `read_file` shows the model and the
protocol is 0-based underneath; the conversion happens once, in this file.
"""

from __future__ import annotations

from .. import config
from . import manager

# One place says whether the surface is open at all. Both halves must hold: the
# person switched it on, and a server is actually named.
LSP_TOOL_NAMES = ("lsp_diagnostics", "lsp_definition", "lsp_references", "lsp_hover")


def available() -> bool:
    try:
        return bool(config.lsp_enabled() and manager.configured())
    except Exception:  # noqa: BLE001 - a broken config file is no config
        return False


def _fn(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
_I = {"type": "integer"}

SCHEMAS = [
    _fn("lsp_diagnostics",
        "Ask the configured language server what it thinks of one file right now: "
        "syntax and type errors with their line numbers, or a plain statement that "
        "the server said nothing. Stronger than running the file, and cheaper than "
        "a test suite, when the question is 'is this even valid'.",
        {"path": _S}, ["path"]),
    _fn("lsp_definition",
        "Where the symbol at a position is defined. path plus 1-based line and the "
        "character within that line (the numbers read_file shows).",
        {"path": _S, "line": _I, "character": _I}, ["path", "line", "character"]),
    _fn("lsp_references",
        "Every place a symbol is used, according to the language server. Same "
        "position shape as lsp_definition; more honest than a text grep, because it "
        "knows which matches are the identifier.",
        {"path": _S, "line": _I, "character": _I}, ["path", "line", "character"]),
    _fn("lsp_hover",
        "The documentation and inferred type the server reports for a position. "
        "Use it instead of guessing a signature.",
        {"path": _S, "line": _I, "character": _I}, ["path", "line", "character"]),
]


def schemas() -> list[dict]:
    return [dict(s) for s in SCHEMAS]


def extra_schemas(readonly: bool = False) -> list[dict]:
    """The schemas to append to a request, or none.

    `readonly` does not remove them: all four are pure reads of a file the agent
    can already read, which is exactly what a read-only caller is limited to.
    Anything that ever mutates stays out of this list.
    """
    return schemas() if available() else []


def _pos(args: dict) -> tuple[int, int]:
    line = int(args.get("line") or 1)
    char = int(args.get("character") or 0)
    return max(1, line) - 1, max(0, char)


def _root(ctx: dict | None) -> str | None:
    return (ctx or {}).get("project") or None


# How many files and how many lines the stop gate is allowed to name. Upstream
# bounds this at three notes for the same reason: past that the verdict stops
# informing the answer and starts being the answer.
GATE_FILES = 3
GATE_LINES = 6


def note_write(path: str, root: str | None = None) -> dict | None:
    """Tell the owning server about a write, and return the card's fact.

    None when no server owns the file, which is the common case and costs
    nothing. Otherwise the verdict the server has already sent, or `pending`:
    the write happened a moment ago and the answer is on its way. The card says
    which of the two it is, because "the server has not answered yet" and "the
    server found nothing wrong" must never share a line.
    """
    if not available() or not manager.language_for(path):
        return None
    manager.note_write(path, root)
    return manager.peek(path)


def fact_line(fact: dict | None) -> str:
    """One short line for the tool card, or '' when there is nothing to say.

    `pending` and `unasked` are the two states a card must be able to show: a
    write that landed a moment ago has no verdict yet, and a card that says
    nothing about it reads as a clean bill from a server that never gave one.
    """
    if not fact:
        return ""
    state = fact.get("state")
    if state == "pending":
        return "language server: verdict pending"
    if state == "unasked":
        return "language server: not asked yet"
    if state == "clean":
        return "language server: no problems reported"
    bits = []
    if fact.get("errors"):
        bits.append(f"{fact['errors']} error" + ("s" if fact["errors"] > 1 else ""))
    if fact.get("warnings"):
        bits.append(f"{fact['warnings']} warning" + ("s" if fact["warnings"] > 1 else ""))
    first = fact.get("first") or {}
    where = f" at line {first['line']}" if first.get("line") else ""
    return "language server: " + (", ".join(bits) or "report") + where


def gate(paths, root: str | None = None) -> str:
    """The stop gate's note: what the servers say about the files this turn wrote.

    Empty string when there is nothing to say - no server, no owned files, and
    every owned file clean. Otherwise a short briefing that rides the closing
    call the turn was going to make anyway: the gate does not buy a new round,
    it makes the last one honest.
    """
    if not available():
        return ""
    owned = [p for p in (paths or []) if manager.language_for(p)]
    if not owned:
        return ""
    try:
        verdicts = manager.settle(owned, root=root)
    except Exception:  # noqa: BLE001 - a dead server is a missing verdict, not a crash
        return ""
    bad = [v for v in verdicts if v["state"] in ("errors", "warnings")]
    quiet = [v for v in verdicts if v["state"] == "silent"]
    if not bad and not quiet:
        return ""
    lines = ["Language-server verdicts on the files this turn wrote:"]
    for v in bad[:GATE_FILES]:
        for d in (v.get("items") or [])[:GATE_LINES]:
            lines.append(f"- {v['path']} line {d['line']} {d['severity']}: {d['message']}")
    if quiet:
        lines.append("- no verdict arrived for: "
                     + ", ".join(str(v["path"]) for v in quiet[:GATE_FILES])
                     + " (the server was silent; that is not evidence the file works)")
    lines.append("Fix what you can before you answer, or say plainly that these remain.")
    return "\n".join(lines)


def run(name: str, args: dict, ctx: dict | None = None) -> str:
    """One tool call, as a string the model reads. Errors say ERROR: so the
    loop's own text rule marks the card failed."""
    if not available():
        return ("ERROR: language servers are not available here; the switch is off "
                "or ~/.tacit/lsp.json names no server")
    path = str((args or {}).get("path") or "").strip()
    if not path:
        return "ERROR: path required"
    root = _root(ctx)
    if name == "lsp_diagnostics":
        res = manager.diagnostics(path, root=root)
        if not res.get("ok"):
            return f"ERROR: {res.get('error') or 'no verdict'}"
        items = res.get("items") or []
        if res.get("state") == "silent":
            # Silence is not a pass, and the model must not read it as one.
            return (f"the language server returned no verdict for {path} within "
                    f"{config.lsp_wait()}s; that is not evidence the file is clean")
        if not items:
            return f"{path}: the language server reports no problems"
        lines = [f"{path}: {len(items)} diagnostic(s)"]
        lines += [f"  L{d['line']} {d['severity']}: {d['message']}"
                  + (f" [{d['source']}]" if d.get("source") else "") for d in items]
        return "\n".join(lines)
    line, char = _pos(args)
    if name == "lsp_definition":
        res = manager.definition(path, line, char, root=root)
    elif name == "lsp_references":
        res = manager.references(path, line, char, root=root)
    elif name == "lsp_hover":
        res = manager.hover(path, line, char, root=root)
    else:
        return f"ERROR: unknown language-server tool '{name}'"
    if not res.get("ok"):
        return f"ERROR: {res.get('error') or 'the server refused'}"
    if name == "lsp_hover":
        body = (res.get("contents") or "").strip()
        return body or f"the server reported nothing at {path}:{line + 1}:{char}"
    targets = res.get("targets") or []
    if not targets:
        return f"the server found no {name.split('_', 1)[1]} for {path}:{line + 1}:{char}"
    return "\n".join(f"{t['path']}:{t['line']}:{t['character']}" for t in targets)
