"""Brain Surgeon: the wire transcript, shown as what it is and edited in place.

The premise is that the interesting document is not the conversation as the
person experienced it, but the list of messages a model call is about to receive:
the standing prompt, the project block, the per-step guidance the harness injects
for that step only, the memory listing, the raw tool results, the tool schemas
beside it. `session_runtime._live_view` builds that list from the record the same
way a turn does, so the panel and the next call are reading one source rather than
two renderings of it.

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

# Nothing here is armed, gated or timed. The transcript this module describes is the
# session's own, and an edit of it is a write to the session, so the only state a
# session carries about Brain Surgeon is which generated blocks the person overrode:
# `brain_pins` (text to use instead of the harness's) and `brain_muted` (a block to
# stop injecting). Both live on the record, because both outlive the turn that set
# them.

# The blocks the harness composes rather than stores. These have no record row to
# write to, so an edit of one becomes a pin and a deletion becomes a mute.
PINNABLE = ("standing", "instructions", "guidance", "narration", "tasks", "late")

# Roles a person may put in the list. A new row of any of these is turn-scoped: it
# goes to the model now, and inventing a transcript row that no turn produced is not
# something this panel does.
ADDABLE_ROLES = ("system", "user", "assistant", "tool")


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
        kind = kinds[i] if i < len(kinds) else "stored"
        who = src[i] if i < len(src) else None
        rows.append({
            "i": i,
            # The handle an edit comes back with. A record row names itself by its
            # id; a block the harness generates has no row to name, so it names
            # itself by kind, and `#` is what tells the two apart. Plain text echoes
            # this after the role, which is the only reason a re-typed marker can be
            # trusted to land on the row it came from.
            "key": str(who) if who else ("#" + str(kind) if kind else None),
            "role": str(row.get("role") or ""),
            "kind": kind,
            "src": who,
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
        # A fingerprint of which rows this view described. An edit that arrives
        # against a transcript that has moved on is refused rather than applied,
        # because a row the person never saw must not be deleted by their save.
        "stamp": _stamp(rows),
        "messages_tokens": total, "tools_tokens": sum(t["tokens"] for t in tool_rows),
        "budget": int(budget or 0), "count": len(rows),
    }


def _stamp(rows: list) -> str:
    """Which rows a view described, cheaply. Order counts: it is the transcript."""
    return ":".join(f"{r.get('key') or r.get('i')}|{len(str(r.get('content') or ''))}"
                    for r in rows)


def key_of(row: dict | None):
    """The identity an edited row is addressed by."""
    if not isinstance(row, dict):
        return None
    for k in ("key", "src"):
        v = row.get(k)
        if v:
            return str(v)
    return None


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
    """Turn an edited transcript into the three things an edit can mean.

    Returns ``{"live": [...], "writes": [...], "pins": {...}, "muted": [...],
    "errors": [...]}``.

    ``live`` is the list the loop continues from, so the rest of the turn and the
    next call use what the person left there. ``writes`` are ``{"mid": ...}``
    intents for the record; the parent validates them against the row it owns,
    because the record is not this module's to interpret.

    Rows are addressed by identity, not by position: a panel that is showing an
    older view cannot land its edit on a row that has since moved. An identity that
    matches nothing is an error, and the caller applies nothing. Position is used
    only for a row that carries no identity at all, which is a row the view itself
    handed over with no id to use - a session predating record ids.
    """
    snap_rows = [r for r in (snapshot or {}).get("rows", []) if isinstance(r, dict)]
    rows_by_key = {key_of(r): r for r in snap_rows if key_of(r)}
    rows_by_i = {r.get("i"): r for r in snap_rows}
    by_mid = {m.get("mid"): m for m in (record or [])
              if isinstance(m, dict) and m.get("mid")}
    by_kind = {(r.get("kind")): r for r in snap_rows if not r.get("src") and r.get("kind")}
    live, writes, pins, muted, errors = [], [], {}, [], []
    seen, seen_keys = set(), set()

    for n, raw in enumerate(edited or []):
        if not isinstance(raw, dict):
            errors.append(f"row {n}: not an object")
            continue
        key = key_of(raw)
        if key and key.startswith("#"):
            kind = key[1:]
            base = by_kind.get(kind)
            if base is None:
                errors.append(f"row {n}: {kind} is not a block this call builds")
                continue
            src = None
        elif key:
            base = rows_by_key.get(key)
            if base is None:
                # Not in the list the panel was shown, but still a row of the
                # session: an edit of it is honoured, and it is not added back to
                # the call, which left that row out for its own reasons.
                if _lookup(key.partition("#")[0], by_mid, record) is None:
                    errors.append(f"row {n}: {key} is not in this transcript")
                    continue
                src, base = key, None
            else:
                src = str(base.get("src") or key)
        else:
            base = rows_by_i.get(raw.get("i"))
            src = (base or {}).get("src")
        if base is not None:
            seen.add(base.get("i"))
            seen_keys.add(key_of(base) or base.get("i"))

        role = str(raw.get("role") or (base or {}).get("role") or "").strip()
        if role not in ADDABLE_ROLES:
            errors.append(f"row {n}: unsupported role {role!r}")
            continue
        content = raw.get("content")
        content = "" if content is None else (
            content if isinstance(content, str) else str(content))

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

        # "mid#call_id" addresses one tool result inside a record row; a bare "mid"
        # addresses the row's own text.
        mid, _, call_id = str(src or "").partition("#")
        original = _lookup(mid, by_mid, record) if mid else None
        if original is not None and call_id:
            slot = next((x for x in (original.get("tools") or [])
                         if isinstance(x, dict) and str(x.get("id")) == call_id), None)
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
            if base is not None and content != str(original.get("content") or ""):
                writes.append({"mid": src, "content": content})
        elif src is None and base is not None:
            if content != (base.get("content") or ""):
                pins[base.get("kind")] = content
        live.append(row)

    for i, row in enumerate(snap_rows):
        handle = key_of(row) or i
        if handle in seen_keys or i in seen:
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
        original = _lookup(mid, by_mid, record) if mid else None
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
