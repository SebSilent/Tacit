"""Autonomy level: how much deciding the agent does without asking.

The measured complaint: asked to download one model, the agent spent twenty calls
investigating a disk-space problem nobody had delegated, and only then asked. Two
causes, both pinned here.

The first is missing latitude wording, so the dial exists: 0-10, default 7. Seven
is the behaviour Tacit shipped with and adds NO prompt text, so the default prompt
is byte for byte what it was; the dial tightens below seven and loosens above it.

The second is a bug the dial would not have fixed. `plan_like` read a step that
talks and calls no tool as planning, and the harness answered it with "Do it now
with your tools". A question put to the person is shaped exactly like that - "Let
me know if you want me to proceed" - so an agent that tried to hand a decision back
was ordered to investigate instead. A question is an answer, at every level.

This is NOT the autonomous policy (backend/policy.py): that one is about whether
anyone is watching the turn, this one is about latitude inside a turn a person is
driving.

No test here reaches a network or a real model.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import agent, config, guidance  # noqa: E402
from backend.ai import prompts  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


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
            target = home / Path(self._orig[k]).name
            setattr(config, k, target)
            if k.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._restore)
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop("TACIT_AUTONOMY_LEVEL", None)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)


class TheDial(Isolated):
    def test_the_default_is_seven(self):
        self.assertEqual(config.autonomy_level(), 7)
        self.assertEqual(config.AUTONOMY_LEVEL_DEFAULT, 7)

    def test_it_clamps_to_the_range(self):
        self.assertEqual(config.set_autonomy_level(-4), 0)
        self.assertEqual(config.set_autonomy_level(99), 10)
        self.assertEqual(config.autonomy_level(), 10)

    def test_junk_falls_back_to_the_default(self):
        self.assertEqual(config.set_autonomy_level("lots"), 7)

    def test_a_pref_beats_the_environment(self):
        os.environ["TACIT_AUTONOMY_LEVEL"] = "2"
        config.set_autonomy_level(9)
        self.assertEqual(config.autonomy_level(), 9)

    def test_the_environment_applies_when_no_pref_is_set(self):
        os.environ["TACIT_AUTONOMY_LEVEL"] = "3"
        self.assertEqual(config.autonomy_level(), 3)

    def test_a_junk_environment_falls_back_to_the_default(self):
        os.environ["TACIT_AUTONOMY_LEVEL"] = "maximum"
        self.assertEqual(config.autonomy_level(), 7)

    def test_the_setting_survives_a_round_trip(self):
        config.set_autonomy_level(4)
        self.assertEqual(config.prefs()["autonomyLevel"], 4)
        self.assertEqual(config.autonomy_level(), 4)

    def test_every_level_names_a_band(self):
        seen = {}
        for n in range(11):
            band = config.autonomy_band(n)
            self.assertTrue(band)
            seen.setdefault(band, []).append(n)
        self.assertEqual(seen["default"], [7])
        self.assertEqual(seen["minimal"], [0, 1, 2])
        self.assertEqual(seen["full"], [9, 10])


class ThePrompt(Isolated):
    def test_seven_adds_nothing(self):
        config.set_autonomy_level(7)
        self.assertEqual(prompts.autonomy_directive(), "")

    def test_the_default_prompt_is_unchanged_by_the_feature(self):
        config.set_autonomy_level(7)
        base = prompts.system_prompt("/tmp/x", session="s")
        self.assertNotIn("Autonomy level", base)
        for n in (0, 3, 5, 8, 10):
            config.set_autonomy_level(n)
            self.assertIn(f"Autonomy level {n}/10", prompts.system_prompt("/tmp/x", session="s"))
        config.set_autonomy_level(7)
        self.assertEqual(prompts.system_prompt("/tmp/x", session="s"), base)

    def test_every_band_is_distinct(self):
        import re
        texts = {n: prompts.autonomy_directive(n) for n in range(11)}
        self.assertEqual(texts[7], "")
        # Each band renders its own number, so compare the wording without it.
        shapes = {re.sub(r"\d+", "N", t) for t in texts.values() if t}
        self.assertEqual(len(shapes), 5)
        self.assertEqual(texts[0].replace("0/10", "N"), texts[2].replace("2/10", "N"))
        # The lean rule is shared, so the bands differ only in their own wording.
        for n in (0, 3, 5):
            self.assertTrue(texts[n].endswith(prompts._AUTONOMY_LEAN))

    def test_low_levels_say_stop_and_ask(self):
        for n in (0, 2, 3, 4, 5, 6):
            t = prompts.autonomy_directive(n).lower()
            self.assertIn("ask", t, n)
        self.assertIn("stop", prompts.autonomy_directive(0).lower())

    def test_below_the_default_nothing_is_built_to_observe_work(self):
        # The measured failure: watcher scripts and a verify file written to report
        # a download's state, in a project the person had asked to keep clean.
        for n in range(7):
            t = prompts.autonomy_directive(n).lower()
            self.assertIn("deliverable", t, n)
            self.assertIn("watcher", t, n)
            self.assertIn("copy-pasteable", t, n)
            self.assertIn("ask", t, n)
        for n in (7, 8, 9, 10):
            self.assertNotIn("watcher", prompts.autonomy_directive(n).lower(), n)

    def test_low_latitude_hands_the_person_the_command(self):
        t = prompts.autonomy_directive(2).lower()
        self.assertIn("competent operator", t)
        self.assertIn("report the state", t)
        self.assertIn("copy-pasteable", t)

    def test_the_dial_says_who_is_assumed_competent(self):
        # The axis is who babysits whom: low means the person drives and the agent
        # is the instrument, high means the agent carries the outcome.
        low = prompts.autonomy_directive(1).lower()
        self.assertIn("the person is driving", low)
        self.assertIn("you are the instrument", low)
        high = prompts.autonomy_directive(10).lower()
        self.assertIn("looked after", high)
        self.assertIn("verify", high)

    def test_high_levels_say_decide(self):
        for n in (8, 9, 10):
            self.assertIn("decid", prompts.autonomy_directive(n).lower())

    def test_the_minimal_band_names_the_failure_it_exists_for(self):
        t = prompts.autonomy_directive(0).lower()
        self.assertIn("obstacle", t)
        self.assertIn("research", t)

    def test_low_latitude_turns_uncertainty_into_a_question(self):
        # The observed failure was in the thinking: "what does the user mean,
        # maybe he..." reasoned through to its own conclusion instead of asking.
        for n in (0, 2, 3, 4, 5, 6):
            t = prompts.autonomy_directive(n).lower()
            self.assertIn("ask", t)
            self.assertTrue("unsure" in t or "uncertainty" in t or "unclear" in t, n)
        self.assertIn("first step", prompts.autonomy_directive(0).lower())
        self.assertIn("not a failure", prompts.autonomy_directive(0).lower())

    def test_a_subagent_inherits_the_latitude(self):
        config.set_autonomy_level(1)
        self.assertIn("Autonomy level 1/10", prompts.system_prompt(subagent=True))

    def test_chat_mode_carries_no_latitude(self):
        config.set_autonomy_level(0)
        self.assertNotIn("Autonomy level", prompts.system_prompt(chat=True))


class AQuestionIsNotAPlan(unittest.TestCase):
    """The bug the dial would not have fixed, at every level."""

    def test_handing_a_decision_back_is_not_planning(self):
        for text in ("Let me know if you want me to proceed.",
                     "I'll need to free space first. Should I check what can be deleted?",
                     "Not enough disk space. Want me to check what we can delete?",
                     "Should I continue?",
                     "The disk has 12 GB and the model needs 40. Which do you want?"):
            self.assertFalse(guidance.plan_like(text), text)

    def test_genuine_planning_is_still_caught(self):
        for text in ("I'll start by exploring the repository structure.",
                     "Let me read the files first.",
                     "Now I will run the tests."):
            self.assertTrue(guidance.plan_like(text), text)

    def test_an_answer_is_still_not_a_plan(self):
        self.assertFalse(guidance.plan_like("Done. The model is in models.json."))


class TheGuidanceFollowsTheDial(Isolated):
    def test_at_low_latitude_a_failure_is_a_question(self):
        config.set_autonomy_level(2)
        block = guidance.for_step(errors=[("run_shell", "no space left on device")])
        self.assertIn("question", block.lower())
        self.assertNotIn("Fix the cause", block)

    def test_at_the_default_a_failure_is_still_fix_the_cause(self):
        config.set_autonomy_level(7)
        block = guidance.for_step(errors=[("run_shell", "no space left on device")])
        self.assertIn("Fix the cause", block)

    def test_at_low_latitude_nothing_is_owed_on_disk(self):
        config.set_autonomy_level(1)
        self.assertEqual(guidance.for_step(step=9, steps=10, nothing_written=True), "")

    def test_at_the_default_the_artifact_advisory_is_unchanged(self):
        config.set_autonomy_level(7)
        self.assertIn("Nothing has been written",
                      guidance.for_step(step=9, steps=10, nothing_written=True))

    def test_the_budget_block_still_says_stop_and_answer(self):
        config.set_autonomy_level(0)
        self.assertIn("answer now", guidance.for_step(step=9, steps=10))


class _FakeEngine:
    def __init__(self, steps):
        self.steps = steps
        self.i = 0
        self.prompts = []

    def __call__(self, messages, **kw):
        self.prompts.append(messages)
        idx = min(self.i, len(self.steps) - 1)
        self.i += 1
        for ev in self.steps[idx]:
            yield ev


def _talk(text):
    return [{"type": "text", "delta": text},
            {"type": "usage", "usage": {"input": 10, "output": 5}},
            {"type": "done", "model": {"ref": "p/m"}}]


class TheLoopRespectsTheDial(Isolated):
    def _drive(self, text):
        fake = _FakeEngine([_talk(text), _talk("Done.")])
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        orig_call = agent.call_tool
        agent.call_tool = lambda *a, **k: iter(())
        self.addCleanup(setattr, agent, "call_tool", orig_call)
        events = list(agent.run_turn([{"role": "user", "content": "go"}],
                                     project=None, ref="p/m", max_steps=4))
        return events, fake

    def test_at_low_latitude_a_talking_step_is_not_ordered_to_act(self):
        config.set_autonomy_level(1)
        events, fake = self._drive("I'll look at the disk first.")
        self.assertNotIn("planning detected",
                         " ".join(str(e.get("message", "")) for e in events))
        self.assertNotIn(guidance.nudge(),
                         json.dumps(fake.prompts, ensure_ascii=False))

    def test_at_the_default_the_nudge_is_unchanged(self):
        config.set_autonomy_level(7)
        events, fake = self._drive("I'll look at the disk first.")
        self.assertIn("planning detected",
                      " ".join(str(e.get("message", "")) for e in events))
        self.assertIn(guidance.nudge(), json.dumps(fake.prompts, ensure_ascii=False))


class TheRoutes(Isolated):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from backend.main import app
        self.client = TestClient(app)

    def test_get_reports_the_level_and_its_band(self):
        config.set_autonomy_level(3)
        body = self.client.get("/api/harness/autonomy-level").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["autonomy_level"], 3)
        self.assertEqual(body["band"], "low")
        self.assertEqual(body["default"], 7)
        self.assertEqual(body["max"], 10)

    def test_post_sets_and_clamps(self):
        body = self.client.post("/api/harness/autonomy-level", json={"level": 42}).json()
        self.assertEqual(body["autonomy_level"], 10)
        self.assertEqual(config.autonomy_level(), 10)

    def test_a_junk_body_is_not_a_500(self):
        for junk in (None, {}, {"level": "lots"}):
            r = self.client.post("/api/harness/autonomy-level", json=junk)
            self.assertEqual(r.status_code, 200, r.text[:120])
            self.assertEqual(r.json()["autonomy_level"], 7)


class TheDialIsUnderTheComposer(unittest.TestCase):
    """Where it lives is part of the feature: a setting three clicks away is a
    setting nobody changes between messages."""

    def setUp(self):
        self.app = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        self.settings = (ROOT / "static" / "platform.js").read_text(encoding="utf-8")
        self.css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
        self.html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

    def test_the_slider_is_in_the_composer_with_the_full_range(self):
        self.assertIn('id="autoLevel"', self.html)
        self.assertIn('min="0" max="10"', self.html)
        self.assertIn('class="composer-dial"', self.html)
        # Below the input, above the connection hint.
        self.assertLess(self.html.index('id="input"'), self.html.index('id="autoLevel"'))
        self.assertLess(self.html.index('id="autoLevel"'), self.html.index('id="connHint"'))

    def test_it_is_not_a_settings_row(self):
        self.assertNotIn("autoLevel", self.settings)
        self.assertNotIn("autonomy-level", self.settings)

    def test_it_is_wired_to_the_server(self):
        self.assertIn("'/api/harness/autonomy-level'", self.app)
        self.assertIn("{ level: Number(autoLevel.value) }", self.app)
        self.assertIn("loadAutonomyDial()", self.app)

    def test_the_band_is_visible_beside_the_number(self):
        self.assertIn('id="autoBand"', self.html)
        self.assertIn('id="autoVal"', self.html)
        self.assertIn(".composer-dial", self.css)

    def test_the_assets_are_cache_busted(self):
        import re
        v = dict(re.findall(r"(app\.js|style\.css)\?v=(\d+)", self.html))
        self.assertGreaterEqual(int(v["app.js"]), 52)
        self.assertGreaterEqual(int(v["style.css"]), 47)


if __name__ == "__main__":
    unittest.main()
