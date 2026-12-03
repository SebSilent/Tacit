"""Brain Surgeon: the wire transcript, shown as what it is and edited in place.

The premise is that the interesting document is not the conversation as the
person experienced it, but the list of messages a model call is about to receive:
the standing prompt, the project block, the per-step guidance the harness injects
for that step only, the memory listing, the raw tool results, the tool schemas
beside it. Nothing here reconstructs that list - the loop hands over the object it
was about to send, and the panel shows exactly that.

An edit changes the transcript by *identity*, not by position. Each wire row that
came from the session record carries that row's `mid` (backend/store.py), so an
edit names the message it changed and cannot land on a different one because the
conversation grew in the meantime. The parent applies the write to the record - it
is the only thing that owns the record - and the interface follows the record,
which is why an edit here is visible in the main window and is what the next turn
is built from. There is no second copy to reconcile.

One distinction cannot be edited away, and pretending otherwise would be the bug.
Some rows are not stored anywhere: the standing prompt is rendered from settings
every turn, the guidance block is composed for one step. Editing those *is* an
edit to what the model sees next, and to make it survive the turn it becomes a
pin: the harness stops regenerating that block and uses the person's text instead.
Deleting one mutes it. Both are shown as such in the panel, so nobody is left
wondering why a change to a generated row kept working.

Refusals, and why they are errors rather than silent drops: a stored assistant row
owns its tool calls, so its role cannot change and it cannot be deleted from here
without orphaning results the provider will reject. That deletion belongs to the
transcript, where it is a deliberate act on a turn of work.
"""

from __future__ import annotations

import json

# Two states. `off` sends without asking. `hold` stops a call until the person
# answers the panel. There is no third mode that keeps copies: one list exists,
# the session transcript, and the panel reads and edits that.
MODES = ("off", "hold")
DEFAULT_MODE = "off"

# Names an older panel or a saved session may still carry. They all mean the same
# thing now, because the distinction between them was only ever about copies.
_LEGACY = {"review": "hold", "log": "hold", "on": "hold", "record": "off"}

# Kinds the harness generates per turn or per step. An edit to one of these is a
# pin, because there is no record row to write to.
PINNABLE = ("standing", "instructions", "guidance", "narration", "tasks", "late")

# Roles a reviewer may put in the list. A new row of any of these is turn-scoped:
# it goes to the model now, and inventing a transcript row that no turn produced
# is not something this panel does.
ADDABLE_ROLES = ("system", "user", "assistant", "tool")

def normalize(raw) -> str:
    """off or hold. Unknown and legacy names resolve to one of the two."""
    name = str(raw or "").strip().lower()
    name = _LEGACY.get(name, name)
    return name if name in MODES else DEFAULT_MODE


def mode_of(rec: dict | None) -> str:
    """The mode stored on a session record."""
    return normalize((rec or {}).get("brain"))


def _tokens(text) -> int:
    from . import tokens as token_mod
    return token_mod.estimate_tokens(text)


def view(*, wire: list[dict], kinds: list, src: list, tools: list | None,
         ref: str | None = "", step: int = 0, call: int = 0, budget: int = 0) -> dict:
    """The list itself, described for the panel.

    Nothing is stored, copied aside or kept for later: this is a rendering of the
    message list as it stands, so the interface can show role, provenance, length
    and the record row behind each entry. `describe` was the old name and the old
    idea, which was a snapshot log; the log is gone.
    """
    rows, total = [], 0
    for i, row in enumerate(wire or []):
        tokens = _tokens(row.get("content"))
        total += tokens
        rows.append({
            "i": i,
            "role": str(row.get("role") or ""),
            "kind": kinds[i] if i < len(kinds) else "stored",
            "src": src[i] if i < len(src) else None,
            "content": "" if row.get("content") is None else str(row.get("content")),
            "reasoning": str(row.get("reasoning_content") or ""),
            "tool_call_id": str(row.get("tool_call_id") or ""),
            "tool_calls": [
                {"id": str(c.get("id") or ""),
                 "name": str(((c or {}).get("function") or {}).get("name") or ""),
                 "arguments": str(((c or {}).get("function") or {}).get("arguments") or "")}
                for c in (row.get("tool_calls") or []) if isinstance(c, dict)],
            "tokens": tokens,
        })
    tool_rows = [{"name": str((t or {}).get("function", {}).get("name") or ""),
                  "tokens": _tokens(json.dumps(t, ensure_ascii=False, default=str))}
                 for t in (tools or [])]
    return {
        "call": call, "step": step, "ref": ref or "", "rows": rows, "tools": tool_rows,
        "messages_tokens": total, "tools_tokens": sum(t["tokens"] for t in tool_rows),
        "budget": int(budget or 0), "count": len(rows),
    }


def _lookup(mid, by_mid: dict, record: list[dict] | None):
    """The record row an identity names, by `mid` or by position.

    Rows written before `store.append` stamped an id carry `i:<n>`, which is a
    position rather than a name. It is still the transcript row the view showed,
    and it is the only handle an old session offers, so an edit is honoured
    instead of being refused as unknown.
    """
    if not mid:
        return None
    if mid in by_mid:
        return by_mid[mid]
    if str(mid).startswith("i:"):
        try:
            n = int(str(mid)[2:])
        except ValueError:
            return None
        rows = record or []
        if 0 <= n < len(rows) and isinstance(rows[n], dict):
            return rows[n]
    return None


def patch(*, snapshot: dict, edited: list, record: list[dict] | None = None) -> dict:
    """Turn an edited snapshot into the three things an edit can mean.

    Returns ``{"live": [...], "writes": [...], "pins": {...}, "muted": [...],
    "errors": [...]}``.

    ``live`` is the list the loop continues from, so the rest of the turn and the
    next call use what the person left there. ``writes`` are ``{"mid": ...,
    "content": ...}`` intents for the record; the parent validates them against
    the row it owns, because the record is not this module's to interpret.
    """
    rows_by_i = {r.get("i"): r for r in (snapshot or {}).get("rows", [])
                 if isinstance(r, dict)}
    by_mid = {m.get("mid"): m for m in (record or []) if isinstance(m, dict) and m.get("mid")}
    live, writes, pins, muted, errors = [], [], {}, [], []
    seen = set()

    for n, raw in enumerate(edited or []):
        if not isinstance(raw, dict):
            errors.append(f"row {n}: not an object")
            continue
        base = rows_by_i.get(raw.get("i"))
        role = str(raw.get("role") or (base or {}).get("role") or "").strip()
        if role not in ADDABLE_ROLES:
            errors.append(f"row {n}: unsupported role {role!r}")
            continue
        content = raw.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            content = str(content)

        row = {"role": role, "content": content}
        if base and base.get("tool_call_id"):
            row["tool_call_id"] = base["tool_call_id"]
        if base and base.get("tool_calls"):
            row["tool_calls"] = [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in base["tool_calls"] if isinstance(c, dict) and c.get("id")]
        if base and base.get("reasoning"):
            row["reasoning_content"] = base["reasoning"]
        seen.add(raw.get("i"))

        src = (base or {}).get("src")
        kind = (base or {}).get("kind") or "new"
        # "mid#call_id" addresses one tool result inside a record row; a bare
        # "mid" addresses the row's own text.
        mid, _, call_id = str(src or "").partition("#")
        original = _lookup(mid, by_mid, record)
        if original is not None and call_id:
            slot = next((t for t in (original.get("tools") or [])
                         if isinstance(t, dict) and str(t.get("id")) == call_id), None)
            if slot is None:
                errors.append(f"row {n}: call {call_id} is not in that record row")
            elif content != str(slot.get("result") or ""):
                writes.append({"mid": mid, "tool": call_id, "content": content})
            live.append(row)
            continue
        if original is not None:
            if role != str(original.get("role") or ""):
                errors.append(f"row {n}: a stored {original.get('role')!r} row cannot become "
                              f"{role!r}; add a new row instead")
                live.append(row)
                continue
            if content != str(original.get("content") or ""):
                writes.append({"mid": src, "content": content})
        elif src is None and kind in PINNABLE and base:
            if content != (base.get("content") or ""):
                pins[kind] = content
        live.append(row)

    for i, row in rows_by_i.items():
        if i in seen:
            continue
        src, kind = row.get("src"), (row.get("kind") or "stored")
        mid, _, call_id = str(src or "").partition("#")
        if call_id:
            # A tool result cannot be dropped on its own: the provider requires an
            # answer for every call the assistant row lists.
            errors.append(f"row {i}: a tool result belongs to its turn "
                          "(delete the turn in the transcript to remove it)")
            live.append({"role": "tool", "tool_call_id": row.get("tool_call_id") or "",
                         "content": row.get("content") or ""})
            continue
        original = _lookup(mid, by_mid, record)
        if original is not None and original.get("tools"):
            errors.append(f"row {i}: a turn that ran tools stays in the record "
                          "(delete the turn in the transcript to remove it)")
            live.append({"role": str(row.get("role") or "assistant"),
                         "content": row.get("content") or ""})
        elif original is not None:
            writes.append({"mid": src, "delete": True})
        elif kind in PINNABLE:
            muted.append(kind)

    return {"live": live, "writes": writes, "pins": pins, "muted": muted,
            "errors": errors}


def block(kind: str, text: str, state: dict | None) -> str | None:
    """One generated block after pins and mutes. None means do not inject it."""
    state = state or {}
    if kind in (state.get("muted") or ()):
        return None
    return (state.get("pins") or {}).get(kind, text)


def labels(wire: list[dict], src_by_id: dict, block_kinds: dict,
           head_kinds: tuple = ("standing", "instructions")) -> tuple[list, list]:
    """(kinds, src) aligned to the outgoing list.

    Identity is what separates the two kinds of row. The loop copies record rows
    into its list, drops some of them when it windows the transcript, and builds a
    fresh dict for everything it injects - so position cannot be trusted, while
    `id()` can: a row whose object is in `block_kinds` was generated for this step,
    and one found in `src_by_id` came from a record row (or, for the leading
    entries, from the generated head of the prompt).
    """
    kinds, out_src = [], []
    for i, row in enumerate(wire or []):
        bk = block_kinds.get(id(row))
        if bk:
            kinds.append(bk)
            out_src.append(None)
            continue
        if id(row) in src_by_id:
            mid = src_by_id[id(row)]
            out_src.append(mid)
            if mid is None and i < len(head_kinds):
                kinds.append(head_kinds[i])
            else:
                kinds.append("stored" if mid else "injected")
            continue
        kinds.append("injected")
        out_src.append(None)
    return kinds, out_src
