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

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from backend import agent, config, session_memory, store

# Harness settings live under one prefs key, separate from the main app's.
_PREF_KEY = "bonsaiHarness"
_DEFAULTS = {"theme": "dark", "model": "", "thinking": "high", "memoryBudget": 900}
_MAX_STEPS = 12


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
        return {"ok": True, "settings": _settings(),
                "thinking_levels": list(config.REASONING_EFFORT.keys())}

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
        store.remove(sid)
        return {"ok": True}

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

        messages = list(rec.get("messages") or [])
        messages.append({"role": "user", "content": text})

        def gen():
            reply = []
            try:
                for ev in agent.run_turn(messages, project=project, ref=ref, chat=False,
                                         session=rec["id"], memory=True,
                                         reasoning=config.reasoning_for(thinking) if thinking else None,
                                         max_steps=_MAX_STEPS):
                    if ev.get("type") == "text":
                        reply.append(ev.get("delta") or "")
                    yield "data: " + json.dumps(ev, default=str) + "\n\n"
            except Exception as exc:  # noqa: BLE001 - surface, never hang the stream
                yield "data: " + json.dumps({"type": "error", "message": f"{type(exc).__name__}: {exc}"}) + "\n\n"
            finally:
                # run_turn does not append the assistant row to the caller's list,
                # so persist the reply we streamed, then the whole transcript.
                text_out = "".join(reply).strip()
                if text_out:
                    messages.append({"role": "assistant", "content": text_out})
                rec["messages"] = messages
                store.save(rec)
                yield "data: " + json.dumps({"type": "turn_end", "session": rec["id"],
                                             "memory": session_memory.report(rec["id"])}) + "\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app
