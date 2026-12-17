"""The Bonsai harness: a dedicated, specialized web app at /bonsai for the 16k
Bonsai model. It reuses Tacit's backend (engine, store, session_memory, agent)
but has its own front-end and API, and runs every turn with memory always on.

These tests stub the model (engine.stream_chat) the way the rest of the suite
does, and drive the harness through FastAPI's TestClient. They prove: the harness
serves its OWN UI (not a copy of Tacit's), the API works end to end, a turn
records to session memory and persists the transcript, and the default main-Tacit
path still records nothing.
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import agent, bonsai_harness, bonsai_store, config, mind_store, \
    plugin_manager, session_memory  # noqa: E402
from backend.ai import engine  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


def _mind_events(sid: str) -> list[dict]:
    """The session mind's events in insertion order (ext_id, role, text)."""
    con = sqlite3.connect(str(mind_store._db_path(sid)))
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute(
            "SELECT ext_id, role, text FROM events ORDER BY rowid")]
    finally:
        con.close()


class BonsaiHarnessTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        home = Path(self._tmp.name) / "home"
        home.mkdir(parents=True, exist_ok=True)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self._orig_stream = engine.stream_chat
        self._orig_tool = agent.call_tool
        self.addCleanup(self._restore_engine)
        engine.stream_chat = lambda msgs, **k: iter(
            [{"type": "text", "delta": "SQLite, pool of 8."}, {"type": "done", "model": None}])
        agent.call_tool = lambda name, a, ctx, out, call=None: (out.__setitem__("result", "ok"), iter([]))[1]

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _restore_engine(self):
        engine.stream_chat = self._orig_stream
        agent.call_tool = self._orig_tool

    def _client(self):
        from fastapi.testclient import TestClient
        return TestClient(bonsai_harness.build_app())

    def _sse(self, client, sid, text):
        out = []
        # a model is passed so the no-provider guard does not fire; the engine is
        # stubbed in setUp, so the ref only has to be non-empty.
        with client.stream("POST", "/api/turn",
                           json={"session": sid, "text": text, "model": "test/model"}) as r:
            for line in r.iter_lines():
                if line.startswith("data:"):
                    out.append(json.loads(line[5:].strip()))
        return out

    # ── it is a dedicated harness, not a copy of Tacit ──
    def test_serves_its_own_ui(self):
        c = self._client()
        r = c.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/bonsai/static/bonsai.js", r.text)
        self.assertIn("Bonsai", r.text)
        # it must NOT be the main Tacit SPA
        self.assertNotIn("/static/app.js", r.text)
        self.assertEqual(c.get("/static/bonsai.css").status_code, 200)
        self.assertEqual(c.get("/static/bonsai.js").status_code, 200)
        # The redesigned console keeps the whole harness surface, not just a chat box.
        for marker in ('id="sessionSearch"', 'id="themeGallery"', 'id="memorySummary"',
                       'data-memtab="facts"', 'data-memtab="activity"', 'data-memtab="mind"',
        'id="confirmModal"'):
            self.assertIn(marker, r.text)
        js = c.get("/static/bonsai.js").text
        self.assertIn("/remember", js)       # explicit memory writes are exposed
        self.assertIn("tool_progress", js)   # live tool output remains visible
        self.assertIn("TacitMarkdown", js)   # share the parent's tested renderer

    def test_settings_modal_starts_closed_and_is_closable(self):
        # The old bug: .modal{display:flex} overrode the hidden attribute, so the
        # settings dialog was stuck open. The markup must ship it hidden, and the
        # stylesheet must actually honour [hidden].
        c = self._client()
        self.assertIn('id="settingsModal" class="modal" hidden', c.get("/").text)
        css = c.get("/static/bonsai.css").text
        self.assertIn(".modal[hidden]", css)
        self.assertIn("display: none", css.split(".modal[hidden]")[1][:40])

    def test_collect_mounts_exposes_bonsai(self):
        plugin_manager.enable("bonsai")
        self.assertIn("/bonsai", [p for p, _ in plugin_manager.collect_mounts()])

    # ── sessions are the harness's OWN, isolated from main Tacit ──
    def test_sessions_are_isolated_from_main_store(self):
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        from backend import bonsai_store, store
        # the session lives in the dedicated bonsai store, tagged bonsai
        self.assertTrue(bonsai_store.get(sid).get("bonsai"))
        # it is NOT in main Tacit's store - a harness session is not a main session
        self.assertIsNone(store.get(sid), "bonsai sessions must not leak into main store")
        self.assertNotIn(sid, [s["id"] for s in store.list_sessions()])
        ids = [s["id"] for s in c.get("/api/sessions").json()["sessions"]]
        self.assertIn(sid, ids)

    # ── a turn records memory and persists the transcript ──
    def test_turn_records_and_persists(self):
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        events = self._sse(c, sid, "We decided to use SQLite with a pool of 8.")
        types = [e.get("type") for e in events]
        self.assertIn("text", types)
        self.assertIn("turn_end", types)
        # memory recorded the decision
        rep = c.get("/api/memory/" + sid).json()["report"]
        self.assertGreaterEqual(rep["counts"]["events"], 1)
        self.assertGreaterEqual(rep["counts"]["facts"], 1)
        # transcript persisted: user + assistant
        msgs = c.get("/api/sessions/" + sid).json()["session"]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertIn("SQLite", msgs[1]["content"])

    # ── the desk, F1-F3 fixed ────────────────────────────────────────────
    def test_turn_desk_has_a_standing_contract(self):
        # F1 + H-017 seam: the DEFAULT request is the compiled desk (its
        # OPERATING_CONTRACT is the frozen §2 wording); the legacy fallback
        # keeps the harness STANDING when the desk cannot build.
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        seen = []
        real = engine.stream_chat

        def spy(msgs, **k):
            seen.append(list(msgs))
            return iter([{"type": "text", "delta": "done."}, {"type": "done", "model": None}])
        engine.stream_chat = spy
        try:
            events = self._sse(c, sid, "hello")
        finally:
            engine.stream_chat = real
        self.assertTrue(seen, "the model was never called")
        first = seen[0][0]
        self.assertEqual(first["role"], "system")
        self.assertIn("Bonsai desk system", first["content"],
                      "the desk's OPERATING_CONTRACT leads the request")
        self.assertIn("=== HEADER ===", first["content"])
        self.assertIn("=== /OPERATING_CONTRACT ===", first["content"])
        # the stream announced which briefing was used
        notify = " ".join(e.get("message", "") for e in events
                          if e.get("type") == "notify")
        self.assertTrue(notify.startswith("desk "), notify)
        # every call this turn made saw the desk
        self.assertTrue(all(rows[0]["role"] == "system" for rows in seen))

    def test_stored_transcript_stays_an_audit_log(self):
        # The standing row is desk assembly, not history: the session keeps
        # what happened and nothing else.
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        self._sse(c, sid, "hello")
        msgs = c.get("/api/sessions/" + sid).json()["session"]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])

    def test_final_assistant_reaches_memory(self):
        # F2: the loop never wrote the assistant row; the endpoint persisted it
        # to the store only, so memory's index never saw the model's own answer.
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        self._sse(c, sid, "hello")
        roles = [e["role"] for e in session_memory.recent_events(sid, 10)]
        self.assertIn("assistant", roles)
        last_event = session_memory.recent_events(sid, 1)[0]
        self.assertEqual(last_event["role"], "assistant")
        self.assertIn("SQLite", last_event["text"])

    def test_final_tool_activity_reaches_memory(self):
        # F3: rows are indexed when the NEXT briefing opens; a turn's final
        # tool step ends the turn with no later briefing, so its calls and
        # results used to fall off the index entirely. The loop's commit must
        # put them in - and name the calls that carry no narration.
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        real = engine.stream_chat
        calls = {"used": False}

        def scripted(msgs, **k):
            if not calls["used"]:
                calls["used"] = True
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "c1", "name": "run_shell", "arguments":
                        json.dumps({"command": "echo hi"})}]},
                    {"type": "done", "model": None}])
            return iter([{"type": "text", "delta": "echoed."}, {"type": "done", "model": None}])
        engine.stream_chat = scripted
        try:
            self._sse(c, sid, "run echo hi")
        finally:
            engine.stream_chat = real
        events = session_memory.recent_events(sid, 20)
        names = [e["role"] for e in events]
        self.assertIn("tool", names)
        self.assertIn("assistant", names)
        # the call row itself survived, even with a blank narration
        text = " ".join(str(e["text"]) for e in events)
        self.assertIn("run_shell", text)
        self.assertIn("echo hi", text)

    def test_final_tail_committed_without_a_later_briefing(self):
        # The sharpest form of F3: a step whose rows are appended and whose
        # turn returns in the SAME iteration - an ask hand-back here - has no
        # later briefing to index them. Only the loop's exit commit can, so
        # this is the regression test for the `finally` in run_turn.
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        real = engine.stream_chat

        def scripted(msgs, **k):
            return iter([{"type": "tool_calls", "calls": [
                {"id": "c9", "name": "ask", "arguments":
                    json.dumps({"question": "which database?"})}]},
                {"type": "done", "model": None}])
        engine.stream_chat = scripted
        try:
            self._sse(c, sid, "which database do you need?")
        finally:
            engine.stream_chat = real
        text = " ".join(str(e["text"]) for e in session_memory.recent_events(sid, 20))
        self.assertIn("ask", text)
        self.assertIn("which database", text)

    # ── the mind substrate (H-005/H-007) ─────────────────────────────────
    def test_turn_ingests_wire_rows_into_the_session_mind(self):
        # every wire row the turn contributes lands in .mind under stable
        # per-row ids `sid/<turn>/<index>`; index 0 is the user turn
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        self._sse(c, sid, "hello")
        rep = c.get("/api/mind/" + sid).json()["mind"]
        self.assertEqual(rep["events"], 2)  # user turn + final assistant
        evs = _mind_events(sid)
        self.assertEqual([e["role"] for e in evs], ["user", "assistant"])
        self.assertIn("hello", evs[0]["text"])
        self.assertIn("SQLite", evs[1]["text"])
        self.assertTrue(evs[0]["ext_id"].startswith(f"{sid}/"))
        self.assertTrue(evs[0]["ext_id"].endswith("/0"))
        self.assertTrue(evs[1]["ext_id"].endswith("/1"))
        # both rows share one turn prefix
        self.assertEqual(evs[0]["ext_id"].rsplit("/", 1)[0],
                         evs[1]["ext_id"].rsplit("/", 1)[0])

    def test_session_delete_drops_the_mind(self):
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        self._sse(c, sid, "hello")
        self.assertTrue(mind_store._db_path(sid).exists())
        c.delete("/api/sessions/" + sid)
        self.assertFalse(mind_store._db_path(sid).exists(),
                         "the mind dies with its session")

    def test_mind_report_surfaces_the_full_inspector_surface(self):
        # H-017: one endpoint carries everything the Mind tab renders
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        self._sse(c, sid, "hello")
        mind = c.get("/api/mind/" + sid).json()["mind"]
        for key in ("ledger", "pins", "tasks", "scratch", "verdicts",
                    "conflicts", "prefetch", "searches", "doctrine",
                    "revision", "check"):
            self.assertIn(key, mind)
        self.assertEqual(mind["check"]["quick_check"], "ok")
        self.assertIn("hit_rate", mind["prefetch"])

    def test_mind_endpoint_on_unknown_session_404s(self):
        c = self._client()
        self.assertEqual(c.get("/api/mind/nope").status_code, 404)

    # ── invocation accounting (H-003) ────────────────────────────────────
    def test_every_model_call_leaves_an_accounting_row(self):
        # A turn that makes two model calls (step + closing) must land exactly
        # two accounting rows in the session log, each with the request budget.
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        real = engine.stream_chat
        state = {"n": 0}

        def two_rounds(msgs, **k):
            state["n"] += 1
            if state["n"] == 1:
                return iter([{"type": "text", "delta": "one"},
                             {"type": "tool_calls", "calls": [
                                 {"id": "c1", "name": "run_shell",
                                  "arguments": json.dumps({"command": "ls"})}]},
                             {"type": "done", "model": None}])
            # an empty narration is what forces the closing report path
            return iter([{"type": "done", "model": None}])
        engine.stream_chat = two_rounds
        try:
            events = self._sse(c, sid, "go")
        finally:
            engine.stream_chat = real
        rows = c.get("/api/invocations/" + sid).json()["invocations"]
        # step (tool call) + step (the empty round still billed a call) +
        # closing: a narration-free step is the branch that summons _report()
        self.assertEqual([r["kind"] for r in rows], ["step", "step", "closing"])
        for r in rows:
            self.assertGreater(r["messages_tokens"], 0)
            self.assertIn("reserved_total", r)
            self.assertIn("conversation_rows", r)
            self.assertIn("at", r)
        end = [e for e in events if e.get("type") == "turn_end"][0]
        self.assertEqual(end["invocations"]["calls"], 3)

    def test_desk_replays_no_historical_rows(self):
        # Rung 1 in one number: whatever the earlier transcript holds, a turn's
        # request carries only its own capsule - the goal row and memory, never
        # previous turns' message rows.
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        real = engine.stream_chat

        def quiet(msgs, **k):
            return iter([{"type": "text", "delta": "noted."}, {"type": "done", "model": None}])
        engine.stream_chat = quiet
        try:
            # two turns of history first; the third turn must not replay them
            self._sse(c, sid, "first turn about Postgres")
            self._sse(c, sid, "second turn about Redis")
        finally:
            engine.stream_chat = real
        rows = bonsai_store.read_invocations(sid)
        self.assertTrue(rows)
        # every step row of the final turn is a pure desk: standing, mode,
        # memory, the goal, the action request - no assistant/tool row at all
        steps = [r for r in rows if r["kind"] == "step"]
        self.assertEqual(steps[-1]["conversation_rows"], 0)
        # the desk path's request is desk system + percept user row: no
        # standing/mode/memory/goal/action capsule rails above it
        self.assertEqual(steps[-1]["message_count"], 2)

    def test_thinking_levels_are_model_discovered_not_static(self):
        c = self._client()
        # the hardcoded ladder is gone from /api/settings
        self.assertNotIn("thinking_levels", c.get("/api/settings").json())
        # a per-model endpoint exists and always offers 'default' (send nothing)
        r = c.get("/api/thinking").json()
        self.assertTrue(r["ok"])
        self.assertIn("default", r["levels"])

    def test_unsupported_level_clamps_to_nearest(self):
        # The exact fix for the 500: when a model's real rungs are known, an
        # unsupported pick maps to the nearest one it lists, never passed raw.
        from backend import thinking as tm
        qwen = {"thinkingValues": ["low", "medium", "xhigh"]}
        self.assertEqual(tm.send(qwen, "max"), "xhigh")      # not sent as "max"
        self.assertEqual(tm.send(qwen, "minimal"), "low")
        self.assertEqual(tm.send(qwen, "medium"), "medium")  # already valid

    def test_memory_recall_and_maintain_endpoints(self):
        c = self._client()
        sid = c.post("/api/sessions", json={"title": "T"}).json()["session"]["id"]
        self._sse(c, sid, "The deploy target is the edge cluster on port 8443.")
        r = c.post("/api/memory/" + sid + "/recall", json={"query": "edge cluster"})
        self.assertTrue(r.json()["ok"])
        m = c.post("/api/memory/" + sid + "/maintain", json={})
        self.assertTrue(m.json()["ok"])

    def test_settings_roundtrip(self):
        c = self._client()
        d = c.put("/api/settings", json={"theme": "light", "memoryBudget": 1200}).json()
        self.assertEqual(d["settings"]["theme"], "light")
        self.assertEqual(d["settings"]["memoryBudget"], 1200)
        self.assertEqual(session_memory.inject_budget(), 1200)

    # ── the main app is untouched ──
    def test_default_main_path_records_nothing(self):
        sid = "plain-sess"
        list(agent.run_turn([{"role": "user", "content": "We decided to use SQLite."}],
                            project=None, session=sid, max_steps=2))
        self.assertEqual(session_memory.report(sid)["counts"]["events"], 0)

    # ── new-user friendliness: no model, and cancellation ──
    def test_no_model_gives_a_friendly_error(self):
        # A fresh home has no providers, so model_list() is empty. The turn must
        # refuse up front with guidance, not hang in a stream the user can't stop.
        c = self._client()
        r = c.post("/api/turn", json={"text": "hello"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("no model", r.json()["error"].lower())

    def test_cancel_endpoint(self):
        c = self._client()
        # cancelling a session with no active turn is a graceful no-op, not a 500
        r = c.post("/api/cancel/does-not-exist")
        self.assertFalse(r.json()["ok"])
        # an active turn's stop flag is set by cancel
        sid = "cancel-me"
        ev = bonsai_harness._stop_event(sid)
        self.assertFalse(ev.is_set())
        r2 = c.post("/api/cancel/" + sid)
        self.assertTrue(r2.json()["ok"])
        self.assertTrue(ev.is_set(), "cancel must set the session's stop flag")
        bonsai_harness._clear_stop(sid)


if __name__ == "__main__":
    unittest.main()
