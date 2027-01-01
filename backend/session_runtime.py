"""The session runtime: the server-side owner of every session's work.

A session id is the anchor. Everything a session runs, its agent turn, its
assistant turn, is started, tracked and finished HERE, keyed by sid, never by
a socket. A WebSocket is a viewer and a control channel: it subscribes to the
session's streams and forwards a few commands, and it owns nothing. A browser
that closes, reloads or switches sessions changes nothing about a running
turn: the worker keeps running, the bus keeps buffering, the transcript is
saved by the turn's own epilogue, and any window, this one, a second one,
another device, that opens the session subscribes and is caught up from the
buffer.

A session normally holds two workers, both its own:

- the **turn worker** (``backend/turn_worker.py``, role ``tacit-turn-worker``),
  one process per agent turn, killable, bound to the sid at spawn;
- the **assistant worker** (role ``tacit-assistant-worker``), one process per
  assistant reply, the same machinery, the same two-stage stop.

Sub-agents and research runs are extra workers on top, and there is no limit
on them: they are read-only and independent, so they run concurrently.

The two workers are independent of each other by design, an assistant reply
may stream while the agent's turn runs, which is why the assistant is tracked
here rather than in ``session_state`` (whose single busy row would make the
two mutually exclusive).

Everything blocking that a start performs, compaction's summariser call, the
spawn, runs in the caller's executor thread, never on the event loop: a slow
summariser or a terminal command must not freeze every other session's
stream, which is exactly what the old socket-owned path did.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid

from . import (agent, assistant, audit, brain as brain_mod, config, extras, manifest, mcp_registry,
               memory_modes, memory_store, metrics, plugin_manager, policy as policy_mod,
               profiles, project_context, session_queue, session_state, store,
               turn_bus, turn_worker)
from . import tokens as token_mod
from .ai import prompts

_lock = threading.Lock()
# sid -> {"stop": Event, "steer": list, "worker": TurnWorker | None,
#         "thread": Thread}. Present exactly while the turn runs.
_turns: dict[str, dict] = {}
# sid -> {"stop": Event, "worker": TurnWorker | None, "thread": Thread}
_assistants: dict[str, dict] = {}
# Every driver thread still alive, whatever its session row says. `_turns` is
# keyed by sid and the epilogue pops that row partway through (the idle mark,
# the autonomy chain and the last store write follow the pop), so a thread
# looked up by session id is already unreachable while it is still running.
# `shutdown()` needs the handle that lives as long as the thread does, or a
# turn's final write outruns whatever the caller has already given back,
# which is how a redirected test home leaks a session into the real one.
_drivers: set[threading.Thread] = set()


def _spawn(target, args, kwargs) -> threading.Thread:
    """Start a driver thread and keep it in `_drivers` until it exits itself."""
    def _run():
        try:
            target(*args, **kwargs)
        finally:
            with _lock:
                _drivers.discard(t)
    t = threading.Thread(target=_run, daemon=True)
    with _lock:
        _drivers.add(t)
    t.start()
    return t


def turn_running(sid: str) -> bool:
    with _lock:
        return sid in _turns


def assistant_running(sid: str) -> bool:
    with _lock:
        return sid in _assistants


# ── autonomous mode ────────────────────────────────────────────────────────
# How much of the transcript a cycle prompt reads. The person's own setting is
# never touched by it, this is only what the harness asks for when the harness
# is the one asking, which is after every turn. A wide window here is a wide
# bill multiplied by the cycle count, so the loop reads less than a question.
CYCLE_TURNS = 5
# The Goal and the counters live on disk, read afresh at every decision point.
# A driver thread holds a ``rec`` that may be many minutes old, and the person
# can change the Goal or switch the mode off from the panel while it runs: a
# cached copy would let a stopped run carry on. Disk is the only honest source.
def autonomy_state(sid: str) -> dict:
    try:
        return assistant.autonomy_of(store.get(sid) or {})
    except Exception:  # noqa: BLE001
        return dict(assistant.AUTONOMY_DEFAULTS)


def _autonomy_write(sid: str, **changes) -> dict:
    """Merge changes into the stored state and write it. Returns the new state."""
    try:
        rec = store.get(sid) or {}
        state = assistant.save_autonomy(rec, changes)
        store.patch(sid, assistantAutonomy=state)
        return state
    except Exception:  # noqa: BLE001
        return autonomy_state(sid)


def _autonomy_bump(sid: str, **counts) -> dict:
    try:
        rec = store.get(sid) or {}
        state = assistant.bump_counters(rec, **counts)
        store.patch(sid, assistantAutonomy=state)
        return state
    except Exception:  # noqa: BLE001
        return autonomy_state(sid)


def _autonomy_launch(sid: str, *, ok: bool) -> dict:
    """Say whether this cycle's launch worked, and return the state after it.

    Separate from ``_autonomy_bump`` because a launch that never happened
    charges no cycle (the budget pays for work, not for attempts) but it does
    pay attention, so the consecutive count has to move on its own.
    """
    try:
        rec = store.get(sid) or {}
        state = assistant.note_launch(rec, ok=ok)
        store.patch(sid, assistantAutonomy=state)
        return state
    except Exception:  # noqa: BLE001
        return autonomy_state(sid)


def _autonomy_off(sid: str, reason: str) -> bool:
    """Switch the mode off and say why in the pane.

    Returns whether the mode was actually running when this happened. The Stop
    button needs the difference between "this ended a run" and "this stopped
    nothing", and the notify is only worth showing for the first of those, a
    reason is stored either way, because the person may not be watching when it
    stops and will ask later what it stopped on.
    """
    was = autonomy_state(sid).get("enabled")
    state = _autonomy_write(sid, enabled=False, reason=reason)
    if was:
        # publish resolves the bus's own loop, so this is safe to call from a
        # driver thread or from the event loop, and is a no-op when nobody is
        # streaming this session, the reason is on disk either way.
        try:
            turn_bus.publish(sid, {"type": "notify", "level": "info", "sid": sid,
                                   "message": f"autonomous mode stopped, {reason}"})
            # And onto the Assistant's own channel. The pane refreshes its counter
            # when a reply is saved, which happens *before* the gate runs, so a
            # stop the gate decides on has no reply of its own to ride along with
            # and the row above the thread would keep saying `running` over a run
            # that is already over. The reason is the whole point of the row.
            turn_bus.publish(sid, {"type": "assistant_autonomy", "sid": sid,
                                   "autonomy": state}, channel="assistant")
        except Exception:  # noqa: BLE001
            pass
    return bool(was)


def _autonomy_note(sid: str, reason: str) -> dict:
    """Record why a cycle paused without ending the run.

    _autonomy_off is for a run that is over. A start refused against a race is
    not one: the reply that beat us to the spawn has an epilogue of its own,
    which continues the chain, so disabling the mode here would be the exact
    bug the guard above exists to prevent. enabled is left as it was found.

    The reason is still stored and still shown. A pane that reads "running"
    while nothing has moved for a minute is a pane nobody trusts, so this is
    not a silent no-op, it is the difference between "waiting" and "dead".
    """
    state = _autonomy_write(sid, reason=reason)
    if state.get("enabled"):
        try:
            turn_bus.publish(sid, {"type": "notify", "level": "info", "sid": sid,
                                   "message": f"autonomous mode waiting, {reason}"})
            turn_bus.publish(sid, {"type": "assistant_autonomy", "sid": sid,
                                   "autonomy": state}, channel="assistant")
        except Exception:  # noqa: BLE001
            pass
    return state


def goal_set(sid: str, text: str) -> str:
    """Pin (or clear) the Goal. Written through patch, so it lands the same
    second whether it came from the panel or the socket, and the next turn (
    including a turn already in flight, since the block is read from disk)
    sees it."""
    goal = str(text or "").strip()[:20000]
    store.patch(sid, assistantGoal=goal)
    return goal


def autonomy_set(sid: str, *, enabled=None, max_cycles=None, max_hours=None,
                 reason=None) -> dict:
    """Switch the mode and/or move its limits, and return the whole new state.

    Enabling zeroes the tally. The person pressing the switch means "run this
    now", not "add to whatever the last run had already spent", and a run that
    resumed an old count would look like it had lost its budget on its own.
    """
    changes = {}
    for key, value in (("enabled", enabled), ("max_cycles", max_cycles),
                       ("max_hours", max_hours), ("reason", reason)):
        if value is not None:
            changes[key] = value
    rec = store.get(sid) or {}
    # Read the state BEFORE save_autonomy, which mutates rec in place. Deciding
    # "is this a fresh start" from rec afterwards would compare the new value
    # against itself and never see a transition, and it would only appear to
    # work, because the disk copy still lags until the patch below.
    was_on = bool(assistant.autonomy_of(rec).get("enabled"))
    state = assistant.save_autonomy(rec, changes)
    turning_on = bool(enabled) and not was_on
    if turning_on:
        if not assistant.goal_of(rec):
            # Report the switch as it actually is: off. save_autonomy has already
            # written enabled=True into the state it returns, and the pane renders
            # straight from this payload (assistant.js: `autonomy = m.autonomy`,
            # then renderRun), so a refusal that echoed enabled=True would show an
            # armed run and a live "running" budget line while nothing on disk is
            # armed, and the code comment claiming the switch "snapped back" would
            # be describing a thing that never happened.
            state["enabled"] = False
            return dict(state, ok=False,
                        error="set a Goal first, there is nothing to work toward")
        state = assistant.reset_counters(rec)
    store.patch(sid, assistantAutonomy=state)
    if turning_on and state.get("enabled"):
        try:
            turn_bus.publish(sid, {"type": "notify", "level": "info", "sid": sid,
                                   "message": "autonomous mode is running, the Assistant "
                                              "will hand the agent its next prompt when "
                                              "this turn ends"})
        except Exception:  # noqa: BLE001
            pass
    return dict(state, ok=True)


def autonomy_reset(sid: str) -> dict:
    """Zero the spend without touching the limits, the Goal, or whether it runs."""
    rec = store.get(sid) or {}
    state = assistant.reset_counters(rec)
    store.patch(sid, assistantAutonomy=state)
    return state


def _autonomy_after_turn(sid: str, rec: dict, loop) -> None:
    """A turn ended: charge it to the budget, then let the Assistant speak.

    The order matters. The cycle is charged before the limit is read, so a run
    with one turn left in its budget gets that turn and no more.
    """
    state = autonomy_state(sid)
    if not state.get("enabled"):
        return
    ok, why = assistant.budget_left(state)
    if not ok:
        _autonomy_off(sid, why)
        return
    if assistant_running(sid):
        # The mirror of the guard in _autonomy_after_assistant: the person asked
        # the Assistant something by hand and that reply is still in flight. It
        # is not a second chain, its own epilogue is what continues this one,
        # so there is nothing to start and nothing to cancel. Starting anyway
        # would fail with "already running", which reads as a dead run.
        return
    try:
        res = start_assistant(sid, rec, assistant.CYCLE_PROMPT, loop=loop,
                              turns=CYCLE_TURNS)
    except Exception as exc:  # noqa: BLE001
        _autonomy_off(sid, f"the Assistant could not be started ({exc})")
        return
    if res and not res.get("ok"):
        # A refused start is not always fatal to the run: the one case that
        # reaches here is a race against the guard above, where a reply began
        # between the check and the spawn. Leave the mode alone and let that
        # reply's epilogue carry on.
        _autonomy_note(sid, res.get("error") or "the Assistant could not start")


def _autonomy_blocks_terminated(answer: str) -> bool:
    """Manual extraction may salvage a cut-off block; autonomous execution may not."""
    open_fence = False
    for line in str(answer or "").splitlines():
        if line.strip().startswith("```"):
            open_fence = not open_fence
    return not open_fence


def _autonomy_after_assistant(sid: str, rec: dict, loop, answer: str | None = None,
                              status: str = "answered") -> None:
    """The Assistant answered: its last fenced block is the next agent prompt.

    Nothing is invented here. The harness sends the block the Assistant wrote, or
    it stops the run and says why, because the previous contract read an absent
    block as "carry on" and filled the gap with a ``Continue.`` of its own. That
    reading could not tell a deliberate shrug from a reply that had errored, been
    stopped, or run out of tool rounds before it reached the answer, so the run
    kept buying whole agent turns on instructions nobody had written.

    `answer` is the reply this run produced, and `status` is how it ended
    (`assistant.run_turn` documents them). A caller that watched no run may leave
    `answer` as None and get the last stored reply instead, which is the older
    behaviour and the only way a test or a recovery path can drive this.
    """
    state = autonomy_state(sid)
    if not state.get("enabled"):
        return
    if turn_running(sid):
        # The race this exists for: the person asked the Assistant something by
        # hand while an agent turn was mid-flight. That turn's own epilogue
        # continues the chain, so this reply has nothing to hand off to, and
        # calling start_turn here would fail with "a turn is already running",
        # which the branch below reads as fatal and would end a run the person
        # never stopped. Returning WITHOUT disabling is the whole point: a
        # manual question must not cost the run its remaining budget.
        return
    if status not in ("answered", "closed"):
        # A failed, stopped or otherwise incomplete reply authorises nothing,
        # even when its partial text happens to contain a well-formed block.
        _autonomy_off(sid, assistant.CUT_REASONS.get(status)
                      or "the Assistant's reply did not complete successfully")
        return
    if answer is None:
        rows = (store.get(sid) or {}).get("assistant") or []
        answer = str(rows[-1].get("content") or "") if rows else ""
    if not _autonomy_blocks_terminated(answer):
        _autonomy_off(sid, "the Assistant's last fenced block was unterminated")
        return
    direction = assistant.directive(answer)
    if direction["kind"] == "done":
        _autonomy_off(sid, "the Assistant reported the Goal met")
        return
    if direction["kind"] == "none":
        # Silence, reported as silence. The reason names the failure the person
        # can act on (a reply that did not arrive is not the same problem as a
        # reply that forgot the block), and the pane shows it as `stopped - ...`.
        _autonomy_off(sid, assistant.CUT_REASONS.get(status)
                      or "the Assistant sent no block to hand over")
        return
    prompt = direction["text"]
    ok, why = assistant.budget_left(state)
    if not ok:
        _autonomy_off(sid, why)
        return
    try:
        out = start_turn(sid, rec, prompt, loop=loop,
                     origin="autonomous")
    except Exception as exc:  # noqa: BLE001
        # An exception is not a hiccup: the spawn itself threw, so there is no
        # second attempt to hope for. End it now.
        _autonomy_launch(sid, ok=False)
        _autonomy_off(sid, f"the agent could not be started ({exc})")
        return
    if not (out or {}).get("ok"):
        err = (out or {}).get("error") or ""
        # The same race as the guard above, arriving between the check and the
        # spawn: a turn started while this reply was being read. It is not a
        # dead run (that turn's epilogue continues the chain) so ending the
        # mode here would let a person typing a question cost the run its
        # remaining budget, which is the failure this whole branch exists to
        # prevent. Note it, do not stop it.
        if "already running" in err:
            # Not counted as a failure either: nothing went wrong with the run.
            _autonomy_note(sid, "an agent turn was already in flight, that turn continues the chain")
            return
        # One refusal is noted and the loop tries again next cycle; two in a
        # row ends it. The person may not be watching, and a run that cannot
        # launch but keeps being asked to is the worst kind of alive.
        after = _autonomy_launch(sid, ok=False)
        if int(after.get("failures") or 0) >= assistant.MAX_LAUNCH_FAILURES:
            _autonomy_off(sid, f"{err or 'the agent could not be started'}, twice in a row")
        else:
            _autonomy_note(sid, err or "the agent could not be started")
        return
    # Charged only now: a cycle counts when it launches, not when it is
    # attempted. Bumping before the start meant a start refused against a race
    # still spent a turn of a budget the person never used. A launch that
    # worked also clears the failure count, so the count means *consecutive*.
    _autonomy_launch(sid, ok=True)
    after = _autonomy_bump(sid, cycles=1)
    # A launched cycle used to be silent on the bus: nothing separated "a new
    # cycle started" from the turn events that followed it, so an audible tick had
    # no moment to attach to. Published once per *successful* launch, a refused
    # launch is not new work, and a tick announcing work that never started is
    # worse than no tick.
    turn_bus.publish(sid, {"type": "autonomy_cycle", "sid": sid,
                           "cycle": int(after.get("cycles") or 0)})


# ── shared helpers (moved here from the socket handler they used to live in) ─
def _context_window(rec: dict) -> int:
    """This session's model context window, or 0 when it is not known.

    The resolved answer wins over the cached one. The cache is a memo of an earlier
    resolution, not a measurement, so a session budgeted against a small window kept
    that window forever after the catalog learned the real one: the meter read 28%
    of 262k while the model behind it had a million.
    """
    try:
        window = int((config.resolve_model(rec.get("model")) or {}).get("contextWindow") or 0)
    except Exception:  # noqa: BLE001
        window = 0
    if window:
        return window
    ctx = (rec.get("usage") or {}).get("context") or {}
    return int(ctx.get("window") or 0)


def _set_context(rec: dict, tokens: int) -> None:
    """Write one number into the meter, and the percentage it implies."""
    u = rec.setdefault("usage", {})
    window = _context_window(rec)
    ctx = u.setdefault("context", {})
    ctx["tokens"] = max(1, int(tokens))
    ctx["window"] = window
    ctx["percent"] = round(ctx["tokens"] / window * 100, 1) if window else None
    ctx["reserve"] = max(0, window - config.context_fill_target(window)) if window else 0


def _raise_context(rec: dict, messages: list[dict]) -> None:
    """Count the request that is about to be sent, if it is bigger than the meter.

    The provider's figure describes the call that already happened. Between that
    call and this one the transcript gained a user turn, the standing prompt, the
    project's instructions, the task list and this turn's memory, and a session
    that has just been sent a new message cannot honestly be shown as no fuller
    than it was before. So the meter is raised to whichever is larger: what the
    provider billed, or what is assembled here. The provider keeps the seat when
    its number is the bigger one, which it usually is, because it alone counts
    the tool schemas.

    The local figure is measured in the same units the mid-turn trigger uses
    (:func:`agent.wire_chars` against ``context_budget``), so the bar and the
    compaction that is supposed to follow it cannot disagree about the size.
    """
    if not messages:
        return
    local = agent.wire_chars(messages) // token_mod.CHARS_PER_TOKEN
    current = int(((rec.get("usage") or {}).get("context") or {}).get("tokens") or 0)
    if local > current:
        _set_context(rec, local)


def _usage_event(rec: dict, usage: dict, subagent: bool = False) -> dict:
    u = rec.setdefault("usage", {})
    tok = u.setdefault("tokens", {"input": 0, "output": 0, "total": 0,
                                  "cacheRead": 0, "cacheWrite": 0})
    # One arithmetic for the live meter and the headless benchmark both: the
    # parsing lives in metrics.normalize_usage so the two can never drift apart.
    n = metrics.normalize_usage(usage)
    in_tok = n["input"]
    out_tok = n["output"]
    tok["input"] += in_tok
    tok["output"] += out_tok
    tok["total"] += n["total"]
    # The names the token meter already reads. A turn re-sends its transcript on
    # every step, so these two numbers are the difference between a cheap long
    # session and an expensive one, and they were always blank.
    tok["cacheRead"] = int(tok.get("cacheRead") or 0) + n["cache_read"]
    tok["cacheWrite"] = int(tok.get("cacheWrite") or 0) + n["cache_write"]
    if n["cache_read"]:
        metrics.bump(rec, cached_tokens=n["cache_read"])

    prev = dict(u.get("context") or {})
    window = prev.get("window") or _context_window(rec)
    # A call that reported no usage used to write None over the meter, so the
    # interface showed no context percentage at all on a session that had just
    # billed half a million tokens. Keep the last real figure, and fall back to a
    # local measure of the transcript so the number is never simply absent.
    #
    # `in_tok` is the whole prompt of that call, cached bytes included, because
    # that is what occupied the window, both producers normalize to that basis
    # (`anthropic.usage_of`, `engine._usage`). Adding `out_tok` is what makes the
    # meter read *forward*: the next call re-sends this prompt plus the reply it
    # just got, so the two together are the size of the request about to be made.
    # Measuring only what was billed fresh would leave a cached session reading
    # near zero forever, and `should_compact`, which reads this same number,
    # would never fire.
    ctx_tokens = (in_tok + out_tok) or None
    if subagent:
        # Billed here, but it says nothing about how full the main window is.
        ctx_tokens = prev.get("tokens")
    if not ctx_tokens:
        ctx_tokens = prev.get("tokens") or max(
            1, agent._chars(rec.get("messages") or []) // token_mod.CHARS_PER_TOKEN)
    percent = round(ctx_tokens / window * 100, 1) if (window and ctx_tokens) else None
    ctx = {"tokens": ctx_tokens, "window": window, "percent": percent,
           "reserve": max(0, window - config.context_fill_target(window)) if window else 0}
    u["context"] = ctx
    u["compacting"] = False
    u["speed"] = 0
    metrics.bump(rec, prompt_tokens=in_tok, completion_tokens=out_tok)
    return {"type": "usage", "tokens": tok, "context": ctx, "compacting": False, "speed": 0,
            "subagent": subagent}


def _lower_context(rec: dict, saved: int) -> None:
    """Move the meter down when a compaction reclaims tokens from the transcript.

    ``usage.context.tokens`` is the size of the last call's prompt, and a
    compaction rewrites that prompt without a call being made, so the number
    would otherwise go on describing a transcript that no longer exists: the
    interface would look un-compacted until the next turn reported, and
    :func:`agent.should_compact`, which reads this same field, would judge
    against it. The saving is measured on the provider's own basis, so it is
    subtracted rather than re-estimated locally.
    """
    ctx = (rec.get("usage") or {}).get("context")
    saved = int(saved or 0)
    if not ctx or not saved:
        return
    # Subtracted, exactly as this function's name and docstring say. It used to
    # read `max(current, saved)`, which can only ever hold the line up or push it
    # past the real figure: a compaction that reclaimed 300,000 tokens left the
    # bar at 99% and the trigger judging against a number that had just been
    # written off, so the interface disagreed with the record it described.
    # The saving is measured on the stored record and the meter holds the last
    # billed prompt, which are not the same base: subtracting can land below the
    # transcript that actually exists, and a bar reading 0% right after a
    # compaction that kept 40,000 characters of work is its own kind of lie. The
    # record's own size is the floor; the provider corrects upward on the next
    # call, because it alone counts the tool schemas.
    floor = agent.stored_tokens(rec.get("messages") or [])
    tokens = max(1, int(ctx.get("tokens") or 0) - saved, floor)
    ctx["tokens"] = tokens
    window = ctx.get("window") or 0
    ctx["percent"] = round(tokens / window * 100, 1) if window else None


def summariser_name(ref: str | None) -> str:
    """Which model actually wrote a compaction note.

    Named in every notice that reports one, because a summary written by a model
    nobody picked is precisely the thing this program does not get to hide. The
    resolution mirrors `_summarise` exactly — summariser setting, then the
    session's own model, then the fallback when that model is gone — because a
    notice that names the session model while a fallback wrote the note hides
    the one fact the notice exists to carry.
    """
    return config.summariser_ref(ref) or ref or "the session model"


def compacting_notice(bus, sid: str):
    """A callable that tells every viewer of one session whether it is compacting.

    Sent on the bus rather than only to the socket that asked, because a hand
    compaction rewrites the transcript every window is looking at, and a turn
    started from a second device against a record mid-fold is the race the busy
    mark exists to stop.
    """
    def notice(on: bool) -> None:
        try:
            if bus is not None:
                bus.publish({"type": "compacting", "sid": sid, "on": bool(on)})
        except Exception:  # noqa: BLE001
            pass    # a viewer that cannot be told is not a reason to lose the fold
    return notice


def compact_now(rec: dict, *, force: bool = False, notice=None, stop=None) -> dict | None:
    """Compact the stored record and account for it, in one place.

    Two callers need exactly this: the turn start, and the interface's forced
    "Compact context" command. The accounting used to live only in the turn start,
    so a hand-compaction rewrote the transcript and told nobody: the meter kept
    reading 99% over a record that had just been folded, and the dashboard's
    saved-by-compaction row stayed at zero. One owner for both, so the second
    caller cannot be forgotten again.

    The ``compacting`` flag goes up around the summariser because it is a model
    call and the caller waits on it. Nothing ever set that flag before, so the
    interface's "compacting…" pulse could not fire and a turn that paused for
    seconds to write a handover note read as a turn that had hung.

    ``stop`` is the new turn's cancellation event. A person who cancels at the
    start must not wait out a summariser call nobody wants any more: the fold
    is skipped and the record is left intact, instead of spending the note's
    tokens on a turn that never runs.
    """
    if not force and not agent.should_compact(rec):
        return None
    if stop is not None and stop.is_set():
        return None
    ref = rec.get("model") or None
    u = rec.setdefault("usage", {})
    u["compacting"] = True
    if notice:
        notice(True)
    try:
        info = agent.compact_history(rec, ref=ref, force=force, stop=stop)
    finally:
        u["compacting"] = False
        if notice:
            notice(False)
    if not info:
        return info
    saved = max(0, token_mod.estimate_tokens("x" * int(info.get("chars_before") or 0))
                - token_mod.estimate_tokens("x" * int(info.get("chars_after") or 0)))
    if saved:
        metrics.bump(rec, saved_compaction=saved)
        _lower_context(rec, saved)
        info["saved_tokens"] = saved
    # Named in the notice, because which model wrote the handover note is a fact
    # about the session and not an implementation detail: the transcript is the
    # only place a person can see that the Settings fallback wrote it. A
    # prune-only fold wrote no note, so there is no model to name.
    if info.get("compacted"):
        info["model"] = summariser_name(ref)
    return info


def _account_context(rec: dict) -> None:
    """Record what this turn is about to inject, and what it avoided."""
    try:
        report = mcp_registry.injection_report()
        tools = agent.tools_for()
        metrics.bump(rec, tool_schema_tokens=token_mod.estimate_tools_tokens(tools),
                     mcp_tool_tokens=report.get("injected_tokens") or 0,
                     saved_lazy_tools=report.get("saved_tokens") or 0)
    except Exception:  # noqa: BLE001
        pass


def _history_with_src(rec: dict) -> tuple[list[dict], list]:
    """`_history` plus, for each produced message, the `mid` of its record row.

    Brain Surgeon needs that: it shows the wire list, and an edit has to name the
    row it changed rather than count positions, or the change lands on the wrong
    message the moment the transcript compacts or grows.
    """
    srcs: list = []
    rows = agent.transcript_messages(rec.get("messages") or [],
                                     reasoning=agent.model_reasons(rec.get("model")),
                                     src_out=srcs)
    return rows, srcs


def _brain_pins(rec: dict) -> dict:
    pins = (rec or {}).get("brain_pins")
    return dict(pins) if isinstance(pins, dict) else {}


def _history(rec: dict) -> list[dict]:
    """Rebuild the model's view of the conversation from the stored transcript.

    The transcript is a display record, so calls and results live on the assistant
    message that made them. They are expanded back into the protocol shape here:
    an assistant message carrying tool_calls, followed by one tool message per call.
    Without that the model could not see anything it had done, and would read its
    own completed work as a promise it had not kept.
    """
    return agent.transcript_messages(rec.get("messages") or [],
                                     reasoning=agent.model_reasons(rec.get("model")))


def _content_parts(text: str, images) -> list:
    parts = [{"type": "text", "text": text or ""}]
    for im in images or []:
        mime = (im or {}).get("mimeType") or "image/png"
        data = (im or {}).get("data") or ""
        if data:
            parts.append({"type": "image_url",
                          "image_url": {"url": f"data:{mime};base64,{data}"}})
    return parts


def _memory_block(project: str | None) -> dict:
    """The budgeted memory selection, or an empty one when memory is off.

    The mode decides what may be injected, and every item is explained by the
    module that produced it. Memory never merges into the base prompt. The whole
    selection is returned rather than just its text, so the caller can report what
    the budget held back as well as what it let through.
    """
    try:
        return memory_modes.startup(project or "") or {}
    except Exception:  # noqa: BLE001
        return {}


def _title(text: str) -> str:
    line = " ".join((text or "").split())
    for prefix in ("can you please ", "can you ", "could you ", "please ", "i want you to ",
                   "i need you to ", "help me "):
        if line.lower().startswith(prefix):
            line = line[len(prefix):]
            break
    for q, a in (("how do i ", "how to "), ("how can i ", "how to "), ("what is ", "what is ")):
        if line.lower().startswith(q):
            line = a + line[len(q):]
            break
    words = line.split()
    short = " ".join(words[:8])
    return (short[:48].rstrip() or "New session")


# ── the turn's driver: the thread that owns a running turn ─────────────────
def _drive_turn(sid: str, rec: dict, messages: list[dict], *, project, ref, chat: bool,
                has_instructions: bool, reasoning, trace: list, run: dict,
                bus: "turn_bus.TurnBus", policy: str = "") -> None:
    """Consume one turn's worker events, account for them, publish them.

    This thread belongs to the runtime, not to the socket that asked for the
    turn: it was started before :func:`start_turn` returned, so no browser
    event can prevent it from existing, and its ``finally`` (the epilogue)
    is the only writer of the transcript.
    """
    stop = run["stop"]
    steer_q = run["steer"]
    worker = run.get("worker")
    started = time.time()
    terminal = None
    # P2.1: every event this turn publishes carries the turn id and a
    # monotonic sequence number, and the run row tracks the machine state.
    # Exactly one terminal outcome is published, after the transcript and
    # evidence are persisted - a stream that dies without one gets a
    # synthetic terminal so a viewer can always tell the turn ended and how.
    turn_id = run.get("turn_id") or ""
    seq = [0]

    def pub(ev: dict) -> None:
        with pub_lock:
            seq[0] += 1
            stamped = {**ev, "sid": sid, "turn_id": turn_id, "seq": seq[0]}
        bus.publish(stamped)

    pub_lock = threading.Lock()
    # The socket thread needs to publish steer_state the moment an
    # instruction is accepted, mid-stream; handing it this closure keeps
    # every event of the turn on one sequence, one turn_id.
    run["pub"] = pub

    def set_state(name: str) -> None:
        if run.get("state") != name:
            run.setdefault("states", []).append(name)
        run["state"] = name
    # Opt-in evidence: the same event stream this driver already consumes feeds
    # one manifest per run, in both worker modes. Off unless TACIT_MANIFEST says
    # on; a benchmark (headless) records through its own path regardless.
    man = None
    if config.manifest_mode() == "on":
        man = manifest.RunManifest(
            session=sid, model=ref or "", project=project or "", kind="interactive",
            prompt_text=str((messages[0].get("content") if messages else "") or ""),
            policy=policy,
            context_mode=("small" if config.small_context_mode(
                int((config.resolve_model(ref) or {}).get("contextWindow") or 0))
            else "standard"))
        run["manifest"] = man
    last_error = None
    # A compaction that ran inside the worker, held for the epilogue: the stored
    # transcript is written there, and it is the only place the reclamation can
    # still be seen by the next turn.
    pending: dict | None = None
    try:
        # A steer accepted between the spawn and this moment sits in the
        # socket-side list; across the process boundary the control stream
        # carries it, under the same id, before the first event is read.
        if worker is not None and run.get("steer"):
            for item in list(run["steer"]):
                if not isinstance(item, dict):
                    item = {"text": str(item), "id": None}
                if worker.steer(item.get("text") or "", item.get("id")):
                    run["steer"].remove(item)
                    entry = run.get("steers", {}).get(str(item.get("id")))
                    if entry is not None and entry.get("state") == "queued":
                        entry["state"] = "delivered"
                        pub({"type": "steer_state", "state": "delivered",
                             "steer_id": entry["id"]})
        # A transcript edit accepted in this same window lands in the run's inbox,
        # which is the list the in-process loop reads; across the process boundary it
        # goes down the control stream instead.
        if worker is not None:
            for payload in list(run.get("brain_pending") or []):
                if worker.brain(payload):
                    run["brain_pending"].remove(payload)
        stream = (worker.events() if worker is not None else
                  agent.run_turn(messages, project=project, ref=ref, chat=chat,
                                 session=sid, has_instructions=has_instructions,
                                 stop=stop, steer=steer_q, reasoning=reasoning,
                                 trace=trace, policy=policy,
                                                                  brain=run.get("brain_inbox"),
                                 brain_state=run.get("brain_state")))
        for ev in stream:
            kind = ev.get("type")
            if man is not None:
                man.event(ev)
            if kind == "error":
                last_error = str(ev.get("message") or "unknown error")
            # P2.2: the engine reached an accepted instruction. It is
            # persisted exactly once here - the applied state is the write
            # - so a replay or a reload can never duplicate the user row.
            if (kind == "notify" and ev.get("steer_id")
                    and ev.get("message") == "steering applied"):
                entry = run.get("steers", {}).get(str(ev["steer_id"]))
                if entry is not None and entry.get("state") != "applied":
                    entry["state"] = "applied"
                    store.append(rec, "user", entry.get("text") or "",
                                 {"steer": entry["id"]})
                    pub({"type": "steer_state", "state": "applied",
                         "steer_id": entry["id"]})
            # Delegated work is invisible in the main transcript by design,
            # the sub-agent's calls never enter it, so the only way the
            # person can see what it is doing is a dedicated event.
            if kind in ("text", "reason", "tool_start", "tool_end", "notify") and \
                    (ev.get("subagent") or ev.get("research")):
                pub({**ev, "type": "delegation_activity"})
            if kind == "usage":
                ev = _usage_event(rec, ev.get("usage") or {},
                                  subagent=bool(ev.get("subagent")))
            elif kind == "delegation":
                metrics.bump(rec, saved_subagent=int(ev.get("saved") or 0))
                ev = {"type": "notify", "level": "info",
                      "message": ("sub-agent spent "
                                  f"{token_mod.label(ev.get('spent') or 0)} tokens in its "
                                  "own context; "
                                  f"{token_mod.label(ev.get('saved') or 0)} kept out of "
                                  "this one")}
            elif kind == "compaction_start":
                set_state("compacting")
                # The summariser call is in flight inside the worker. The bar
                # pulses and the composer shuts for this session while it does, so
                # a person cannot start a second turn against a transcript that is
                # being rewritten, and cannot mistake the pause for a hung turn.
                rec.setdefault("usage", {})["compacting"] = True
                ev = {"type": "compacting", "on": True}
            elif kind == "compaction":
                # Mid-turn compaction is a real saving and has to reach the
                # ledger, or the dashboard's row stays at zero while the
                # turn it describes actually reclaimed the tokens.
                saved = int(ev.get("saved") or 0)
                metrics.bump(rec, saved_compaction=saved)
                # The meter is not moved here. The next call reports its own,
                # smaller prompt and the provider's number wins; if the turn ends
                # before another call, the epilogue's fold moves it once. Lowering
                # it here as well would subtract the same reclamation twice.
                rec.setdefault("usage", {})["compacting"] = False
                bus.publish({"type": "compacting", "on": False, "sid": sid})
                # Hold the note for the epilogue. The worker's transcript dies
                # with it, and `trace` is what rebuilds the record, so folding
                # here would fold away steps that have not been written yet: the
                # length of `trace` at this moment is the boundary the epilogue
                # needs to tell the kept tail from the work that came after it.
                if (ev.get("summary") or "").strip():
                    pending = {"summary": ev["summary"],
                               "kept_tokens": int(ev.get("kept_tokens") or 0),
                               "at": len(trace)}
                ev = {"type": "notify", "level": "info",
                      "message": (f"compacted {ev.get('compacted')} earlier steps "
                                  f"({ev.get('chars_before')} → {ev.get('chars_after')} "
                                  f"chars), written by {summariser_name(ref)}")}
            elif kind == "tool_start":
                rec["tool_calls"] = int(rec.get("tool_calls") or 0) + 1
                set_state("tools_running")
            elif kind in ("text", "reason", "usage"):
                set_state("model_streaming")
            if kind in ("text", "reason", "usage", "tool_start", "tool_end"):
                session_state.running(sid)
            # One publish, once. The bus is the single fan-out point: every
            # viewer, the window that started the turn, a reload, a second
            # device, sees the same stream.
            if kind == "done":
                # Held back until the epilogue has written the record. `done`
                # is what tells a viewer the transcript is complete, and a
                # viewer that reloads on it reads the store, so the event
                # must never outrun the write it announces.
                status = ev.get("status") or "completed"
                set_state(status)
                terminal = {**ev, "sid": sid, "status": status}
                continue
            pub(ev)
    except Exception as e:  # noqa: BLE001
        last_error = str(e)
        pub({"type": "error", "message": str(e)})
    finally:
        # An orphan is never left behind: a worker still alive after the
        # stream ended abnormally is stopped through the same two-stage path
        # the Stop button uses. A stream that ended normally has an exited
        # worker, so this is a no-op there.
        if worker is not None and worker.alive():
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
        # The epilogue belongs to the turn, not to the socket that happened
        # to start it: a browser that disconnects mid-turn must not take the
        # transcript save, the idle mark or the registry rows down with it.
        for step in trace:
            extra = {}
            if step.get("reason"):
                extra["reason"] = step["reason"]
            if step.get("tools"):
                extra["tools"] = step["tools"]
            if not (step.get("text") or "").strip() and not extra:
                continue
            store.append(rec, "assistant", step.get("text") or "", extra or None)
        # A compaction inside the turn only becomes real here. The worker folded
        # its own wire list to stay under the window, the parent writes the record
        # from `trace` (every step verbatim) and unless the note crosses that
        # boundary the session keeps the whole transcript while the meter, and
        # `should_compact` reading it, describe the shrunken request. That is the
        # pair of facts that let a session sit at 99% for sixteen turns with
        # millions of tokens reported as saved and nothing ever reclaimed.
        if pending is not None:
            # Persist the fold once the stored record is itself over the fill
            # target — the point where between-turns compaction would fold it
            # anyway. should_compact gives the *stored* measure 2x headroom
            # (STORE_COMPACT_FACTOR) so a healthy wire is never folded for nothing;
            # a fold the wire already needed is not that case, so here the plain
            # target is enough. Without this, a turn that folded its wire to stay
            # under the window handed the whole transcript back to the next turn
            # whenever the store sat between the target and twice it. A record
            # still under the plain target stays wire-only: it keeps every row and
            # elision serves the newest budget worth next turn, as it did before
            # mid-turn folds became persistent.
            ctx = (rec.get("usage") or {}).get("context") or {}
            window = int(ctx.get("window") or 0)
            over_plain = (bool(window)
                          and agent.stored_tokens(rec.get("messages") or [])
                          > config.context_fill_target(window))
            if agent.should_compact(rec) or over_plain:
                reclaimed = agent.apply_stored_summary(
                    rec, pending["summary"], pending["kept_tokens"],
                    max(0, len(trace) - pending["at"]))
                if reclaimed:
                    _lower_context(rec, reclaimed)
        store.save(rec)
        # Only now may the transcript be called complete. A stream that ended
        # without a terminal event (a killed worker, an EOF that never said
        # done) gets exactly one synthetic terminal here: P2.1's contract is
        # that every turn ends in one outcome and one outcome only.
        if terminal is None:
            status = "cancelled" if stop.is_set() else "infrastructure_failed"
            terminal = {"type": "done", "sid": sid, "status": status,
                        "synthetic": True}
            set_state(status)
        pub(terminal)
        # P2.2: steering the turn never reached. A stop drops it visibly;
        # any other ending carries every unapplied instruction into a new
        # turn, so an accepted steer is never silently lost. The promotion
        # counter bounds the loop: a turn that cannot get anywhere is not
        # allowed to breed turns forever.
        pend = [run["steers"][i] for i in run.get("steer_order", [])
                if run["steers"].get(i)
                and run["steers"][i].get("state") in ("queued", "delivered")
                and (run["steers"][i].get("text") or "").strip()]
        if pend:
            if stop.is_set():
                for entry in pend:
                    entry["state"] = "dropped"
                pub({"type": "notify", "level": "warn",
                     "message": f"the stop dropped {len(pend)} steering "
                                "message(s)"})
            else:
                n = int(rec.get("_steer_promotions") or 0) + 1
                rec["_steer_promotions"] = n
                if n > 3:
                    for entry in pend:
                        entry["state"] = "dropped"
                    pub({"type": "notify", "level": "warn",
                         "message": "steering kept arriving faster than any "
                                    "turn could apply it; the rest was dropped"})
                else:
                    for entry in pend:
                        entry["state"] = "promoted"
                    carry = "\n".join(e["text"] for e in pend)
                    pub({"type": "notify", "level": "info",
                         "message": "steering the turn did not reach carries "
                                    "into a new turn"})
                    store.save(rec)
                    threading.Thread(target=_promote_steering,
                                     args=(sid, carry, run.get("loop")),
                                     daemon=True).start()
        # The registry is the turn's own responsibility, not the socket's: a
        # browser that disconnects mid-turn must not mark the session idle
        # while its turn is still running in here.
        session_state.end(sid)
        with _lock:
            _turns.pop(sid, None)
        # Push side of the state verifier, turn end: every open view of this
        # session stops showing "working" the moment the turn ends.
        bus.publish({"type": "state_delta", "sid": sid, "busy": False, "starting": False})
        # Last: the stream. Emptying the buffer is what tells a viewer
        # arriving later that the transcript in the record is the whole
        # story; forgetting an unwatched bus is what keeps idle sessions free.
        turn_bus.finish(sid)
        if man is not None:
            try:
                man.finish(ok=terminal is not None and last_error is None,
                           error=last_error, wall_s=time.time() - started,
                           status=(terminal or {}).get("status"))
            except Exception:  # noqa: BLE001
                pass
        # A person's waiting prompt outranks the Assistant's next cycle, so the
        # queue is offered first: the delivered turn takes the stream this one is
        # closing, and the autonomy chain finds the session busy and waits, which
        # is the same order two prompts from the composer would have had.
        if not chat:
            try:
                threading.Thread(target=_deliver_queue, args=(sid, run.get("loop")),
                                 daemon=True, name=f"tacit-queue-{sid[:8]}").start()
            except Exception:  # noqa: BLE001, a queue that cannot run is not a lost turn
                pass
        # The autonomous chain runs after the stream is closed, so a cycle that
        # starts here publishes on a fresh bus rather than into one that viewers
        # have already been told to stop replaying.
        if not chat:
            try:
                _autonomy_bump(sid, work_seconds=time.time() - started)
                _autonomy_after_turn(sid, rec, run.get("loop"))
            except Exception:  # noqa: BLE001
                pass


def _reply_text(trace: list) -> str:
    """The answer this reply ended with, or "" when it never got to one.

    The LAST step, and only a step that ran no tools. A step that ended on a tool
    call is a round of reading rather than an answer, and its narration is not
    something the agent should be acting on. Nothing here reaches back into the
    stored history either: a cycle that produced no answer must not hand the
    previous cycle's block over again, which is the second way this harness used
    to run work the Assistant had not asked for.
    """
    if not trace:
        return ""
    last = trace[-1] if isinstance(trace[-1], dict) else {}
    if last.get("tools"):
        return ""
    return str(last.get("text") or "")


def _drive_assistant(sid: str, rec: dict, mini: dict, text: str, cfg: dict,
                     trace: list, run: dict, bus: "turn_bus.TurnBus") -> None:
    """The assistant reply's driver: same shape as the turn's, its own channel."""
    stop = run["stop"]
    worker = run.get("worker")
    # How the reply ended, as the reply itself reported it. "" means no terminal
    # event ever arrived, which is a worker that died, and is a reason to stop the
    # run rather than a licence to carry on with whatever is on screen.
    status = ""
    try:
        stream = (worker.events() if worker is not None else
                  assistant.run_turn(mini, text, cfg, stop=stop, trace=trace))
        for ev in stream:
            kind = ev.get("type")
            if kind == "trace":
                # Kill-safe: the worker re-sends its cumulative trace, so the
                # last one seen is the most complete.
                trace[:] = list(ev.get("steps") or [])
                continue
            if kind == "done":
                status = str(ev.get("status") or "cut")
            elif kind == "error":
                status = "error"
            bus.publish({**ev, "type": "assistant_" + str(kind), "sid": sid})
    except Exception as exc:  # noqa: BLE001
        status = "error"
        bus.publish({"type": "assistant_error", "message": str(exc), "sid": sid})
    finally:
        if worker is not None and worker.alive():
            try:
                worker.cancel()
            except Exception:  # noqa: BLE001
                pass
        for step in trace:
            extra = {}
            if step.get("reason"):
                extra["reason"] = step["reason"]
            if step.get("tools"):
                extra["tools"] = step["tools"]
            if not (step.get("text") or "").strip() and not extra:
                continue
            assistant.append(rec, "assistant", step.get("text") or "", extra or None)
        store.save(rec)
        with _lock:
            _assistants.pop(sid, None)
        try:
            preview = assistant.preview(rec)
        except Exception:  # noqa: BLE001
            preview = {}
        bus.publish({"type": "assistant_saved", "sid": sid, "preview": preview})
        turn_bus.finish(sid, channel="assistant")
        # The handoff: whatever the Assistant ended with becomes the next agent
        # turn. Skipped when the person stopped this reply by hand, a Stop on
        # the Assistant is a full stop, not a suggestion to carry on.
        #
        # The reply is handed over as the text this run produced, with the status
        # this run reported, because the gate cannot go looking for "the last
        # message with content in it" and expect to find this cycle's answer: that
        # search is what read a truncated reply as the previous cycle's direction.
        if not stop.is_set():
            try:
                _autonomy_after_assistant(sid, rec, run.get("loop"),
                                          answer=_reply_text(trace), status=status)
            except Exception:  # noqa: BLE001
                pass


# ── starting work ──────────────────────────────────────────────────────────
def start_turn(sid: str, rec: dict, text: str, images=None,
               loop: asyncio.AbstractEventLoop | None = None,
               origin: str = "you") -> dict:
    """Start the session's agent turn. Called from a socket; owned here.

    `origin` says who was at the keyboard: "you" (typed in the composer),
    "assistant" (the Send button) or "autonomous" (the loop). It is display
    metadata for the person's transcript and nothing more, the agent receives
    a plain user row either way, because it has no idea an Assistant exists.

    Runs in the caller's executor thread (the socket handler awaits it), so
    the blocking parts (a compaction summariser call, the spawn) never sit
    on the event loop. Returns ``{"ok": True}`` or ``{"ok": False, "error"}``;
    the caller turns a refusal into a notify.
    """
    text = str(text or "")
    if not text.strip():
        return {"ok": False, "error": "empty prompt"}
    # The claim is atomic: guard, run row and busy mark under one lock, so two
    # windows prompting the same session at the same instant produce one turn
    # and one refusal, one session, one running turn.
    with _lock:
        if session_state.busy(sid):
            # One session, one running turn: that invariant does not move. What
            # the queue changes is only what a second prompt *does* - refused,
            # as it always was, unless the person asked for a line to wait in.
            # The wait is not a bypass: nothing here starts a second turn, and
            # the message runs only after this one has fully retired.
            if not (config.queue_busy() and origin == "you"):
                return {"ok": False, "error": "a turn is already running"}
            res = session_queue.enqueue(sid, text, images, origin=origin)
            if not res.get("ok"):
                return {"ok": False, "error": res.get("error") or "the queue refused the prompt"}
            _publish_queue(sid)
            return {"ok": True, "queued": True, "item": res["item"]}
        if loop is None:
            # Resolved here rather than at the door because only a turn that
            # actually starts needs it: a refusal and a wait in the queue both
            # answer without a loop, and a caller that has none (a thread, a
            # test) must learn which of the three it got instead of raising.
            loop = asyncio.get_running_loop()
        # The loop travels with the run so the autonomous chain can start the
        # next worker from a driver thread: the bus needs the server's loop,
        # and a driver thread has no running loop of its own.
        run = {"stop": threading.Event(), "steer": [], "worker": None,
               "thread": None, "loop": loop,
               # P2.1: one id for the whole turn, and the state the machine is
               # in. queued is implicit (the busy mark refuses a second turn);
               # starting begins here, the driver advances the rest.
               "turn_id": uuid.uuid4().hex[:8], "state": "starting",
               # P2.2: durable steering. Every accepted instruction gets an
               # id and a state (queued, delivered, applied, dropped,
               # promoted); the order list keeps them in arrival order.
               "steers": {}, "steer_order": []}
        _turns[sid] = run
    # The bus opens before the session is marked busy, so any viewer that can
    # observe busy can also subscribe to the turn behind it.
    bus = turn_bus.start(sid, loop)
    session_state.begin(sid, "turn")
    bus.publish({"type": "state_delta", "sid": sid, "busy": True, "starting": True})
    trace: list[dict] = []
    instructions: dict = {}
    project = rec.get("project") or None
    ref = rec.get("model") or None
    reasoning = config.reasoning_for(rec.get("thinking"))
    try:
        if not rec.get("model"):
            rec["model"] = config.registry().get("default") or ""
            ref = rec["model"] or None
        info = compact_now(rec, notice=compacting_notice(bus, sid),
                          stop=run["stop"])
        if info and info.get("compacted"):
            # Before the record is written, so a session that is reloaded
            # mid-compaction does not come back showing the old fill.
            store.save(rec)
            bus.publish({"type": "notify", "level": "info", "sid": sid,
                         "message": (f"compacted {info['compacted']} earlier messages "
                                     f"({info['chars_before']} \u2192 "
                                     f"{info['chars_after']} chars), written by "
                                     f"{info['model']}")})
        elif info and info.get("pruned_only"):
            # The prune reclaimed the budget without a model call. The record
            # still changed, so it is saved and said here for the same reason:
            # a reload mid-turn must not come back showing the old fill.
            store.save(rec)
            bus.publish({"type": "notify", "level": "info", "sid": sid,
                         "message": (f"pruned {info['pruned_chars']} characters of "
                                     "old tool output; no summary needed")})

        # Stored only when it is not the person, so an ordinary row stays
        # exactly the row it always was. It cannot reach the model: the wire
        # builder (agent.transcript_messages) rebuilds a user row as
        # {role, content} and drops every other key, which is the whole
        # point, the agent must not be able to tell the two senders apart.
        extra = None if origin == "you" else {"origin": origin}
        user_row = store.append(rec, "user", text, extra)
        if (rec.get("title") or "New session") == "New session":
            rec["title"] = _title(text)
        store.save(rec)
        bus.publish({"type": "state_delta", "sid": sid, "name": rec["title"],
                     "model": rec.get("model")})
        # Published, not merely stored. The browser echoes the person's own
        # prompt locally and the server used to say nothing about it, so a
        # prompt that did not come from this keyboard never got a row: with no
        # user row to end the previous group, ensureStreamingBubble() reused
        # the last assistant row and every delta of the new turn landed inside
        # it, one agent bubble growing forever instead of a conversation.
        # `ts` rides along because this event is the only way a window that did
        # not type the prompt learns when it was sent. Every viewer stamps its
        # own clock as a fallback, and a fallback is not the truth: the server's
        # value is the one that lands in the stored row and survives a reload.
        bus.publish({"type": "user_message", "sid": sid, "text": text,
                     "origin": origin, "ts": user_row.get("ts")})

        # The mode comes off disk, not from this socket's copy of the record.
        # A CHAT↔AGENT click lands through POST /api/sessions/{sid}/metadata →
        # store.patch, and the `rec` a socket holds was read when it opened, it
        # is minutes old, and it is the same shape of staleness that PRESERVED
        # (store.py:83) exists for. Before Stage 1b was undone, a mode click hid
        # this by opening a fresh socket, whose URL re-read the record; switching
        # in place exposes it, so the turn asks the disk which mode it is in.
        # One read, two consumers: the mode, and the plan pointer below. Neither is
        # owned by this socket (the mode by the metadata POST, the plan by plan
        # mode's driver thread), so both come off disk.
        disk = store.get(sid) or {}
        if disk.get("mode"):
            rec["mode"] = disk["mode"]
        chat = (rec.get("mode") or "agent") == "chat"
        # P3.1: the policy is fixed for the whole turn, from the same record the
        # prompt and the worker read. An autonomy chain is an unattended turn,
        # so it does not inherit the person's delivery switch; an ordinary turn
        # does, which is why interactive is the default here rather than a
        # second special case.
        turn_policy = policy_mod.active(
            autonomy=bool((assistant.autonomy_of(rec) or {}).get("enabled")))
        # Brain Surgeon (backend/brain.py): the transcript is the session, so a
        # turn is always open to an edit and there is no mode to arm. What the panel
        # can change about *this* turn's composition is the pins and mutes - blocks
        # the harness generates, which the person overrode instead of the record.
        pins = _brain_pins(disk)
        messages = [{"role": "system",
                     "content": prompts.system_prompt(rec.get("project"), False, chat=chat,
                                                      session=rec.get("id") or "",
                                                      policy=turn_policy,
                                                      variant=profiles.active_variant(),
                                                      # The family blocks are chosen by the model this
                                                      # session is actually pointed at, so the prompt
                                                      # and the model it was written for agree.
                                                      ref=rec.get("model") or None)}]
        if pins.get("standing"):
            messages[0]["content"] = pins["standing"]
        # The project's own instructions go in the standing prefix, before the
        # transcript: they depend only on the folder, so putting them here keeps
        # the cached prefix stable across turns instead of invalidating it.
        instructions = {} if chat else project_context.block(rec.get("project"))
        if instructions.get("text"):
            block_text = instructions["text"]
            messages.append({"role": "system",
                             "content": pins.get("instructions") or block_text})
            metrics.bump(rec, instruction_tokens=instructions.get("tokens") or 0)
            audit.record("project_instructions", session=sid, backend="context",
                         mode=str(instructions.get("mode") or ""),
                         tokens=int(instructions.get("tokens") or 0),
                         files=[f["name"] for f in instructions.get("files") or []],
                         held_back=int(instructions.get("held_back") or 0))
        # An approved plan is a file, and a file the agent does not know the path to
        # is a file it will not read. The pointer goes in the standing prefix beside
        # the project's own instructions for the same reason they do: the transcript
        # gets summarised and the prefix is rebuilt every turn, so this outlives the
        # message that first named the path. Chat mode is skipped because it has no
        # read tool, and a pointer to a file a model cannot open is a tax with no
        # purchase.
        if not chat:
            from . import plan as plan_mod  # lazy: plan's driver imports this module
            pointer = plan_mod.pointer(disk)
            if pointer:
                messages.append({"role": "system", "content": pointer})
        messages.extend(_history(rec))

        # The Goal is NOT injected here, and nothing on this side may start to
        # inject it. It belongs to the Assistant alone: the Goal exists so the
        # Assistant holds the objective steady after compaction has rewritten
        # everything else, not so the agent can be told what to want. The agent
        # learns of the Goal only through the prompt the Assistant chose to
        # write, which arrives as an ordinary user row below, the one channel
        # between them, and the only one that is meant to exist.
        # (The leak this note replaced: assistant.goal_block() was appended to
        # the agent's user turn every turn. It is now a cost report with no
        # caller on the agent's side; metrics has no goal row, because the agent
        # never pays for one.)

        # The task list is no longer injected here. It changes while the turn runs,
        # so a snapshot taken at turn start is the one thing that makes the feature
        # useless: the model finishes items and then cannot see the list it is
        # supposed to be working through. `agent.run_turn` re-reads it on every step.
        # What is recorded now is only its cost, for the ledger and the dashboard.
        if not chat and plugin_manager.is_enabled("task_list"):
            try:
                from .plugins import task_list as _tl
                metrics.bump(rec, task_tokens=(_tl.block(sid) or {}).get("tokens") or 0)
            except Exception:  # noqa: BLE001
                pass

        block = {} if chat else _memory_block(rec.get("project"))
        text_block = (block or {}).get("text") or ""
        if text_block:
            messages.append({"role": "system", "content": text_block})
            injected = token_mod.estimate_tokens(text_block)
            metrics.bump(rec, memory_tokens=injected)
            # What the budget refused is as much a fact as what it allowed. This
            # is the number behind the dashboard's "saved by memory budgeting"
            # row, which was permanently zero because nothing ever recorded it.
            try:
                available = int(memory_store.stats(rec.get("project") or "")
                                .get("total_tokens") or 0)
            except Exception:  # noqa: BLE001
                available = 0
            held = max(0, available - injected)
            if held:
                metrics.bump(rec, saved_memory_budget=held)
            audit.record("memory_injection", session=sid, backend="memory",
                         mode=str(block.get("mode") or ""), tokens=injected,
                         count=int(block.get("count") or 0),
                         held_back=int(block.get("held_back") or 0),
                         budget=int(block.get("budget") or 0))

        if not chat:
            _account_context(rec)

        if images:
            if config.accepts_images(rec.get("model")):
                for i in range(len(messages) - 1, -1, -1):
                    if messages[i].get("role") == "user":
                        messages[i] = {"role": "user", "content": _content_parts(text, images)}
                        break
            else:
                bus.publish({"type": "notify", "level": "warn", "sid": sid,
                             "message": (f"{rec.get('model') or 'this model'} does not accept "
                                         "images, sent the text only")})

        # The meter moves when the request is made, not only when it is billed.
        _raise_context(rec, messages)

        # Spawn and driver-thread start happen back to back with no await
        # between them: from the moment the worker exists, its reader exists,
        # so a browser dying here cannot orphan it. This pair is the whole
        # anti-orphan guarantee on the start path.
        worker = turn_worker.spawn(sid)
        use_process = worker.start(
            project=project, ref=ref, chat=chat, session=sid,
            has_instructions=bool(instructions.get("text")),
            reasoning=reasoning, max_steps=None, messages=messages, trace=trace,
            policy=turn_policy, pins=dict(pins),
            muted=sorted(set(disk.get("brain_muted") or ())),
            )
        run["worker"] = worker if use_process else None
        run["brain_inbox"] = []
        run["brain_state"] = {"pins": dict(pins),
                              "muted": set(disk.get("brain_muted") or ()),
                              "record": rec.get("messages") or []}
    except Exception as exc:  # noqa: BLE001
        # The turn never got its driver: the bus, the busy mark and the run
        # row are cleaned here, because their real owner does not exist yet.
        turn_bus.finish(sid)
        session_state.end(sid)
        with _lock:
            _turns.pop(sid, None)
        return {"ok": False, "error": str(exc)}

    t = _spawn(_drive_turn, (sid, rec, messages),
               {"project": project, "ref": ref, "chat": chat,
                "has_instructions": bool(instructions.get("text")),
                "reasoning": reasoning, "trace": trace, "run": run, "bus": bus,
                "policy": turn_policy})
    run["thread"] = t
    return {"ok": True, "sid": sid}


def start_assistant(sid: str, rec: dict, text: str,
                    loop: asyncio.AbstractEventLoop | None = None,
                    turns: int | None = None) -> dict:
    """Start the session's assistant reply, the session's second worker.

    Independent of the agent turn by design: both may run at once. The user's
    prompt is persisted before the worker exists, so a worker that never
    starts still leaves the prompt in the conversation.
    """
    text = str(text or "").strip()
    if not text:
        return {"ok": False, "error": "empty prompt"}
    if loop is None:
        loop = asyncio.get_running_loop()
    with _lock:
        if sid in _assistants:
            return {"ok": False, "error": "the assistant is already replying"}
        run = {"stop": threading.Event(), "worker": None, "thread": None, "loop": loop}
        _assistants[sid] = run
    bus = turn_bus.start(sid, loop, channel="assistant")
    trace: list[dict] = []
    try:
        if not rec.get("model"):
            rec["model"] = config.registry().get("default") or ""
        # Settings come from the disk copy, not this socket's long-lived one:
        # the panel may have changed them minutes ago through REST, and a stale
        # in-memory copy would silently answer with the old turn window.
        disk = store.get(sid) or {}
        if disk.get("assistantSettings") is not None:
            rec["assistantSettings"] = disk["assistantSettings"]
        cfg = assistant.settings_of(rec)
        # The worker's view of the conversation is the history as it stands,
        # before this prompt: run_turn appends the prompt itself, so handing
        # it the post-append history would read the question twice.
        mini = dict(rec)
        mini["assistant"] = [dict(m) for m in (rec.get("assistant") or [])]
        # The prompt travels in the state, not the history: run_turn appends
        # it as the user row itself, and the worker pops it out of the state
        # before running. Without it the worker runs with an empty prompt and
        # the model answers a greeting to nobody.
        mini["text"] = text
        if turns:
            # A cycle prompt fires after every turn, so it reads a narrower
            # window than a question somebody typed. Per-call, not a setting:
            # the stored value is untouched, so the panel still shows and
            # controls what the person chose.
            cfg = dict(cfg)
            cfg["turns"] = max(1, min(200, int(turns)))
            mini["assistantSettings"] = cfg
        assistant.append(rec, "user", text)
        store.save(rec)
        worker = turn_worker.spawn(sid)
        use_process = worker.start_assistant(session=sid, state=mini, trace=trace)
        run["worker"] = worker if use_process else None
    except Exception as exc:  # noqa: BLE001
        turn_bus.finish(sid, channel="assistant")
        with _lock:
            _assistants.pop(sid, None)
        return {"ok": False, "error": str(exc)}
    t = _spawn(_drive_assistant, (sid, rec, mini, text, cfg, trace, run, bus), {})
    run["thread"] = t
    return {"ok": True, "sid": sid}


# ── control: stop and steer, scoped to one sid by construction ─────────────
def cancel(sid: str) -> dict:
    """Stop everything the session is running: its turn, its assistant, its
    background jobs.

    Scoped to sid by construction, the registries are keyed by sid and there
    is no code path here that can touch another session. May block up to the
    cancel grace period waiting for a cooperative exit, so callers off the
    event loop (the socket handler runs it in an executor).
    """
    out: dict = {"turn": None, "assistant": None, "jobs": 0}
    with _lock:
        run = _turns.get(sid)
        arun = _assistants.get(sid)
    if run is not None:
        run["stop"].set()
        run["steer"].clear()
        # Durable steering (P2.2): the stop drops the unapplied queue
        # explicitly; the epilogue publishes the count, never loses it.
        for i in run.get("steer_order", []):
            e = run.get("steers", {}).get(i)
            if e is not None and e.get("state") in ("queued", "delivered"):
                e["state"] = "dropped"
        man = run.get("manifest")
        if man is not None:
            man.note_cancel()
        w = run.get("worker")
        if w is not None and w.alive():
            # Two-stage: cooperative cancel first, tree kill after the grace.
            out["turn"] = w.cancel()
        else:
            out["turn"] = {"ok": True, "how": "no-worker"}
    if arun is not None:
        arun["stop"].set()
        w = arun.get("worker")
        if w is not None and w.alive():
            out["assistant"] = w.cancel()
    stopped_jobs = extras.stop_session_jobs(sid)
    out["jobs"] = stopped_jobs
    # Instant off. The Stop button is the person saying "no more of this", and a
    # mode that carried on into its next cycle after being stopped had not
    # understood the instruction. Done before the audit rows and before this
    # returns, so the state a reload reads back is already the stopped state,
    # and every chaining decision re-reads it from disk, so a turn still
    # winding down cannot start a cycle on the strength of a stale "enabled".
    out["autonomy"] = _autonomy_off(sid, "stopped")
    if out["turn"] is not None:
        audit.record("turn_cancel", session=sid, backend="turn_worker",
                     status="ok", **(out["turn"] or {}))
    if stopped_jobs:
        audit.record("turn_jobs_stopped", session=sid, backend="bg",
                     status="ok", count=stopped_jobs)
    return out


def _promote_steering(sid: str, carry: str, loop) -> None:
    """Start the carrying turn once the promoted one has fully retired.

    The epilogue launches this in a thread while it finishes popping the
    registry row; a start that raced that pop would find the session busy
    and lose the instruction, so the thread waits for the row to go. The
    wait is bounded: a turn stuck in its own epilogue must not hold the
    steering hostage forever, and a busy session that genuinely refuses is
    the person's own doing at that point.
    """
    deadline = time.time() + 10
    while sid in _turns and time.time() < deadline:
        time.sleep(0.05)
    rec = store.get(sid)
    if rec is None:
        return
    start_turn(sid, rec, carry, loop=loop)


def _steer_state(sid: str, run: dict, state: str, steer_id: str) -> None:
    """Publish one steering state transition. The driver's own publisher
    keeps it on the turn's sequence; before a driver exists it rides the
    turn bus directly."""
    pub = run.get("pub")
    ev = {"type": "steer_state", "state": state, "steer_id": steer_id,
          "sid": sid}
    if callable(pub):
        try:
            pub(ev)
            return
        except Exception:  # noqa: BLE001
            pass
    turn_bus.publish(sid, ev)


def _apply_brain_edits(rec: dict, writes: list, pins: dict, muted: list) -> None:
    """Write Brain Surgeon edits into the record, and save.

    A write names a row by `mid`, so it lands on the message the reviewer edited
    even if the transcript compaction or another append moved it in between; the
    record *is* the conversation the next turn is rebuilt from, which is why an
    edit here shows up in the main window rather than needing to be mirrored. A
    row written before `mid` existed has no identity, so it falls back to position.
    """
    msgs = rec.get("messages")
    if not isinstance(msgs, list):
        msgs = []
    drops = []
    for w in writes or []:
        if not isinstance(w, dict):
            continue
        mid, content = w.get("mid"), w.get("content")
        if w.get("tool"):
            mid = w["mid"]
        idx = None
        if mid:
            if str(mid).startswith("i:"):
                # A row written before record rows carried an id: position is all
                # there is, and it is the same position the view was built from.
                try:
                    pos = int(str(mid)[2:])
                    idx = pos if 0 <= pos < len(msgs) else None
                except ValueError:
                    idx = None
            else:
                for n, m in enumerate(msgs):
                    if isinstance(m, dict) and m.get("mid") == mid:
                        idx = n
                        break
        if idx is None and isinstance(w.get("index"), int) and 0 <= w["index"] < len(msgs):
            idx = w["index"]
        if idx is None:
            continue
        if w.get("delete"):
            drops.append(idx)
            continue
        if not isinstance(content, str):
            continue
        row = msgs[idx] if isinstance(msgs[idx], dict) else {}
        if w.get("tool"):
            # The edit was to one call's result, so it lands on that call inside
            # the assistant row that made it.
            hit = False
            for t in row.get("tools") or []:
                if isinstance(t, dict) and str(t.get("id")) == str(w["tool"]):
                    t["result"] = content
                    hit = True
                    break
            if not hit:
                continue
        else:
            row["content"] = content
        msgs[idx] = row
    for idx in sorted(set(drops), reverse=True):
        del msgs[idx]
    rec["messages"] = msgs
    merged = dict(rec.get("brain_pins") or {})
    merged.update({k: v for k, v in (pins or {}).items() if isinstance(v, str)})
    if merged:
        rec["brain_pins"] = merged
    if muted:
        rec["brain_muted"] = sorted(set(rec.get("brain_muted") or []) |
                                    {str(m) for m in muted})
    try:
        store.save(rec)
    except Exception:  # noqa: BLE001
        pass


def brain_send(sid: str, payload: dict) -> bool:
    """Hand a running turn the transcript the record now holds.

    Mirrors `steer`: across the process boundary the worker takes it over its
    control stream, and on the thread path it lands in the run's inbox - the same
    list `run_turn` reads at the top of each step. False only when no turn is
    running to take it, which is the difference between "the session is edited" and
    "the session is edited and this call will use it".
    """
    payload = payload if isinstance(payload, dict) else {}
    with _lock:
        run = _turns.get(sid)
    if run is None:
        return False
    worker = run.get("worker")
    if worker is not None and worker.brain(payload):
        return True
    if worker is not None:
        # A worker that exists but is not handshaken yet: the driver pushes these
        # before it starts reading events, so the edit cannot be lost to ordering.
        run.setdefault("brain_pending", []).append(payload)
        return True
    # The thread path shares this list with the loop, which reads it per step.
    run.setdefault("brain_inbox", []).append({"kind": "brain", **payload})
    return True


def write_transcript(sid: str, edited: list, stamp: str | None = None) -> dict:
    """Make an edited transcript be the session. The one way to change a past.

    There is no other route and nothing to arm first: the panel shows these rows,
    writing them updates the record, and a turn in flight is handed the same list
    for its next call. The order is the design - record first, loop second - so the
    two cannot end up holding different versions of the same conversation, and a
    window that is merely watching the session has nothing to interpret.

    A refused edit changes nothing and says why. Half a transcript applied is worse
    than one that stayed whole.
    """
    rec = store.get(sid)
    if rec is None:
        return {"type": "brain_written", "ok": False, "error": "no such session"}
    if not isinstance(edited, list) or not edited:
        return {"type": "brain_written", "ok": False, "error": "nothing to write"}
    view = _live_view(rec)
    if stamp and view.get("stamp") and stamp != view["stamp"]:
        # The panel is describing rows that are no longer the transcript. Applying
        # them would delete whatever arrived in between, so the save bounces and the
        # panel reloads. This is the only race the panel can lose, and it loses it
        # loudly.
        return {"type": "brain_written", "ok": False,
                "error": "the transcript changed since you read it, reload",
                "stamp": view["stamp"]}
    res = brain_mod.patch(snapshot=view, edited=edited, record=rec.get("messages") or [])
    if res["errors"]:
        return {"type": "brain_written", "ok": False,
                "error": "; ".join(res["errors"][:3]), "rows": len(res["live"])}
    _apply_brain_edits(rec, res["writes"], res["pins"], res["muted"])
    with _lock:
        run = _turns.get(sid)
    if run is not None:
        state = run.get("brain_state")
        if isinstance(state, dict):
            state["pins"] = {**(state.get("pins") or {}), **res["pins"]}
            state["muted"] = set(state.get("muted") or ()) | set(res["muted"])
            state["record"] = rec.get("messages") or []
    took = bool(run is not None) and brain_send(
        sid, {"live": res["live"], "pins": res["pins"], "muted": res["muted"]})
    # The record rows as they now stand: the write happened here, so this *is* the
    # transcript, and a window takes these rather than refetching. Published on the
    # session bus as well, so a second tab following the same conversation follows
    # this write instead of showing a version of it that no longer exists.
    out = {"type": "brain_written", "ok": True, "sid": sid,
           "rows": len(res["live"]), "live": took,
           "writes": len(res["writes"]), "pins": sorted(res["pins"]),
           "muted": sorted(set(res["muted"])),
           "messages": rec.get("messages") or [], "rev": rec.get("rev"),
           "stamp": _live_view(rec).get("stamp")}
    turn_bus.publish(sid, out)
    return out


def brain_view(sid: str) -> dict:
    """The transcript this session would send next. Not a recording of one.

    Built from the record as it stands, with the head the harness generates for it
    and the tool schemas the next call carries. Nothing is stored for the panel and
    nothing is kept after it answers, so there is no copy that can drift from the
    conversation it came from. `running` tells the interface that a turn is in
    flight - the live rows it is streaming belong on the end of this list - and
    `pins`/`muted` name the blocks the harness has been told to say differently.
    """
    rec = store.get(sid)
    if rec is None:
        return {"ok": False, "error": "no such session"}
    with _lock:
        run = _turns.get(sid)
    return {"ok": True, "sid": sid,
            "running": run is not None,
            "pins": sorted(_brain_pins(rec).keys()),
            "muted": sorted(set(rec.get("brain_muted") or [])),
            "view": _live_view(rec)}


def _live_view(rec: dict) -> dict:
    """The wire list this session would send next, assembled the way a turn builds it."""
    from .ai import prompts
    from . import profiles as _profiles

    chat = (rec.get("mode") or "agent") == "chat"
    turn_policy = policy_mod.active(
        autonomy=bool((assistant.autonomy_of(rec) or {}).get("enabled")))
    pins = _brain_pins(rec)
    head = [{"role": "system", "content": prompts.system_prompt(
        rec.get("project"), False, chat=chat, session=rec.get("id") or "",
        policy=turn_policy, variant=_profiles.active_variant())}]
    head_src = [None]
    if pins.get("standing"):
        head[0]["content"] = pins["standing"]
    hist, hist_src = _history_with_src(rec)
    wire = head + hist
    return brain_mod.view(wire=wire,
                          kinds=brain_mod.labels(wire, {id(r): src for r, src in zip(wire, head_src + hist_src)}, {})[0],
                          src=head_src + hist_src,
                          tools=agent.tools_for(False, 0),
                          ref=rec.get("model") or "", budget=0)


def steer(sid: str, text: str) -> bool:
    """Accept a mid-turn steer: one id, one persistence, visible states.

    accepted is the socket's; this marks it queued, hands it to the running
    turn (worker stdin across the process boundary, the run's list in thread
    mode) and marks it delivered. The driver marks it applied - the one and
    only place the user row is written - drops it visibly with a stop, or
    promotes it to a new turn when the old one ended without reaching it.
    False only when no turn is running to take it.
    """
    with _lock:
        run = _turns.get(sid)
    if run is None:
        return False
    text = str(text or "")
    steer_id = uuid.uuid4().hex[:8]
    entry = {"id": steer_id, "text": text, "state": "queued"}
    run.setdefault("steers", {})[steer_id] = entry
    run.setdefault("steer_order", []).append(steer_id)
    _steer_state(sid, run, "queued", steer_id)
    man = run.get("manifest")
    if man is not None:
        man.note_steering(text)
    w = run.get("worker")
    carried = False
    if w is not None:
        try:
            carried = bool(w.steer(text, steer_id))
        except TypeError:
            carried = bool(w.steer(text))
    if not carried:
        run["steer"].append({"text": text, "id": steer_id})
        carried = True
    entry["state"] = "delivered"
    _steer_state(sid, run, "delivered", steer_id)
    return True


def shutdown() -> dict:
    """Lifespan shutdown: stop every worker this server spawned.

    A restart that lands the partial transcripts instead of orphaning the
    children. Each worker gets the two-stage stop; its driver's epilogue,
    the transcript save, is given a moment to run before the process exits.
    """
    with _lock:
        sids = sorted(set(_turns) | set(_assistants))
        # The run rows first, then every driver still on the list: a thread
        # whose epilogue already popped its own sid is exactly the one that is
        # still writing when a caller asks for a clean stop.
        threads = [run.get("thread") for run in
                   list(_turns.values()) + list(_assistants.values())]
        threads += [d for d in _drivers if d is not None]
    for sid in sids:
        try:
            cancel(sid)
        except Exception:  # noqa: BLE001
            pass
    for t in threads:
        if t is not None and t.is_alive():
            try:
                t.join(timeout=3.0)
            except Exception:  # noqa: BLE001
                pass
    return {"stopped": sids}

# ── the busy-session queue ───────────────────────────────────────────────
# `start_turn` puts a refused-by-busy prompt into `session_queue` when the
# person asked for a line to wait in; the epilogue below is what takes it out
# again. The whole mechanism lives at the file's end because every line above
# it is cited by number in the documentation, and a helper's neighbourhood is
# not worth walking those citations off their claims.


def _publish_queue(sid: str) -> None:
    """Tell every viewer of this session what is waiting, as one state event.

    A state rather than an add/remove pair of deltas: a window that opens
    mid-turn replays the bus and must land on the truth, not on a half of it.
    With no bus (the turn ended already, nobody watching) the dock is served by
    `queue_state`, so the publish is a convenience and never the record.
    """
    turn_bus.publish(sid, {"type": "queue", "sid": sid,
                           "enabled": config.queue_busy(),
                           "items": session_queue.pending(sid)})


def _deliver_queue(sid: str, loop) -> None:
    """Start the next queued prompt once this turn has fully retired.

    One message per turn end, in the order the person typed them: the delivered
    turn's own epilogue takes the next. The wait is for the registry row, the
    same race `_promote_steering` waits out - a start that arrived before this
    run popped its own row would find the session busy and lose the message.
    A start that still refuses puts the prompt back at the head rather than
    dropping it, because the person's words are the durable thing here.
    """
    if not config.queue_busy():
        return
    deadline = time.time() + 10
    while sid in _turns and time.time() < deadline:
        time.sleep(0.05)
    item = session_queue.pop(sid)
    if item is None:
        return
    _publish_queue(sid)
    if store.get(sid) is None:
        # The session is gone: its waiting prompts go with it, said plainly
        # rather than kept as a file no transcript will ever read.
        session_queue.clear(sid)
        return
    res = start_turn(sid, store.get(sid) or {}, item.get("text") or "",
                     item.get("images") or None, loop=loop,
                     origin=str(item.get("origin") or "you"))
    if not res.get("ok") and not res.get("queued"):
        session_queue.restore(sid, item)
        _publish_queue(sid)


def queue_state(sid: str) -> dict:
    """What waits, for the dock's first paint and for any caller."""
    return {"ok": True, "sid": sid, "enabled": config.queue_busy(),
            "items": session_queue.pending(sid)}


def queue_cancel(sid: str, item_id: str) -> dict:
    """Take one message out of the line. It never runs and never reappears."""
    gone = session_queue.remove(sid, item_id)
    _publish_queue(sid)
    return {"ok": bool(gone), "removed": item_id if gone else "",
            "items": session_queue.pending(sid)}


def queue_front(sid: str, item_id: str) -> dict:
    """Move a waiting message to the head: the person's own reordering."""
    moved = session_queue.front(sid, item_id)
    _publish_queue(sid)
    return {"ok": bool(moved), "items": session_queue.pending(sid)}


def queue_send_now(sid: str, item_id: str, loop=None) -> dict:
    """Run one waiting message next, or now if the session is idle.

    Idle: the item leaves the queue and starts as an ordinary turn. Busy: it
    moves to the head, so it is the next turn this session runs, and the reply
    says which of the two happened rather than leaving the dock to guess.
    `loop` is the server's event loop, carried by the socket handler: a turn
    publishes through it, and a thread with no running loop of its own cannot
    invent one.
    """
    items = session_queue.pending(sid)
    item = next((r for r in items if r.get("id") == item_id), None)
    if item is None:
        return {"ok": False, "error": "that message is no longer queued"}
    if session_state.busy(sid):
        session_queue.front(sid, item_id)
        _publish_queue(sid)
        return {"ok": True, "moved": True, "items": session_queue.pending(sid)}
    session_queue.remove(sid, item_id)
    _publish_queue(sid)
    res = start_turn(sid, store.get(sid) or {}, item.get("text") or "",
                     item.get("images") or None, origin=str(item.get("origin") or "you"))
    if not res.get("ok"):
        session_queue.restore(sid, item)
        _publish_queue(sid)
        return {"ok": False, "error": res.get("error") or "the turn could not start"}
    return {"ok": True, "started": True, "items": session_queue.pending(sid)}
