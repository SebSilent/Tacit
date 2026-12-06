"""Correcting a provider or a model is an edit, not a delete and a re-add.

The only route to fixing a display name, a context window or a reasoning flag was
to remove the model and add it again, which cost the thinking ladder and the
default selection and re-ran the catalog's defaults over whatever had been typed.
For a provider it was worse: deleting it took its models, its key, and every
session's model reference with it.

Pinned here:

  * a model edit changes only the fields the body carries, and keeps the rest of
    the row - including a saved thinking ladder;
  * a provider rename is a migration: the default and every session pointing at the
    old name move with it, and a collision or a '/' in the name is refused;
  * the endpoint fields the PATCH route already took still work;
  * the interface offers Edit on both, because a route nobody can reach is the bug
    that started this.

No test here reaches a network or a real model.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class Isolated(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        from backend.main import app
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        config.HOME = home
        for k in self._keys:
            t = home / Path(self._orig[k]).name
            setattr(config, k, t)
            if k.endswith("_DIR"):
                t.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._restore)
        config.MODELS_FILE.write_text(json.dumps({
            "default": "acme/one",
            "providers": {"acme": {
                "baseUrl": "https://acme.invalid/v1", "apiKey": "k",
                "models": [{"id": "one", "name": "One", "contextWindow": 1000,
                            "maxTokens": 200, "reasoning": True,
                            "thinkingValues": ["low", "high"],
                            "thinkingDefault": "low", "thinkingSource": "user"}]}},
        }), encoding="utf-8")
        self.client = TestClient(app)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _row(self):
        return config.registry()["providers"]["acme"]["models"][0]


class EditingAModel(Isolated):
    def test_a_display_name_changes_in_place(self):
        r = self.client.patch("/api/providers/acme/models/one", json={"name": "Better name"})
        self.assertTrue(r.json()["ok"], r.text[:200])
        row = self._row()
        self.assertEqual(row["name"], "Better name")
        self.assertEqual(row["id"], "one")

    def test_the_window_and_reasoning_change(self):
        r = self.client.patch("/api/providers/acme/models/one",
                              json={"contextWindow": 1000000, "maxTokens": 4096,
                                    "reasoning": False})
        self.assertTrue(r.json()["ok"])
        row = self._row()
        self.assertEqual(row["contextWindow"], 1000000)
        self.assertEqual(row["maxTokens"], 4096)
        self.assertFalse(row["reasoning"])

    def test_fields_the_body_omits_are_left_alone(self):
        self.client.patch("/api/providers/acme/models/one", json={"name": "Renamed"})
        row = self._row()
        self.assertEqual(row["contextWindow"], 1000)
        self.assertEqual(row["maxTokens"], 200)
        self.assertTrue(row["reasoning"])

    def test_a_saved_thinking_ladder_survives_an_edit(self):
        # This is what remove-and-re-add destroyed.
        self.client.patch("/api/providers/acme/models/one", json={"contextWindow": 2000})
        row = self._row()
        self.assertEqual(row["thinkingValues"], ["low", "high"])
        self.assertEqual(row["thinkingDefault"], "low")
        self.assertEqual(row["thinkingSource"], "user")

    def test_an_unknown_model_or_provider_is_refused(self):
        self.assertFalse(self.client.patch("/api/providers/acme/models/nope",
                                           json={"name": "x"}).json()["ok"])
        self.assertFalse(self.client.patch("/api/providers/none/models/one",
                                           json={"name": "x"}).json()["ok"])


class RenamingAProvider(Isolated):
    def test_the_default_moves_with_the_name(self):
        r = self.client.patch("/api/providers/acme", json={"name": "acme2"})
        self.assertTrue(r.json()["ok"], r.text[:200])
        reg = config.registry()
        self.assertIn("acme2", reg["providers"])
        self.assertNotIn("acme", reg["providers"])
        self.assertEqual(reg["default"], "acme2/one")

    def test_every_session_pointing_here_moves_too(self):
        rec = store.create("a session", sid="s1")
        rec["model"] = "acme/one"
        store.save(rec)
        other = store.create("another", sid="s2")
        other["model"] = "elsewhere/two"
        store.save(other)
        self.client.patch("/api/providers/acme", json={"name": "acme2"})
        self.assertEqual(store.get("s1")["model"], "acme2/one")
        self.assertEqual(store.get("s2")["model"], "elsewhere/two")

    def test_the_models_and_key_survive(self):
        self.client.patch("/api/providers/acme", json={"name": "acme2"})
        spec = config.registry()["providers"]["acme2"]
        self.assertEqual(spec["apiKey"], "k")
        self.assertEqual(spec["models"][0]["id"], "one")

    def test_a_collision_is_refused(self):
        reg = config.registry()
        reg["providers"]["other"] = {"baseUrl": "", "apiKey": "", "models": []}
        config.save_registry(reg)
        r = self.client.patch("/api/providers/acme", json={"name": "other"})
        self.assertFalse(r.json()["ok"])
        self.assertIn("acme", config.registry()["providers"])

    def test_a_slash_in_the_name_is_refused(self):
        r = self.client.patch("/api/providers/acme", json={"name": "a/b"})
        self.assertFalse(r.json()["ok"])

    def test_the_endpoint_fields_still_edit(self):
        r = self.client.patch("/api/providers/acme",
                              json={"baseUrl": "https://new.invalid/v1", "apiKey": "k2"})
        self.assertTrue(r.json()["ok"])
        spec = config.registry()["providers"]["acme"]
        self.assertEqual(spec["baseUrl"], "https://new.invalid/v1")
        self.assertEqual(spec["apiKey"], "k2")

    def test_an_unimplemented_api_is_still_refused(self):
        r = self.client.patch("/api/providers/acme", json={"api": "openai-responses"})
        self.assertFalse(r.json()["ok"])


class TheInterfaceOffersIt(unittest.TestCase):
    def setUp(self):
        self.js = (ROOT / "static" / "harness.js").read_text(encoding="utf-8")
        self.css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

    def test_both_rows_have_an_edit_control(self):
        self.assertIn('data-act="edit-prov"', self.js)
        self.assertIn('data-act="edit-model"', self.js)

    def test_the_forms_are_wired_to_the_patch_routes(self):
        self.assertIn("method: 'PATCH'", self.js)
        self.assertIn("/models/${encodeURIComponent(mid)}", self.js)
        self.assertIn('data-act="save-prov"', self.js)
        self.assertIn('data-act="save-model"', self.js)

    def test_the_model_form_carries_the_fields_that_needed_fixing(self):
        for cls in ("me-name", "me-ctx", "me-max", "me-reason"):
            self.assertIn(cls, self.js)

    def test_a_blank_key_keeps_the_saved_one(self):
        self.assertIn("if (key) body.apiKey = key;", self.js)

    def test_the_forms_have_layout(self):
        self.assertIn(".prov-edit", self.css)
        self.assertIn(".model-edit", self.css)


if __name__ == "__main__":
    unittest.main()
