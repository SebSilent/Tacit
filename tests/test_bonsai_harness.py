"""The /bonsai edition: the real Tacit front-end, served under a marker that makes
its sessions run with session-episodic memory always on.

These tests do not need a live model: engine.stream_chat is stubbed the way the
rest of the suite stubs it. They prove the two things that make /bonsai different
from / - (1) the mount serves the real SPA with the Bonsai marker, and (2) a turn
driven with memory=True records to the session store while the default path does
not, so the main app is untouched.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import agent, config, plugin_manager, session_memory  # noqa: E402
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
        (home).mkdir(parents=True, exist_ok=True)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self._orig_stream = engine.stream_chat
        self._orig_tool = agent.call_tool
        self.addCleanup(self._restore_engine)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _restore_engine(self):
        engine.stream_chat = self._orig_stream
        agent.call_tool = self._orig_tool

    def _stub_model(self, reply="ok"):
        def fake(msgs, **k):
            return iter([{"type": "text", "delta": reply},
                         {"type": "done", "model": None}])
        def fake_tool(name, a, ctx, out, call=None):
            out["result"] = "ok"
            return iter([])
        engine.stream_chat = fake
        agent.call_tool = fake_tool

    # ── the mount serves the real Tacit UI, marked as the Bonsai edition ──
    def test_mount_serves_real_tacit_ui(self):
        from fastapi.testclient import TestClient
        from backend import bonsai_harness
        client = TestClient(bonsai_harness.build_app())
        r = client.get("/")
        self.assertEqual(r.status_code, 200)
        body = r.text
        # the marker is set BEFORE the app's own scripts run
        self.assertIn("__TACIT_BONSAI__", body)
        self.assertLess(body.find("__TACIT_BONSAI__"), body.find("/static/transport.js"))
        # it is the REAL front-end, not a bespoke page
        self.assertIn("/static/app.js", body)
        self.assertIn("<title>Tacit</title>", body)
        # the edition badge chrome is injected
        self.assertIn("BONSAI", body)

    def test_collect_mounts_exposes_bonsai(self):
        plugin_manager.enable("bonsai")
        prefixes = [p for p, _ in plugin_manager.collect_mounts()]
        self.assertIn("/bonsai", prefixes)

    # ── the behaviour that makes it "adapted to bonsai" ──
    def test_memory_flag_records_the_turn(self):
        self._stub_model("the answer")
        sid = "bonsai-sess"
        list(agent.run_turn([{"role": "user", "content": "We decided to use SQLite."}],
                            project=None, session=sid, max_steps=2, memory=True))
        rep = session_memory.report(sid)
        self.assertGreaterEqual(rep["counts"]["events"], 1,
                                "memory=True must record the turn into the session store")

    def test_default_path_records_nothing(self):
        self._stub_model("the answer")
        sid = "plain-sess"
        list(agent.run_turn([{"role": "user", "content": "We decided to use SQLite."}],
                            project=None, session=sid, max_steps=2))
        rep = session_memory.report(sid)
        self.assertEqual(rep["counts"]["events"], 0,
                         "the default main-Tacit path must not touch session memory")


if __name__ == "__main__":
    unittest.main()
