"""The persona layer: off must change nothing, add appends, replace swaps identity.

The off case is the load-bearing one. The published prompt-cost figures and the
prompt-cache prefix both depend on the standing prompt being byte-for-byte what it
was when no persona is chosen - so a persona that defaults to "on" would quietly
reprice every session and break the cache for everyone.

Replace is deliberately narrow: it stands in for the identity block only, and every
derived block that reflects reality (project folder, sandbox, capabilities, skills,
report) still appends. A replace that also deleted those would not just change tone,
it would tell the agent it has tools and a workspace it was never shown - which is the
"destroy the harness" case the interface warns about.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config  # noqa: E402
from backend.ai import prompts  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    def setUp(self):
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
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)


class DefaultIsUnchanged(Isolated):
    def test_off_by_default(self):
        self.assertEqual(config.persona(), ("off", ""))

    def test_the_prompt_is_byte_identical_when_off(self):
        baseline = prompts.system_prompt("/tmp/proj", session="s")
        config.set_persona("off", "ignore me")
        self.assertEqual(prompts.system_prompt("/tmp/proj", session="s"), baseline)

    def test_empty_text_is_treated_as_off(self):
        config.set_persona("add", "   ")
        self.assertEqual(config.persona()[0], "off")
        self.assertEqual(prompts.system_prompt("/tmp/x", session="s"),
                         prompts.system_prompt("/tmp/x", session="s"))


class AddMode(Isolated):
    def test_persona_appended_after_the_harness(self):
        config.set_persona("add", "Be extremely terse.")
        p = prompts.system_prompt("/tmp/proj", session="s")
        self.assertIn("Be extremely terse.", p)
        self.assertIn("You are Tacit, a coding agent", p)
        # appended, not inserted before the operating rules
        self.assertGreater(p.index("Be extremely terse."),
                           p.index("You are Tacit, a coding agent"))


class ReplaceMode(Isolated):
    def test_identity_block_is_swapped(self):
        config.set_persona("replace", "You are a shell, nothing else.")
        p = prompts.system_prompt("/tmp/proj", session="s")
        self.assertIn("You are a shell, nothing else.", p)
        self.assertNotIn("You are Tacit, a coding agent", p)

    def test_reality_blocks_still_append(self):
        proj = Path(self._tmp.name) / "realproj"
        proj.mkdir()
        config.set_persona("replace", "Whatever the user typed.")
        p = prompts.system_prompt(str(proj), session="s")
        self.assertIn(str(proj), p, "the workspace fact must survive a replace")

    def test_replace_does_not_leak_braces_as_format(self):
        # A persona containing a literal {must not} be treated as a format string.
        config.set_persona("replace", "Use {curly} braces literally.")
        p = prompts.system_prompt("/tmp/proj", session="s")
        self.assertIn("Use {curly} braces literally.", p)


class ScopeRules(Isolated):
    def test_a_subagent_never_gets_the_user_persona(self):
        config.set_persona("replace", "Pirate.")
        self.assertNotIn("Pirate.", prompts.system_prompt(subagent=True))
        config.set_persona("add", "Pirate.")
        self.assertNotIn("Pirate.", prompts.system_prompt(subagent=True))

    def test_an_invalid_mode_falls_back_to_off(self):
        self.assertEqual(config.set_persona("sideways", "x")[0], "off")

    def test_modes_round_trip(self):
        mode, text = config.set_persona("add", "Terse.")
        self.assertEqual((mode, text), ("add", "Terse."))
        self.assertEqual(config.prefs()["personaMode"], "add")


class TheRoutes(unittest.TestCase):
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
        self.client = TestClient(app)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def test_get_defaults_off(self):
        body = self.client.get("/api/persona").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["mode"], "off")
        self.assertEqual(body["modes"], ["off", "add", "replace"])

    def test_post_round_trips(self):
        self.client.post("/api/persona", json={"mode": "add", "text": "Meow."})
        self.assertEqual(self.client.get("/api/persona").json()["mode"], "add")

    def test_a_junk_body_is_not_a_500(self):
        for junk in (None, {}, {"mode": "wild"}):
            r = self.client.post("/api/persona", json=junk)
            self.assertEqual(r.status_code, 200, r.text[:120])
            self.assertIn(r.json()["mode"], ("off", "add", "replace"))


class TheEditorExists(unittest.TestCase):
    def setUp(self):
        self.js = (Path(__file__).resolve().parent.parent / "static" / "platform.js").read_text(encoding="utf-8")
        self.css = (Path(__file__).resolve().parent.parent / "static" / "style.css").read_text(encoding="utf-8")

    def test_all_three_modes_are_offered(self):
        self.assertIn("data-pmode=\"${m}\"", self.js)
        self.assertIn("'off', 'add', 'replace'", self.js)

    def test_replace_shows_a_warning(self):
        self.assertIn("can break the operating rules", self.js)

    def test_it_saves_to_the_route(self):
        self.assertIn("'/api/persona'", self.js)
        self.assertIn("{ mode, text: text.value }", self.js)

    def test_the_card_has_layout(self):
        self.assertIn(".persona-text", self.css)
        self.assertIn(".persona-head", self.css)


if __name__ == "__main__":
    unittest.main()
