"""The desk runtime (the last integration seam, plan §13 "Desk-only operation
is the default Bonsai path"): a Bonsai turn composed from a COMPILED DESK
instead of the legacy capsule, with the model's directive output processed
back through the pipeline and surfaced in the NEXT desk.

The seam, exactly:

1. `build_request` — compile a desk from `.mind` + the percept; the request
   is `[desk-as-system, percept-as-user]` (variant B) or
   `[desk-incl-PERCEPT-as-system]` (variant A). `memory=False` and `chat=False`
   drive the turn loop, so the loop never replays anything beyond this
   turn's own rows (the Rung-1 meter measures exactly that).
2. the turn runs through `agent.run_turn` unchanged — streaming, tool
   dispatch, cancellation, salvage and accounting are the loop's job.
3. `process_reply` — the FINAL reply is parsed for `[DIRECTIVES]`/`[DELTA]`
   blocks; each accepted directive is executed bounded (FOCUS resolves real
   refs; PERIPHERY lists stubs; ASK answers land in SCRATCH as
   `ASK-ANSWER <id> …`; WAKE is denied) and every delta goes through
   `commit_parsed_delta`, whose verdicts + conflicts the NEXT desk renders
   automatically (§4 feedback, no extra state).
4. FOCUS/PERIPHERY results persist as pending expansions (`desk.expansions`
   scratch ref list) that the compiler resolves at the head of
   EXPANDED_MEMORY next compile — the model's paging request is honoured
   under the same budget law as everything else.

Failure posture: any compile failure raises `DeskOverflow` upward — the
caller falls back to the legacy capsule path and says so (never a silent
desk-substituted-for-capsule swap).
"""

from __future__ import annotations

import json

from . import desk_compiler, mind_store
from .desk_directives import commit_parsed_delta, expand_periphery, \
    expand_ref, parse_reply


# ── request assembly ────────────────────────────────────────────────────────
def build_request(mind_id: str, task_id: str, percept: str, *,
                  phase: str = "DELIBERATE",
                  model_profile: str = "ternary-bonsai-27b",
                  window: int, tools=None, variant: str | None = None) -> dict:
    """Compile the desk and shape the request messages for `agent.run_turn`.

    Returns {"messages", "desk", "fallback": None}. Raises DeskOverflow when
    the desk cannot fit the window: the caller's contract is to fall back to
    the legacy briefing and surface a notify event, never to trim silently.
    """
    paged = pending_expansions(mind_id)
    desk = desk_compiler.compile_desk(
        mind_id, task_id, percept, phase, model_profile, window,
        tool_schemas=tools, variant=variant, paged=paged)
    messages = [{"role": "system", "content": desk["rendered"]}]
    if desk.get("user_message"):
        messages.append({"role": "user", "content": desk["user_message"]})
    # the queue is CONSUMED: this desk honoured the request; a later FOCUS
    # re-queues it (same bounded rule)
    if paged:
        mind_store.scratch_set(mind_id, _PENDING_KEY, "[]")
    return {"messages": messages, "desk": desk, "fallback": None,
            "paged": paged}


# ── pending expansions: the model's paging requests, honoured next desk ────
_PENDING_KEY = "desk.expansions"
_MAX_PENDING = 5


def add_pending_expansion(mind_id: str, ref: str, depth: str = "full") -> dict:
    """Queue one paging request for the next desk's EXPANDED_MEMORY."""
    with mind_store._Conn(mind_id) as con:
        row = con.execute("SELECT value FROM scratch WHERE key=?",
                          (_PENDING_KEY,)).fetchone()
        try:
            pending = json.loads(row["value"] or "[]") if row else []
        except json.JSONDecodeError:
            pending = []
        pending = [(r, d) for r, d in pending if r != ref]
        pending.append([ref, depth])
        pending = pending[-_MAX_PENDING:]
        mind_store.scratch_set(mind_id, _PENDING_KEY,
                               json.dumps(pending, ensure_ascii=False))
    return {"ok": True, "refs": pending}


def pending_expansions(mind_id: str) -> list:
    """(ref, depth) pairs the model paged for, most recent last."""
    import json as _json
    raw = mind_store.scratch_all(mind_id, drop_expired=False).get(
        _PENDING_KEY, "")
    try:
        return [[r, d] for r, d in _json.loads(raw or "[]")]
    except (ValueError, SyntaxError):
        return []


# ── directive execution (bounded; verdicts render into the next desk) ──────
_ASK_MAX = 6


def process_reply(mind_id: str, reply: str, *, task_id: str = "",
                  state_revision: int | None = None) -> dict:
    """Parse the final reply and execute its directives + delta.

    Returns {directives: [...results], delta: {verdict}, expansions: [...],
    ask_answers: [...]} — every result bounded and inspectable; nothing here
    is ever executed as raw text (plan §2.2).
    """
    if state_revision is None:
        state_revision = mind_store.revision(mind_id)
    parsed = parse_reply(reply, state_revision=state_revision)
    results: list[dict] = []
    ask_answers: list[dict] = []
    expansions: list[dict] = []
    for i, d in enumerate(parsed.directives):
        row = {"n": i, "verb": d["verb"], "ok": False}
        if d.get("verdict") == "denied":
            row.update({"ok": True, "denied": True,
                        "reason": d.get("reason")})
        elif d["verb"] == "FOCUS" or d["verb"] == "DISMISS":
            depth = d.get("depth", "full")
            block, tier, avail = expand_ref(mind_id, d.get("ref", ""), depth)
            row.update({"ok": avail or block.startswith("STUBS-UNAVAILABLE"),
                        "available": avail, "block": block if avail else "",
                        "denied": block.startswith("FOCUS-DENIED"),
                        "denied_ref": block if block.startswith("FOCUS-DENIED") else ""})
            if avail and d["verb"] == "FOCUS":
                add_pending_expansion(mind_id, d["ref"], depth)
                expansions.append({"ref": d["ref"], "depth": depth})
        elif d["verb"] == "PERIPHERY":
            stubs = expand_periphery(mind_id, d.get("filter", ""),
                                     depth=d.get("depth", "stub"))
            row.update({"ok": True, "stubs": stubs})
            # a PERIPHERY request is a paging request for the matching refs
            for stub in stubs[:_MAX_PENDING]:
                ref = stub.split()[1] if stub.startswith("STUB ") else ""
                if ref:
                    add_pending_expansion(mind_id, ref, d.get("depth", "stub"))
                    expansions.append({"ref": ref,
                                       "depth": d.get("depth", "stub")})
        elif d["verb"] == "ASK":
            answer = _answer_ask(mind_id, d.get("query", ""))
            aid = f"ask-{i:X}"
            mind_store.scratch_set(mind_id, f"ask.{aid}", answer[:500])
            ask_answers.append({"id": aid, "query": d.get("query"),
                                "answer": answer})
            row.update({"ok": True, "answer_id": aid, "answer": answer})
        elif d["verb"] in ("SAVE", "PIN"):
            # grammar-checked proposals go through the same pipeline as the
            # delta ops so verdicts are one surface (contract §5)
            op = {"op": "save" if d["verb"] == "SAVE" else "pin", "key": d["key"]}
            if d["verb"] == "SAVE":
                op.update({"tier": d.get("tier"), "body": d.get("body", "")})
            else:
                op.update({"kind": d.get("kind"), "value": d.get("value", "")})
            delta_res = mind_store.apply_commit(
                mind_id, commit_id=mind_store.new_id("d"),
                delta={"ops": [op], "evidence": parsed.delta.get("evidence")
                       if parsed.delta else []},
                base_revision=mind_store.revision(mind_id),
                proposed_by=proposed_by_for(d, task_id))
            row.update({"ok": bool(delta_res.get("ok")),
                        "verdict": delta_res.get("verdict"),
                        "reason": delta_res.get("reason")})
        results.append(row)

    delta_res = commit_parsed_delta(
        mind_id, parsed,
        proposed_by="model:" + (task_id or "turn"))
    return {"directives": results, "delta": delta_res,
            "expansions": expansions, "ask_answers": ask_answers,
            "parse": parsed.summary()}


def proposed_by_for(d: dict, task_id: str) -> str:
    verb = d.get("verb") or "directive"
    return f"model:{verb}:{task_id or 'turn'}"


def _answer_ask(mind_id: str, query: str) -> str:
    """The deterministic answer surface for ASK (§4: answers land in SCRATCH
    as `ASK-ANSWER` lines): the top lexical findings, each with its citation.
    """
    if not query.strip():
        return "empty query; nothing to answer"
    hits = mind_store.memory_search(mind_id, query, limit=3, pool=200)
    if not hits:
        stubs = expand_periphery(mind_id, f"query={query}", depth="stub",
                                 limit=3)
        if stubs:
            return " | ".join(s[:110] for s in stubs)
        return "not stated; no memory matches this query"
    return " | ".join(f"[{h['source_event'] or 'unknown'}] {h['text'][:80]}"
                      for h in hits)
