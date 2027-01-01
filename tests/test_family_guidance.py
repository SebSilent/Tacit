"""Model-family guidance: which session pays for which block, and which pays nothing.

The published fixed cost is measured with no model at all, so the property these
tests hold is two-sided: a family's session gains the lines written for its
failures, and every other session - including the one the README quotes - is
byte-for-byte what it was before the blocks existed.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, model_settings  # noqa: E402
from backend.ai import prompts  # noqa: E402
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
        self._env = {k: os.environ.get(k) for k in ("TACIT_FAMILY_GUIDANCE",)}
        self.addCleanup(self._reset_env)
        os.environ.pop("TACIT_FAMILY_GUIDANCE", None)

    def _reset_env(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def prompt(self, ref=None, **kw):
        kw.setdefault("chat", False)
        return prompts.system_prompt(None, False, **kw, ref=ref)


class TestFamilyOf(Isolated):
    def test_the_name_finds_the_family(self):
        self.assertEqual(config.model_family("openai/gpt-5.2-codex"), "gpt")
        self.assertEqual(config.model_family("anthropic/claude-opus-4-5"), "claude")
        self.assertEqual(config.model_family("ollama/qwen3-32b"), "qwen")

    def test_an_unknown_model_has_no_family(self):
        self.assertEqual(config.model_family("vendor/mystery-9000"), "")
        self.assertEqual(config.model_family(None), "")
        self.assertEqual(config.model_family(""), "")

    def test_a_saved_family_beats_the_name(self):
        model_settings.set_profile("vendor/weird-7b", temperature=None)
        rows = config.read_json(config.MODEL_SETTINGS_FILE, {})
        rows["vendor/weird-7b"] = {"family": "gpt"}
        config.write_json(config.MODEL_SETTINGS_FILE, rows)
        self.assertEqual(config.model_family("vendor/weird-7b"), "gpt")


class TestGating(Isolated):
    def test_auto_uses_the_ported_lists(self):
        self.assertTrue(config.family_gets("follow", "openai/gpt-5"))
        self.assertTrue(config.family_gets("progress", "openai/gpt-5"))
        self.assertTrue(config.family_gets("follow", "anthropic/claude-x"))
        self.assertFalse(config.family_gets("progress", "anthropic/claude-x"))

    def test_a_model_with_no_family_gets_nothing(self):
        self.assertFalse(config.family_gets("follow", "vendor/mystery-9000"))
        self.assertFalse(config.family_gets("progress", "vendor/mystery-9000"))

    def test_off_removes_every_block(self):
        os.environ["TACIT_FAMILY_GUIDANCE"] = "off"
        self.assertEqual(config.family_guidance_mode(), "off")
        self.assertEqual(self.prompt("openai/gpt-5"), self.prompt())

    def test_a_list_of_families_is_honoured(self):
        os.environ["TACIT_FAMILY_GUIDANCE"] = "claude,llama"
        self.assertEqual(config.family_guidance_mode(), ["claude", "llama"])
        self.assertTrue(config.family_gets("follow", "anthropic/claude-x"))
        self.assertFalse(config.family_gets("follow", "openai/gpt-5"))
        self.assertTrue(config.family_gets("follow", "meta/llama-3"))

    def test_the_preference_works_without_the_environment(self):
        config.save_prefs({"familyGuidance": "off"})
        self.assertEqual(config.family_guidance_mode(), "off")
        config.save_prefs({"familyGuidance": ["gpt"]})
        self.assertEqual(config.family_guidance_mode(), ["gpt"])


class TestPromptComposition(Isolated):
    def test_gpt_gets_both_blocks(self):
        p = self.prompt("openai/gpt-5")
        self.assertIn("Following through", p)
        self.assertIn("Answers and updates", p)

    def test_claude_gets_follow_through_only(self):
        p = self.prompt("anthropic/claude-opus-4-5")
        self.assertIn("Following through", p)
        self.assertNotIn("Answers and updates", p)

    def test_an_unknown_family_gets_neither(self):
        p = self.prompt("vendor/mystery-9000")
        self.assertNotIn("Following through", p)
        self.assertNotIn("Answers and updates", p)
        self.assertEqual(p, self.prompt())

    def test_no_ref_is_the_published_prompt(self):
        # The fixed cost the README quotes is measured with no model at all, so a
        # family-gated block must not be able to move it.
        self.assertEqual(self.prompt(), prompts.system_prompt(None, False, chat=False))
        self.assertNotIn("Following through", self.prompt())

    def test_chat_and_sub_agent_turns_carry_nothing(self):
        chat = prompts.system_prompt(None, False, chat=True, ref="openai/gpt-5")
        self.assertNotIn("Following through", chat)
        self.assertNotIn("Answers and updates", chat)
        sub = prompts.system_prompt(None, False, subagent=True, ref="openai/gpt-5")
        self.assertNotIn("Following through", sub)

    def test_an_unattended_turn_gets_the_unattended_wording(self):
        p = self.prompt("openai/gpt-5", policy="autonomous")
        self.assertIn("with nobody watching to correct a shortcut", p)
        # The interactive wording presumes someone who can stop you.
        self.assertNotIn("The person wants the outcome", p)

    def test_the_unattended_block_does_not_restate_the_policy_directive(self):
        # Both are in the same prompt, so the overlap is paid for twice.
        p = self.prompt("openai/gpt-5", policy="autonomous")
        self.assertIn("You are running autonomously", p)
        self.assertEqual(p.count("Finish the task rather than"), 1)
        self.assertEqual(p.count("sub-agent, background job or check"), 1)

    def test_a_read_only_turn_still_gets_its_family_block(self):
        # Read-only changes what the agent may do, not how far it carries work it is
        # allowed to do: a review that stops at "the bug is" fails the same way.
        p = prompts.system_prompt(None, True, chat=False, ref="openai/gpt-5")
        self.assertIn("Following through", p)

    def test_the_blocks_are_placed_after_the_policy_directive(self):
        p = self.prompt("openai/gpt-5", policy="autonomous")
        self.assertLess(p.index("You are running autonomously"), p.index("Following through"),
                        "guidance must not precede the mode it is worded for")


class TestInventory(Isolated):
    def test_the_live_inventory_shows_what_the_session_actually_sends(self):
        from backend import prompts_catalog, store
        rec = store.create(title="inv", model="openai/gpt-5")
        live = prompts_catalog._live(None, rec["id"])
        self.assertIn("Answers and updates", live["agent"])
        other = store.create(title="inv2", model="vendor/mystery-9000")
        live2 = prompts_catalog._live(None, other["id"])
        self.assertNotIn("Answers and updates", live2["agent"])


if __name__ == "__main__":
    unittest.main()
