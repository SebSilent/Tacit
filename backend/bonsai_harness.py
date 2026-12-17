"""The Bonsai harness: a dedicated, specialized web app for the 16k Bonsai model,
mounted at /bonsai on the parent Tacit server.

It is NOT a copy of the Tacit front-end and NOT a second server. It is a focused
harness that reuses Tacit's backend - the same engine, the same session store,
the same session_memory - but presents only what a small-context, big-memory
model needs: sessions, a streaming chat, a model picker, themes, settings, and
a memory inspector that shows what is paged into the 16k window each turn.

Deliberately leaner than Tacit: no assistant/autonomy, no brain, no delegation,
no plan mode. Those are power features for a long-context agent; a 16k harness
is about the conversation and its memory, so that is all it surfaces.

Every turn runs agent.run_turn(memory=True): the small-context capsule (a fresh
16k briefing) plus session-episodic memory, always on, with no global preference
to flip. Sessions created here are tagged `bonsai` so they are listed and driven
by this harness alone.
"""

from __future__ import annotations

import json
import threading
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend import agent, config, session_memory
from backend import desk_runtime, mind_store
from backend import thinking as thinking_mod
from backend import bonsai_store as store

# Harness settings live under one prefs key, separate from the main app's.
_PREF_KEY = "bonsaiHarness"
_DEFAULTS = {"theme": "dark", "model": "", "thinking": "high", "memoryBudget": 900}
_MAX_STEPS = 12
# The desk window: the model's real context limit, minus headroom for the
# tool schemas the loop attaches and the reserved output (the compiler's own
# budget law adds the rest). Resolved from the model card; 16k is the v0
# default when the card does not know better.
_DESK_WINDOW_DEFAULT = 16384

# The desk's standing section. The old turn endpoint never built a system row,
# so every fresh briefing left for the model without any operating contract
# (capsule.view only retains a standing prompt the caller already built). This
# is the contract that always leads a request from here: the transcript is an
# audit log the model never sees; what it sees is TASK STATE (harness-tracked),
# the goal, memory and one action. Placeholder text for Desk v1's
# OPERATING_CONTRACT - the exact wording is frozen with the model agent (I-001).
STANDING = (
    "You are the Bonsai agent: a small-context reasoning engine in a 16k window.\n"
    "This request is a fresh briefing, not the transcript. Everything durable is "
    "outside the window: session memory pages back what matters and TASK STATE "
    "tracks what the harness has verified this turn.\n"
    "Rules:\n"
    "- Trust TASK STATE and the memory block over your recollection; the window "
    "is not the memory.\n"
    "- Make exactly one tool call per reply. When the task is complete, reply "
    "`DONE: <one-line summary>` with no tool call.\n"
    "- Never state a file's contents, a test result or a command's exit outcome "
    "you have not run or read this task.\n"
    "- Facts the next turn must know exactly (values, paths, IDs) are already "
    "kept by the harness; state them plainly in your narration.")

_STANDING_ROW = {"role": "system", "content": STANDING}

# One cancel flag per session, so a Stop in the UI interrupts the run_turn that is
# streaming for that session. Keyed by session id; cleared when the turn ends.
_STOP: dict[str, threading.Event] = {}
_STOP_LOCK = threading.Lock()


def _desk_window(ref: str | None) -> int:
    """The model's real context window for the desk budget law."""
    try:
        window = int((config.resolve_model(ref) or {}).get("contextWindow") or 0)
    except Exception:  # noqa: BLE001
        window = 0
    return window or _DESK_WINDOW_DEFAULT


def _stop_event(sid: str) -> threading.Event:
    with _STOP_LOCK:
        ev = _STOP.get(sid)
        if ev is None:
            ev = threading.Event()
            _STOP[sid] = ev
        return ev


def _clear_stop(sid: str) -> None:
    with _STOP_LOCK:
        _STOP.pop(sid, None)


def _settings() -> dict:
    s = dict(_DEFAULTS)
    try:
        s.update(config.prefs().get(_PREF_KEY) or {})
    except Exception:  # noqa: BLE001
        pass
    return s


def _save_settings(patch: dict) -> dict:
    cur = _settings()
    for k in _DEFAULTS:
        if k in patch:
            cur[k] = patch[k]
    config.save_prefs({_PREF_KEY: cur})
    # the memory budget is read live by session_memory.build_context via this pref
    if "memoryBudget" in patch:
        try:
            config.save_prefs({"sessionMemoryBudget": int(patch["memoryBudget"])})
        except (TypeError, ValueError):
            pass
    return cur


def _is_bonsai(rec: dict) -> bool:
    return bool(rec.get("bonsai"))


def build_app() -> FastAPI:
    app = FastAPI(title="Bonsai harness", docs_url=None, redoc_url=None)

    static_dir = config.STATIC_DIR / "bonsai"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="bonsai-static")

    @app.get("/", response_class=HTMLResponse)
    def index():
        page = static_dir / "index.html"
        if not page.exists():
            return HTMLResponse("<h1>Bonsai harness</h1><p>static/bonsai/index.html missing</p>",
                                status_code=500)
        return HTMLResponse(page.read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-cache"})

    # ── models + settings ────────────────────────────────────────────────
    @app.get("/api/models")
    def models():
        rows = config.model_list()
        return {"ok": True, "models": [
            {"id": m["id"], "name": m.get("name") or m["id"],
             "contextWindow": m.get("contextWindow") or 0,
             "reasoning": bool(m.get("reasoning"))} for m in rows]}

    @app.get("/api/settings")
    def get_settings():
        return {"ok": True, "settings": _settings()}

    @app.get("/api/thinking")
    def thinking_levels(model: str = ""):
        """What this model actually accepts, discovered from the model itself.

        The old bug: the harness offered a hardcoded ladder (…high, max) and sent
        the raw name, but a model's chat template only takes the names it lists -
        Qwen4 accepts xhigh/medium/low and raises a 500 on "max". So probe the
        model once (thinking.ensure keeps only names that don't error), offer just
        those, and clamp anything already stored to the nearest real rung. Same
        machinery the main harness uses; nothing model-specific is hardcoded here.
        """
        ref = (model or _settings().get("model") or "").strip() or None
        try:
            thinking_mod.ensure(ref, probe=True, deep=True)
        except Exception:  # noqa: BLE001 - never block the picker on a failed probe
            pass
        return {"ok": True, "model": ref or "", "levels": thinking_mod.levels(ref),
                "default": thinking_mod.default_level(ref) or "default"}

    @app.put("/api/settings")
    async def put_settings(req: Request):
        return {"ok": True, "settings": _save_settings(await req.json())}

    # ── sessions (bonsai-tagged only) ────────────────────────────────────
    @app.get("/api/sessions")
    def sessions():
        rows = [r for r in store.list_sessions() if _is_bonsai(store.get(r["id"]) or {})]
        rows.sort(key=lambda r: r.get("updated") or 0, reverse=True)
        return {"ok": True, "sessions": [
            {"id": r["id"], "title": r.get("title") or "New session",
             "model": r.get("model") or "", "updated": r.get("updated") or 0,
             "messages": len((store.get(r["id"]) or {}).get("messages") or [])}
            for r in rows]}

    @app.post("/api/sessions")
    async def create_session(req: Request):
        body = await req.json()
        s = _settings()
        rec = store.create(title=str(body.get("title") or "Bonsai session"),
                           model=str(body.get("model") or s.get("model") or ""),
                           mode="agent", thinking=str(body.get("thinking") or s.get("thinking") or "high"))
        if rec is None:
            return JSONResponse({"ok": False, "error": "could not create session"}, status_code=500)
        rec["bonsai"] = True
        store.save(rec)
        return {"ok": True, "session": {"id": rec["id"], "title": rec["title"],
                                        "model": rec.get("model"), "messages": []}}

    @app.get("/api/sessions/{sid}")
    def get_session(sid: str):
        rec = store.get(sid)
        if not rec or not _is_bonsai(rec):
            return JSONResponse({"ok": False, "error": "no such bonsai session"}, status_code=404)
        return {"ok": True, "session": {
            "id": rec["id"], "title": rec.get("title"), "model": rec.get("model") or "",
            "thinking": rec.get("thinking") or "high", "project": rec.get("project") or "",
            "messages": rec.get("messages") or []}}

    @app.patch("/api/sessions/{sid}")
    async def patch_session(sid: str, req: Request):
        rec = store.get(sid)
        if not rec or not _is_bonsai(rec):
            return JSONResponse({"ok": False, "error": "no such bonsai session"}, status_code=404)
        body = await req.json()
        for k in ("title", "model", "thinking", "project"):
            if k in body:
                rec[k] = body[k]
        store.save(rec)
        return {"ok": True}

    @app.delete("/api/sessions/{sid}")
    def delete_session(sid: str):
        rec = store.get(sid)
        if rec and _is_bonsai(rec):
            session_memory.forget_session(sid)
            # the mind dies with its session (no resurrection, same rule as
            # episodic memory); a failure here still deletes the session
            try:
                mind_store.drop(sid)
            except Exception:  # noqa: BLE001
                pass
        store.remove(sid)
        return {"ok": True}

    # ── mind inspector (H-017) ───────────────────────────────────────────
    @app.get("/api/mind/{sid}")
    def mind_report(sid: str):
        rec = store.get(sid)
        if not rec or not _is_bonsai(rec):
            return JSONResponse({"ok": False, "error": "no such bonsai session"},
                                status_code=404)
        try:
            mind_store.create(sid)  # lazy: a session with no turns yet has no mind
            from backend import mind_daemons
            searches = []
            with mind_store._Conn(sid) as con:
                rows = con.execute("SELECT search_id, question, status, steps"
                                   " FROM searches ORDER BY ts DESC LIMIT 6"
                                   ).fetchall()
                searches = [dict(r) for r in rows]
            doctrine = []
            with mind_store._Conn(sid) as con:
                drows = con.execute("SELECT doctrine_id, title, status,"
                                    " version FROM doctrine"
                                    " ORDER BY created DESC LIMIT 6"
                                    ).fetchall()
                doctrine = [dict(r) for r in drows]
            return {"ok": True, "mind": {
                "events": mind_store.event_count(sid),
                "revision": mind_store.revision(sid),
                "ledger": mind_store.ledger_all(sid),
                "pins": mind_store.get_pins(sid),
                "tasks": mind_store.task_list(sid),
                "scratch": mind_store.scratch_all(sid),
                "verdicts": mind_store.recent_commit_verdicts(sid),
                "conflicts": mind_daemons.open_conflicts(sid),
                "prefetch": mind_daemons.prefetch_stats(sid),
                "searches": searches,
                "doctrine": doctrine,
                "check": mind_store.check(sid)}}
        except Exception as exc:  # noqa: BLE001 - never hide a corrupt mind
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ── memory inspector ─────────────────────────────────────────────────
    @app.get("/api/memory/{sid}")
    def memory_report(sid: str):
        return {"ok": True, "report": session_memory.report(sid)}

    @app.post("/api/memory/{sid}/recall")
    async def memory_recall(sid: str, req: Request):
        q = str((await req.json()).get("query") or "")
        hits = session_memory.recall(sid, q, limit_facts=12)
        return {"ok": True, "hits": [{"kind": h["kind"], "text": h["text"],
                                     "salience": h.get("salience")} for h in hits]}

    @app.post("/api/memory/{sid}/remember")
    async def memory_remember(sid: str, req: Request):
        body = await req.json()
        res = session_memory.remember(sid, str(body.get("fact") or ""),
                                      kind=str(body.get("kind") or "fact"))
        return {"ok": bool(res.get("ok")), **res}

    @app.post("/api/memory/{sid}/maintain")
    def memory_maintain(sid: str):
        return {"ok": True, "result": session_memory.maintain(sid, force=True)}

    # ── invocation accounting (H-003) ────────────────────────────────────
    @app.get("/api/invocations/{sid}")
    def invocations(sid: str):
        """Every model call this session has made, with the request accounting."""
        rec = store.get(sid)
        if not rec or not _is_bonsai(rec):
            return JSONResponse({"ok": False, "error": "no such bonsai session"}, status_code=404)
        rows = store.read_invocations(sid)
        return {"ok": True, "calls": len(rows), "invocations": rows}

    # ── the turn: SSE stream of run_turn(memory=True) ────────────────────
    @app.post("/api/turn")
    async def turn(req: Request):
        body = await req.json()
        sid = str(body.get("session") or "").strip()
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "empty input"}, status_code=400)
        rec = store.get(sid) if sid else None
        if rec is None or not _is_bonsai(rec):
            s = _settings()
            rec = store.create(title=text[:40] or "Bonsai session",
                               model=str(body.get("model") or s.get("model") or ""),
                               mode="agent", thinking=str(body.get("thinking") or s.get("thinking") or "high"))
            rec["bonsai"] = True
            store.save(rec)
        ref = body.get("model") or rec.get("model") or _settings().get("model") or None
        thinking = body.get("thinking") or rec.get("thinking") or None
        project = rec.get("project") or None

        # New-user guard: with no model chosen and none configured, the engine
        # would fail deep inside a stream. Say it plainly up front instead.
        if not ref and not config.model_list():
            return JSONResponse({"ok": False, "error":
                                 "no model is configured. Add a provider/model in Tacit "
                                 "Settings, then pick it in the Bonsai model list."},
                                status_code=400)

        # The transcript is the audit log; the desk is what the model receives.
        # H-005 first: the mind must EXIST before the desk compiles against
        # it. The audit log is the transcript; the desk is what the model
        # receives; the mind is the substrate - and neither may break a turn.
        turn_id = uuid.uuid4().hex[:12]
        try:
            mind_store.create(rec["id"])
        except Exception:  # noqa: BLE001
            pass
        # The one seam: the DESK is the default request (compiled from the
        # session's mind, with the model's queued pages honoured first). A
        # desk that cannot fit yields to the legacy briefing EXPLICITLY -
        # announced in stream, never a silent downgrade. Variant B, always:
        # the percept rides as its own user row, so every served template
        # (llama-prism included) accepts the request.
        desk_used = False
        desk_note = ""
        own_rows_start = 0
        try:
            built = desk_runtime.build_request(
                rec["id"], rec["id"], text,
                model_profile=ref or "ternary-bonsai-27b",
                window=_desk_window(ref), tools=None, variant="B")
            desk_used = True
            desk_note = ("desk " + built["desk"]["hash"][:14]
                         + (f" · paged {len(built['paged'])}"
                            if built["paged"] else ""))
            messages = list(built["messages"])
            own_rows_start = 1  # [0] is the desk system row
        except Exception as build_exc:  # noqa: BLE001 - fallback is loud
            head = [_STANDING_ROW] + list(rec.get("messages") or [])
            head.append({"role": "user", "content": text})
            messages = head
            own_rows_start = len(head) - 1
            desk_note = (f"legacy briefing: desk build refused "
                         f"({type(build_exc).__name__})")
        stop = _stop_event(rec["id"])
        stop.clear()
        # The session-episodic store stays the console's secondary projection
        # (its Inspector tabs read it): the user row lands here directly, the
        # loop's tail commit covers the rest in either mode.
        try:
            session_memory.record(rec["id"], [{"role": "user", "content": text}],
                                  project=project or "")
        except Exception:  # noqa: BLE001
            pass
        # N6 durability: the percept lands in the mind BEFORE the stream
        # starts. The model rows still flow through the generator's finally
        # when it runs, but a client disconnect or a process kill can cancel
        # a generator blocked in the engine call -- its finally is then never
        # reached -- so the percept must not ride on it. Idempotent by the
        # stable id; the generator's own ingest skips row 0 by that id on a
        # clean completion.
        try:
            mind_store.record_event(rec["id"],
                                    ext_id=f"{rec['id']}/{turn_id}/0",
                                    role="user", text=text)
        except Exception:  # noqa: BLE001 - memory must never break a turn
            pass
        # A marker the loop arms: its finally then commits the tail the last
        # briefing never indexed - the final tool calls and their results.
        pointer: dict = {}
        # One accounting row per model call this turn makes (H-003): what the
        # request carried, including tool schemas and the reserved output.
        invocations: list = []

        def gen():
            reply = []
            yield "data: " + json.dumps({"type": "notify", "level": "info",
                                         "message": desk_note}) + "\n\n"
            # Clamp the stored level to what THIS model accepts before it reaches the
            # chat template (a raw "max" on Qwen4 is a 500). thinking_mod.send maps a
            # name to the nearest rung the model actually lists; "default" sends nothing.
            wire = config.reasoning_for(thinking) if thinking else None
            if wire:
                try:
                    wire = thinking_mod.send(ref, wire)
                except Exception:  # noqa: BLE001 - fall back to the unclamped name
                    pass
            try:
                for ev in agent.run_turn(messages, project=project, ref=ref, chat=False,
                                         session=rec["id"], memory=not desk_used,
                                         stop=stop,
                                         reasoning=wire if thinking else None,
                                         max_steps=_MAX_STEPS, memory_pointer=pointer,
                                         invocation_log=invocations,
                                         desk_mode=desk_used):
                    if ev.get("type") == "text":
                        reply.append(ev.get("delta") or "")
                    yield "data: " + json.dumps(ev, default=str) + "\n\n"
                    if stop.is_set():
                        yield "data: " + json.dumps({"type": "cancelled"}) + "\n\n"
                        break
            except Exception as exc:  # noqa: BLE001 - surface, never hang the stream
                yield "data: " + json.dumps({"type": "error", "message": f"{type(exc).__name__}: {exc}"}) + "\n\n"
            finally:
                # run_turn does not append the assistant row to the caller's list,
                # so persist the reply we streamed, then the whole transcript.
                # The stored copy is `messages` minus the standing desk row (an
                # identity test peels exactly that row back off), so the session
                # keeps what happened - tool steps included - and nothing else.
                text_out = "".join(reply).strip()
                if text_out:
                    final = {"role": "assistant", "content": text_out}
                    messages.append(final)
                    # F2: the final assistant text reaches session memory here,
                    # directly - the model's own output must be recoverably
                    # indexed even when the turn ended without another briefing.
                    try:
                        session_memory.record(rec["id"], [final], project=project or "")
                    except Exception:  # noqa: BLE001 - memory must never break a turn
                        pass
                # The stored transcript is this turn's own contribution
                # (user row, model rows) — the desk system row and the desk
                # briefing are request assembly, never history.
                rec["messages"] = [m for m in messages
                                   if m.get("role") != "system"]
                # H-005: the turn's whole wire contribution (user row first,
                # then every loop-appended row, then the final assistant row)
                # lands in the mind under per-row stable ids. Ingestion is
                # best-effort: the audit log is the transcript, the mind is
                # the substrate, and neither may break a turn.
                try:
                    mind_store.record_rows(rec["id"], prefix=f"{rec['id']}/{turn_id}",
                                           rows=messages[own_rows_start:],
                                           start_index=0)
                except Exception:  # noqa: BLE001
                    pass
                # The directive seam: the model's final reply is parsed and
                # its directives + delta executed (bounded; verdicts render
                # into the NEXT desk automatically).
                if text_out:
                    try:
                        results = desk_runtime.process_reply(
                            rec["id"], text_out, task_id=rec["id"])
                        yield "data: " + json.dumps({"type": "directives",
                                                     "result": results}) + "\n\n"
                    except Exception as exc:  # noqa: BLE001
                        yield "data: " + json.dumps(
                            {"type": "notify", "level": "warn",
                             "message": f"directive processing failed: "
                                        f"{type(exc).__name__}: {exc}"}) + "\n\n"
                store.save(rec)
                # The turn's request accounting lands with its memory: every
                # model call's estimate is appended, and the turn_end event
                # carries the rollup so the console shows it live.
                n_logged = store.append_invocations(rec["id"], invocations)
                _clear_stop(rec["id"])
                rollup = {"calls": len(invocations)}
                if invocations:
                    rollup["reserved_total"] = sum(int(r.get("reserved_total") or 0)
                                                   for r in invocations)
                    rollup["conversation_rows"] = sum(int(r.get("conversation_rows") or 0)
                                                      for r in invocations)
                yield "data: " + json.dumps({"type": "turn_end", "session": rec["id"],
                                             "memory": session_memory.report(rec["id"]),
                                             "invocations": rollup}) + "\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/cancel/{sid}")
    def cancel(sid: str):
        """Interrupt the turn streaming for this session. run_turn checks the flag
        between steps and at the next model boundary, so this stops promptly."""
        with _STOP_LOCK:
            ev = _STOP.get(sid)
        if ev is None:
            return {"ok": False, "error": "no active turn for this session"}
        ev.set()
        return {"ok": True}

    return app
