"""The /bonsai harness: a mounted sub-app that runs Tacit with memory always on.

These tests do not need a live model: engine.stream_chat is stubbed the same way
the rest of the suite stubs it. What they prove is the wiring — the plugin mounts
at /bonsai, a turn through the harness drives run_turn with memory=True (so the
session store actually records), the memory report comes back, and the DEFAULT
main-Tacit path (memory unset) records nothing, i.e. the core is untouched.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, plugin_manager, session_memory, agent  # noqa: E402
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
        self.addCleanup(self._restore_engine)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _restore_engine(self):
        engine.stream_chat = self._orig_stream

    def _stub_model(self, reply="SQLite it is."):
        def fake(msgs, **k):
            return iter([{"type": "text", "delta": reply},
                         {"type": "done", "model": None}])
        engine.stream_chat = fake

    def test_mount_contract(self):
        prefix, sub = None, None
        for p, a in plugin_manager.collect_mounts() or []:
            pass  # not enabled yet in a fresh home
        plugin_manager.enable("bonsai")
        mounts = dict(plugin_manager.collect_mounts())
        self.assertIn("/bonsai", [p for p, _ in plugin_manager.collect_mounts()])
        # the sub-app exposes the harness routes
        paths = {r.path for r in mounts["/bonsai"].routes}
        self.assertTrue({"/", "/api/turn", "/api/memory"}.issubset(paths))

    def test_turn_records_memory_and_replies(self):
        from fastapi.testclient import TestClient
        from backend.plugins import bonsai_app
        self._stub_model("The store is SQLite.")
        client = TestClient(bonsai_app.build_app())
        r = client.post("/api/turn", json={"text": "We decided the store is SQLite, not Postgres."})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"], body)
        self.assertIn("SQLite", body["reply"])
        sid = body["session"]
        # the harness drove run_turn with memory=True, so the turn was recorded
        rep = body["memory"]
        self.assertGreaterEqual(rep["counts"]["events"], 1,
                                "memory=True must have recorded the turn")
        # a follow-up turn sees the earlier decision in its report (persists)
        r2 = client.post("/api/turn", json={"text": "what did we pick for the store?", "session": sid})
        self.assertTrue(r2.json()["ok"])
        self.assertGreaterEqual(r2.json()["memory"]["counts"]["events"], 2)

    def test_default_main_path_records_nothing(self):
        # The core Tacit path: run_turn WITHOUT memory must not touch the store.
        self._stub_model("plain answer")
        sid = "main-path-1"
        list(agent.run_turn([{"role": "user", "content": "hello there friend"}],
                            project=None, session=sid, max_steps=2))
        rep = session_memory.report(sid)
        self.assertEqual(rep["counts"]["events"], 0,
                         "memory must be off unless the caller opts in")


if __name__ == "__main__":
    unittest.main()
