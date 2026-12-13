"""The Bonsai harness: a tiny, self-contained web app mounted at /bonsai.

It is NOT a fork of Tacit and NOT a second server. It runs inside the same
process, imports the same modules (engine, store, agent, session_memory,
context_capsule) and treats the parent Tacit as upstream: same files, same
sessions, same model. What it adds is a focused loop where session-episodic
memory is ALWAYS on - no global preference to flip, no profile to switch. That
is the whole point: enabling the plugin gives you a working small-context,
big-memory chat at /bonsai, and touching nothing else.

Why a sub-app rather than the main loop: the main Tacit agent must stay exactly
as it is for everyone else. The memory pipeline is opt-in per call there
(`run_turn(..., memory=False)` default). Here it is simply always on, and the UI
is the memory report so the person can SEE what was paged in, not trust it.
"""

from __future__ import annotations

import json

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from backend import agent, config, session_memory, store


def _drive_turn(messages, project, ref, sid):
    """Run one memory-backed Tacit turn. Blocking (it drives the whole loop), so
    it runs in a threadpool - the harness shares the parent server's event loop
    and must never stall it while a model round is in flight."""
    parts, error = [], None
    for ev in agent.run_turn(messages, project=project, ref=ref, chat=False,
                             session=sid, memory=True, max_steps=8):
        kind = ev.get("type")
        if kind == "text":
            parts.append(ev.get("delta") or "")
        elif kind == "error":
            error = ev.get("message")
    return "".join(parts).strip(), error


def build_app() -> FastAPI:
    app = FastAPI(title="Bonsai harness", docs_url=None, redoc_url=None)

    @app.get("/", response_class=HTMLResponse)
    def index():
        return _PAGE

    @app.post("/api/turn")
    async def turn(req: Request):
        body = await req.json()
        text = str(body.get("text") or "").strip()
        sid = str(body.get("session") or "").strip()
        project = str(body.get("project") or "").strip() or None
        ref = body.get("ref") or None
        if not text:
            return JSONResponse({"ok": False, "error": "empty input"}, status_code=400)
        # Reuse the parent's session store: a /bonsai session is a Tacit session.
        rec = store.get(sid) if sid else None
        if rec is None:
            rec = store.create(title="Bonsai", model=ref or "", mode="agent")
        messages = list(rec.get("messages") or [])
        messages.append({"role": "user", "content": text})
        try:
            reply, error = await run_in_threadpool(_drive_turn, messages, project, ref, rec["id"])
        except Exception as exc:  # noqa: BLE001 - surface, never crash the mount
            reply, error = "", f"{type(exc).__name__}: {exc}"
        store.save(rec)
        report = session_memory.report(rec["id"])
        return {"ok": error is None, "session": rec["id"],
                "reply": reply, "error": error, "memory": report}

    @app.get("/api/memory")
    def memory(session: str = ""):
        if not session:
            return {"ok": False, "error": "session required"}
        return {"ok": True, "report": session_memory.report(session)}

    @app.post("/api/maintain")
    async def maintain(req: Request):
        sid = str((await req.json()).get("session") or "").strip()
        if not sid:
            return JSONResponse({"ok": False, "error": "session required"}, status_code=400)
        return {"ok": True, "result": session_memory.maintain(sid, force=True)}

    return app


_PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Bonsai</title><style>
:root{color-scheme:dark}body{font:14px/1.5 ui-sans-serif,system-ui;margin:0;background:#14171a;color:#e3e7eb}
.wrap{max-width:820px;margin:0 auto;padding:16px}h1{font-size:16px;margin:0 0 4px}
.sub{color:#99a1ab;font-size:12px;margin-bottom:12px}
#log{display:flex;flex-direction:column;gap:8px;margin-bottom:12px}
.msg{padding:8px 10px;border-radius:8px;background:#191d22;border:1px solid #252a31;white-space:pre-wrap}
.msg.user{background:#1b2732}
.bar{display:flex;gap:8px}input{flex:1;padding:9px 10px;border-radius:8px;border:1px solid #343b44;background:#191d22;color:#e3e7eb}
button{padding:9px 14px;border-radius:8px;border:1px solid #343b44;background:#191d22;color:#5fd38a;cursor:pointer}
#mem{margin-top:14px;font:12px ui-monospace,monospace;color:#99a1ab;white-space:pre-wrap;border-top:1px solid #252a31;padding-top:10px}
</style></head><body><div class=wrap>
<h1>Bonsai harness</h1><div class=sub>Small 16k window, persistent session memory. Tacit as upstream, memory always on.</div>
<div id=log></div>
<div class=bar><input id=in placeholder="say something; it remembers across the whole session" autofocus>
<button onclick=send()>Send</button></div>
<div id=mem>memory: (start a turn to see what is paged in)</div>
<script>
let session="";
function add(role,txt){const d=document.createElement("div");d.className="msg "+role;d.textContent=txt;log.appendChild(d);}
function mem(m){const c=m.counts;mem_.textContent=`events ${c.events} · facts ${c.facts} (${m.active_facts} active, ${m.archived_facts} archived, ${m.superseded_facts} superseded) · entities ${c.entities} · summaries ${c.summaries} · budget ${m.budget} tok · maintenance through event ${m.maintenance.last_seq} (every ${m.maintenance.every})`;}
const log=document.getElementById("log"),inp=document.getElementById("in"),mem_=document.getElementById("mem");
async function send(){const t=inp.value.trim();if(!t)return;add("user",t);inp.value="";
 const r=await fetch("api/turn",{method:"POST",headers:{"content-type":"application/json"},
   body:JSON.stringify({text:t,session})});
 const j=await r.json();session=j.session;add("bot",j.reply||("ERROR: "+(j.error||"no reply")));mem(j.memory);}
inp.addEventListener("keydown",e=>{if(e.key==="Enter")send();});
</script></div></body></html>"""
