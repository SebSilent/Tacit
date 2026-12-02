"""P3.4: each mechanism is measured alone, so each needs a switch of its own.

The rule in the plan is that a heuristic has to earn its place with a held-out
comparison, and a comparison needs one mechanism off while everything else stays
byte-identical. These tests pin the switches themselves: what an off name
suppresses, what it never touches, and that an unrecognised name changes nothing
(a typo must not quietly disable a mechanism and produce a run that looks like a
measurement). The runner-side arm validation lives in scripts/eval_matrix.py.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, guidance  # noqa: E402
from backend.ai import engine  # noqa: E402


class TheSwitch(unittest.TestCase):
    def setUp(self):
        self._prev = os.environ.get("TACIT_OFF_MECHANISMS")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._prev is None:
            os.environ.pop("TACIT_OFF_MECHANISMS", None)
        else:
            os.environ["TACIT_OFF_MECHANISMS"] = self._prev

    def test_default_is_everything_on(self):
        os.environ.pop("TACIT_OFF_MECHANISMS", None)
        self.assertTrue(all(guidance.mechanism(m) for m in guidance._MECHANISMS))

    def test_a_named_mechanism_is_off_and_the_rest_stay_on(self):
        os.environ["TACIT_OFF_MECHANISMS"] = "verify, plan_like"
        self.assertFalse(guidance.mechanism("verify"))
        self.assertFalse(guidance.mechanism("plan_like"))
        self.assertTrue(guidance.mechanism("uncapped_retry"))

    def test_an_unknown_name_disables_nothing(self):
        # A typo has to read as "no ablation", not as a silent mechanism loss.
        os.environ["TACIT_OFF_MECHANISMS"] = "verfy"
        self.assertTrue(guidance.mechanism("verify"))

    def test_the_master_guidance_switch_still_wins(self):
        os.environ["TACIT_OFF_MECHANISMS"] = ""
        guidance.set_enabled(False)
        self.addCleanup(guidance.set_enabled, True)
        self.assertFalse(any(guidance.mechanism(m) for m in guidance._MECHANISMS))


class DrivenTurn(unittest.TestCase):
    """What an off mechanism actually stops the loop from doing."""

    def setUp(self):
        self._orig_stream, self._orig_tool = engine.stream_chat, agent.call_tool
        self._prev = os.environ.get("TACIT_OFF_MECHANISMS")
        self.seen = []
        self.addCleanup(self._restore)

    def _restore(self):
        agent.engine.stream_chat = self._orig_stream
        agent.call_tool = self._orig_tool
        if self._prev is None:
            os.environ.pop("TACIT_OFF_MECHANISMS", None)
        else:
            os.environ["TACIT_OFF_MECHANISMS"] = self._prev

    def _drive(self, script):
        self.kwargs = []

        def fake(msgs, **k):
            self.kwargs.append(k)
            self.seen.append([m.get("content", "") for m in msgs
                              if m.get("role") == "system"])
            return iter(script[min(len(self.seen) - 1, len(script) - 1)])
        agent.engine.stream_chat = fake

        def fake_tool(name, a, ctx, out, call=None):
            out["result"] = "wrote attack.py" if name == "write_file" else "ok"
            return iter([])
        agent.call_tool = fake_tool
        return list(agent.run_turn([{"role": "system", "content": "base"},
                                    {"role": "user", "content": "Write attack.py"}],
                                   project=None, max_steps=6))

    def write_then_stop(self):
        return [[{"type": "tool_calls", "calls": [{"id": "w", "name": "write_file",
                   "arguments": '{"path": "attack.py", "content": "x"}'}]},
                  {"type": "done", "model": None, "finish": "stop"}],
                 [{"type": "text", "delta": "finished"},
                  {"type": "done", "model": None, "finish": "stop"}]]

    def test_verify_off_skips_the_relevance_round(self):
        os.environ["TACIT_OFF_MECHANISMS"] = "verify"
        self._drive(self.write_then_stop())
        self.assertFalse([s for round_sys in self.seen for s in round_sys
                          if "never executed" in s], self.seen)

    def test_verify_on_still_asks_for_the_run(self):
        os.environ["TACIT_OFF_MECHANISMS"] = ""
        self._drive(self.write_then_stop())
        self.assertTrue([s for round_sys in self.seen for s in round_sys
                         if "never executed" in s], "the default arm must not drift")

    def test_plan_like_off_leaves_a_planning_step_alone(self):
        os.environ["TACIT_OFF_MECHANISMS"] = "plan_like"
        self._drive([[{"type": "text", "delta": "I'll start by exploring the repo"},
                      {"type": "done", "model": None, "finish": "stop"}],
                     [{"type": "text", "delta": "done"},
                      {"type": "done", "model": None, "finish": "stop"}]])
        self.assertFalse([s for round_sys in self.seen for s in round_sys
                          if "Do it now" in s], self.seen)

    def test_plan_like_on_still_nudges_a_planning_step(self):
        os.environ["TACIT_OFF_MECHANISMS"] = ""
        self._drive([[{"type": "text", "delta": "I'll start by exploring the repo"},
                      {"type": "done", "model": None, "finish": "stop"}],
                     [{"type": "text", "delta": "done"},
                      {"type": "done", "model": None, "finish": "stop"}]])
        self.assertTrue([s for round_sys in self.seen for s in round_sys
                         if "Do it now" in s], self.seen)

    def test_uncapped_retry_off_does_not_re_ask_a_severed_round(self):
        os.environ["TACIT_OFF_MECHANISMS"] = "uncapped_retry"
        half = '{"path": "a.py", "content": "def a('
        self._drive([[{"type": "tool_calls", "calls": [{"id": "w", "name": "write_file",
                        "arguments": half}]},
                      {"type": "done", "model": None, "finish": "length"}],
                     [{"type": "text", "delta": "ok"},
                      {"type": "done", "model": None, "finish": "stop"}]])
        self.assertEqual(sum(1 for k in self.kwargs if k.get("max_tokens") == 0), 0,
                         "the uncapped resend is exactly what the switch removes")

    def test_the_default_arm_still_resends_uncapped(self):
        # The positive control: without it the switch test above could pass
        # because the mechanism never ran in either arm.
        os.environ["TACIT_OFF_MECHANISMS"] = ""
        half = '{"path": "a.py", "content": "def a('
        self._drive([[{"type": "tool_calls", "calls": [{"id": "w", "name": "write_file",
                        "arguments": half}]},
                      {"type": "done", "model": None, "finish": "length"}],
                     [{"type": "text", "delta": "ok"},
                      {"type": "done", "model": None, "finish": "stop"}]])
        self.assertIn(0, [k.get("max_tokens") for k in self.kwargs])


if __name__ == "__main__":
    unittest.main()