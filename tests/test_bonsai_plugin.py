"""Bonsai: design once, then write one file per fresh model request.

The important boundary is not a process boundary. `file` calls run inline and
in order, but each one has a brand-new two-message conversation: the fixed
one-file authoring rule and the standalone brief the parent model wrote. No
parent transcript, goal, architecture or earlier file is added to that call.
The response is written and its content is not returned to the parent or read
back; the parent receives only path, size, progress and the next planned path.
"""

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        "tacit_test_bonsai", ROOT / "backend" / "plugins" / "bonsai.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BonsaiTest(unittest.TestCase):
    def setUp(self):
        self.bonsai = load_plugin()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name) / "home"
        self.project = Path(self._tmp.name) / "project"
        self.project.mkdir()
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
        self.ctx = {"project": str(self.project), "session": "session-one",
                    "ref": "local/bonsai"}
        self.calls = []
        self.answers = []
        self._orig_chat = self.bonsai.engine.chat
        self.bonsai.engine.chat = self._chat
        self.addCleanup(self._restore_chat)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def _restore_chat(self):
        self.bonsai.engine.chat = self._orig_chat

    def _chat(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        answer = self.answers.pop(0) if self.answers else "body { color: green; }\n"
        return {"content": answer, "message": {"content": answer}, "usage": {}}

    def design(self, goal="Make an HTML game", conventions="Use plain JavaScript"):
        return self.bonsai.call("bonsai", {
            "action": "design", "goal": goal, "conventions": conventions,
            "files": [
                {"path": "index.html", "purpose": "page and canvas",
                 "contract": "loads style.css and game.js; canvas id=game"},
                {"path": "style.css", "purpose": "page layout",
                 "contract": "styles body and #game"},
            ]}, self.ctx)

    def generate(self, path="index.html", prompt="Write the complete page specification here"):
        return self.bonsai.call("bonsai", {
            "action": "file", "path": path, "prompt": prompt}, self.ctx)

    def test_the_tool_teaches_the_low_context_sequence(self):
        tool = self.bonsai.tools()[0]
        self.assertEqual(tool["function"]["name"], "bonsai")
        text = tool["function"]["description"].lower()
        for phrase in ("design", "one file", "fresh", "standalone", "do not read"):
            self.assertIn(phrase, text)
        self.assertEqual(tool["function"]["parameters"]["properties"]["action"]["enum"],
                         ["design", "file", "status"])

    def test_design_is_an_architecture_index_without_file_contents(self):
        result = self.design()
        self.assertIn("0/2", result)
        self.assertIn("Next: index.html", result)
        self.assertNotIn("page and canvas", result)
        state = json.loads((config.HOME / "bonsai" / "session-one.json").read_text())
        self.assertEqual(state["goal"], "Make an HTML game")
        self.assertEqual(state["files"][0]["contract"],
                         "loads style.css and game.js; canvas id=game")
        self.assertFalse((self.project / "index.html").exists())

    def test_each_file_is_a_fresh_two_message_request(self):
        self.answers = ["<!doctype html>\n<html></html>\n", "body { margin: 0; }\n"]
        self.design(goal="SECRET PARENT GOAL MUST NOT LEAK")
        first_prompt = "Create index.html with canvas id=game and script game.js"
        second_prompt = "Write CSS for body and #game; full viewport"
        self.generate(prompt=first_prompt)
        self.generate("style.css", second_prompt)

        self.assertEqual(len(self.calls), 2)
        for messages, kwargs in self.calls:
            self.assertEqual(len(messages), 2)
            self.assertEqual(messages[0]["role"], "system")
            self.assertEqual(messages[1]["role"], "user")
            self.assertEqual(kwargs["ref"], "local/bonsai")
            self.assertEqual(kwargs["timeout"], self.bonsai.GENERATION_TIMEOUT_S)
            joined = json.dumps(messages)
            self.assertNotIn("SECRET PARENT GOAL", joined)
            self.assertNotIn("style.css and game.js", joined)
        self.assertIn(first_prompt, self.calls[0][0][1]["content"])
        self.assertIn(second_prompt, self.calls[1][0][1]["content"])
        self.assertNotIn(first_prompt, json.dumps(self.calls[1][0]))
        self.assertNotIn("<!doctype html>", json.dumps(self.calls[1][0]))

    def test_a_file_is_written_but_never_read_back_into_the_parent(self):
        self.answers = ["```html\n<!doctype html>\n<html></html>\n```\n"]
        self.design()
        result = self.generate(prompt="Write index.html with canvas id=game")
        self.assertEqual((self.project / "index.html").read_text(),
                         "<!doctype html>\n<html></html>\n")
        self.assertIn("generated index.html", result)
        self.assertIn("1/2", result)
        self.assertIn("Next: style.css", result)
        self.assertNotIn("doctype", result.lower())
        self.assertIn("not read back", result)

    def test_the_second_file_does_not_resend_the_first(self):
        self.answers = ["raw page content\n", "body { color: red; }\n"]
        self.design()
        self.generate(prompt="standalone page brief")
        self.generate("style.css", "standalone stylesheet brief")
        self.assertNotIn("raw page content", json.dumps(self.calls[1][0]))
        self.assertEqual((self.project / "style.css").read_text(),
                         "body { color: red; }\n")

    def test_the_final_result_reports_completion_without_claiming_a_run(self):
        self.design()
        self.generate()
        result = self.generate("style.css", "Write all CSS for body and #game")
        self.assertIn("2/2", result)
        self.assertIn("all planned files", result)
        self.assertIn("not run", result)
        self.assertNotIn("verified", result.lower())

    def test_file_generation_requires_a_design_and_a_declared_path(self):
        missing = self.generate(prompt="Write index.html")
        self.assertIn("ERROR", missing)
        self.assertIn("design", missing)
        self.design()
        unknown = self.generate("other.txt", "Write other.txt")
        self.assertIn("not in the design", unknown)
        self.assertEqual(len(self.calls), 0)

    def test_a_blank_or_oversized_brief_is_refused_before_a_model_call(self):
        self.design()
        self.assertIn("standalone prompt", self.generate(prompt=" "))
        old = self.bonsai.MAX_BRIEF_CHARS
        self.bonsai.MAX_BRIEF_CHARS = 20
        self.addCleanup(self._restore_brief_limit, old)
        self.assertIn("too long", self.generate(prompt="x" * 21))
        self.assertEqual(len(self.calls), 0)

    def _restore_brief_limit(self, old):
        self.bonsai.MAX_BRIEF_CHARS = old

    def test_an_existing_file_can_be_replaced_from_a_new_standalone_brief(self):
        self.design()
        self.generate()
        first = self.calls[0][0]
        self.answers = ["<!doctype html><html>replacement</html>\n"]
        result = self.generate(prompt="Replace index.html with the revised page contract")
        self.assertIn("replaced index.html", result)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.calls[1][0]), 2)
        self.assertNotIn(json.dumps(first), json.dumps(self.calls[1][0]))
        self.assertIn("1/2", result)

    def test_status_shows_progress_not_file_contents(self):
        self.answers = ["PRIVATE FILE CONTENT"]
        self.design()
        self.generate()
        status = self.bonsai.call("bonsai", {"action": "status"}, self.ctx)
        self.assertIn("1/2", status)
        self.assertIn("Next: style.css", status)
        self.assertNotIn("PRIVATE FILE CONTENT", status)

    def test_a_model_failure_writes_nothing_and_preserves_pending_state(self):
        self.design()

        def fail(messages, **kwargs):
            raise self.bonsai.engine.EngineError("offline")

        self.bonsai.engine.chat = fail
        result = self.generate()
        self.assertIn("ERROR", result)
        self.assertIn("offline", result)
        self.assertFalse((self.project / "index.html").exists())
        state = json.loads((config.HOME / "bonsai" / "session-one.json").read_text())
        self.assertEqual(state["files"][0]["status"], "pending")


    def test_bonsai_is_bundled_and_enabled_on_request(self):
        # No archive or manual install: the source ships with Tacit and appears
        # in discovery immediately, while the enabled-by-choice rule stays.
        from backend import plugin_manager

        row = plugin_manager.get("bonsai")
        self.assertIsNotNone(row)
        self.assertEqual(row["source"], "bundled")
        self.assertFalse(row["enabled"])
        self.assertNotIn("bonsai", [t["function"]["name"]
                                   for t in plugin_manager.collect_tools()])
        self.assertTrue(plugin_manager.enable("bonsai")["ok"])
        self.assertIn("bonsai", [t["function"]["name"]
                                for t in plugin_manager.collect_tools()])
        result = plugin_manager.call_tool("bonsai", {
            "action": "design", "goal": "a game",
            "files": [{"path": "index.html", "purpose": "page",
                       "contract": "contains a canvas"}]}, self.ctx)
        self.assertIn("Next: index.html", result)
        self.assertTrue(plugin_manager.disable("bonsai")["ok"])
        self.assertIsNone(plugin_manager.call_tool("bonsai", {"action": "status"}, self.ctx))

    def test_bonsai_profile_is_hidden_until_the_plugin_is_enabled(self):
        from backend import plugin_manager, profiles

        self.assertNotIn("bonsai", {p["name"] for p in profiles.list_profiles()})
        self.assertTrue(plugin_manager.enable("bonsai")["ok"])
        self.assertIn("bonsai", {p["name"] for p in profiles.list_profiles()})
        self.assertTrue(profiles.apply("bonsai")["ok"])
        self.assertEqual(profiles.active_variant(), "bonsai")
        self.assertTrue(plugin_manager.disable("bonsai")["ok"])
        self.assertNotIn("bonsai", {p["name"] for p in profiles.list_profiles()})
        self.assertEqual(profiles.active_variant(), "")

    def test_bonsai_profile_costs_less_than_minimal_and_keeps_tools_callable(self):
        from backend import agent, plugin_manager, profiles

        plugin_manager.enable("bonsai")
        profiles.apply("bonsai")
        rows = {p["name"]: p for p in profiles.list_profiles()}
        bonsai, minimal = rows["bonsai"], rows["minimal"]
        # The whole standing cost is below Minimal's, prompt included.
        self.assertLess(bonsai["cost"]["total"], minimal["cost"]["total"])
        self.assertLess(bonsai["cost"]["prompt"], minimal["cost"]["prompt"])
        # Advertised set is the compact core plus Bonsai.
        self.assertEqual(bonsai["cost"]["tool_count"], len(profiles.CORE_TOOLS) + 1)
        # Every default tool stays enabled and callable; only the advertisement
        # is compact. `fetch` is enabled but not advertised.
        full = agent.tools_for(False, 0)
        advertised = profiles.bonsai_advertised(full)
        full_names = {t["function"]["name"] for t in full}
        adv_names = {t["function"]["name"] for t in advertised}
        self.assertIn("bonsai", full_names)
        self.assertIn("fetch", full_names)
        self.assertIn("fetch", full_names - adv_names)
        self.assertLess(len(advertised), len(full))
        plugin_manager.disable("bonsai")

    def test_bonsai_turn_advertises_compact_tools_on_the_wire(self):
        from backend import agent, plugin_manager, profiles

        plugin_manager.enable("bonsai")
        profiles.apply("bonsai")
        seen = {}
        orig = agent.engine.stream_chat

        def fake(msgs, **kwargs):
            seen["tools"] = kwargs.get("tools")
            return iter([{"type": "text", "delta": "ok"},
                         {"type": "done", "model": None, "finish": "stop"}])

        agent.engine.stream_chat = fake
        try:
            list(agent.run_turn([{"role": "user", "content": "hi"}],
                                project=None, max_steps=2))
        finally:
            agent.engine.stream_chat = orig
        names = {t["function"]["name"] for t in (seen.get("tools") or [])}
        self.assertIn("bonsai", names)
        self.assertIn("read_file", names)
        self.assertNotIn("fetch", names)
        plugin_manager.disable("bonsai")

    def test_enabling_bonsai_via_the_api_activates_its_profile(self):
        from fastapi.testclient import TestClient
        from backend.main import app
        from backend import profiles

        client = TestClient(app)
        r = client.post("/api/plugins/bonsai/enable")
        self.assertEqual(r.status_code, 200, r.text[:200])
        self.assertEqual(r.json().get("profile"), "bonsai")
        self.assertEqual(profiles.load()["active"], "bonsai")
        r = client.post("/api/plugins/bonsai/disable")
        self.assertEqual(r.json().get("profile"), "default")
        self.assertEqual(profiles.load()["active"], "default")


if __name__ == "__main__":
    unittest.main()