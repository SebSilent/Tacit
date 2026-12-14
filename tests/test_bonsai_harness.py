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
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import agent, bonsai_harness, config, plugin_manager, session_memory  # noqa: E402
from backend.ai import engine  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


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
                       'data-memtab="facts"', 'data-memtab="activity"', 'id="confirmModal"'):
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
