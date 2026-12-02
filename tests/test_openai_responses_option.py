"""P4.2: the interface may not advertise an adapter the engine does not have.

The provider form offered `openai-responses` while the engine speaks only the
chat-completions wire; a registry entry carrying that label promised something
no code path implemented. Until the adapter exists, the option is gone from the
form and the server refuses the value, so a claim about the wire can only be
made when the wire is real.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)


class TheOptionIsHonest(Isolated):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from backend.main import app

        self.client = TestClient(app)

    def _no_network(self):
        from backend.ai import engine

        engine.remote_model_details = lambda *a, **k: (_ for _ in ()).throw(
            engine.EngineError("offline"))

    def test_add_provider_refuses_the_unimplemented_adapter(self):
        self._no_network()
        r = self.client.post("/api/providers", json={
            "name": "resp", "baseUrl": "https://example.com/v1",
            "api": "openai-responses"})
        self.assertEqual(r.status_code, 200, r.text[:300])
        self.assertFalse(r.json()["ok"])
        self.assertIn("not implemented", r.json()["error"])
        self.assertNotIn("resp", config.registry()["providers"])

    def test_patch_provider_refuses_it_too(self):
        self._no_network()
        r = self.client.post("/api/providers", json={
            "name": "plain", "baseUrl": "https://example.com/v1"})
        self.assertTrue(r.json()["ok"], r.json())
        r = self.client.patch("/api/providers/plain", json={"api": "openai-responses"})
        self.assertFalse(r.json()["ok"])
        self.assertIn("not implemented", r.json()["error"])

    def test_the_default_adapter_still_round_trips(self):
        self._no_network()
        r = self.client.post("/api/providers", json={
            "name": "plain", "baseUrl": "https://example.com/v1"})
        self.assertTrue(r.json()["ok"], r.json())
        self.assertEqual(config.registry()["providers"]["plain"]["api"],
                         "openai-completions")

    def test_the_form_no_longer_offers_it(self):
        src = (Path(__file__).resolve().parents[1] / "static" / "harness.js").read_text(
            encoding="utf-8")
        self.assertNotIn("openai-responses", src)


if __name__ == "__main__":
    unittest.main()