"""P3.5: what the thinking level may and may not do inside a turn.

Two invariants this program can promise without a live benchmark.

The turn's thinking level is decided before the loop and never changed mid-loop.
Some providers refuse a request whose reasoning effort differs from the one the
conversation started with, and a harness that escalated per round would fail the
next call with a status code nobody can explain. Every round of a turn sends the
same effort, including the salvage and closing rounds.

The fold note is the one call allowed a different level: it is a separate request
on a separate model, made to compress text that is already distilled, and asking
a thinking model not to think there is the whole point of the summariser setting.
It asks for off only where the model has an off switch.

The remaining P3.5 clauses (escalation after distinct failures, a high-effort
review for risky changes) are mechanisms that change cost and behavior, and P3.4
requires them to earn their place through a held-out ablation before they ship.
They are recorded as gated rather than added on a hunch.
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config, thinking  # noqa: E402
from backend.ai import engine  # noqa: E402


class OneEffortPerTurn(unittest.TestCase):
    def setUp(self):
        self._orig_stream = engine.stream_chat
        self._orig_tool = agent.call_tool
        self.addCleanup(self._restore)
        self.seen = []

    def _restore(self):
        engine.stream_chat = self._orig_stream
        agent.call_tool = self._orig_tool

    def _drive(self, rounds, **kw):
        def fake(msgs, **k):
            self.seen.append(k.get("reasoning_effort"))
            return iter(rounds.pop(0))

        def fake_tool(name, a, ctx, out, call=None):
            out["result"] = "ok"
            return iter([])
        engine.stream_chat = fake
        agent.call_tool = fake_tool
        return list(agent.run_turn([{"role": "user", "content": "go"}],
                                   project=None, max_steps=4, **kw))

    def test_every_round_carries_the_turn_level(self):
        self._drive([
            [{"type": "tool_calls", "calls": [{"id": "a", "name": "read_file",
               "arguments": '{"path": "x.py"}'}]}, {"type": "done", "model": None}],
            [{"type": "text", "delta": "done"}, {"type": "done", "model": None}],
        ], reasoning="medium")
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(set(self.seen), {"medium"})

    def test_a_turn_with_no_level_never_invents_one(self):
        self._drive([[{"type": "text", "delta": "answer"},
                      {"type": "done", "model": None}]])
        self.assertEqual(self.seen, [None])

    def test_the_salvage_and_closing_rounds_keep_the_level(self):
        # A cut-off write forces a salvage round; it must not re-ask at a
        # different effort than the turn started with.
        half = '{"path": "a.py", "content": "def a('
        self._drive([
            [{"type": "tool_calls", "calls": [{"id": "w", "name": "write_file",
               "arguments": half}]}, {"type": "done", "model": None,
              "finish": "length"}],
            [{"type": "text", "delta": "no more tools"},
             {"type": "done", "model": None}],
        ], reasoning="high")
        self.assertTrue(self.seen)
        self.assertEqual(set(self.seen), {"high"})


class TheFoldIsItsOwnCall(unittest.TestCase):
    """The summariser may ask for off, because it is not the tool loop."""

    def setUp(self):
        self._orig_call = agent._summarise_call
        self._orig_supports = thinking.supports_off
        self.seen = None
        self.addCleanup(self._restore)

    def _restore(self):
        agent._summarise_call = self._orig_call
        thinking.supports_off = self._orig_supports

    def _run(self, supports):
        thinking.supports_off = lambda ref: supports

        def fake_call(text, ref, effort):
            self.seen = effort
            return {"content": "note", "usage": {}}
        agent._summarise_call = fake_call
        return agent._summarise("some transcript", "s/m", "s/m")

    def test_a_model_with_an_off_switch_is_asked_not_to_think(self):
        self._run(True)
        self.assertEqual(self.seen, "none")

    def test_a_model_without_one_is_left_at_its_own_default(self):
        # Sending a name the endpoint does not list resolves to its default in
        # silence, which is the same claim the picker refuses to make.
        self._run(False)
        self.assertIsNone(self.seen)


class DelegationHonoursTheSetting(unittest.TestCase):
    def setUp(self):
        self._orig = config.delegate_model
        self.addCleanup(self._restore)

    def _restore(self):
        config.delegate_model = self._orig

    def test_a_subagent_runs_on_the_delegate_model_not_the_parent(self):
        config.delegate_model = lambda: "pool/small"
        self.assertEqual(agent.delegate_ref("session/big"), "pool/small")

    def test_without_a_setting_the_parent_model_still_runs_the_work(self):
        config.delegate_model = lambda: ""
        self.assertEqual(agent.delegate_ref("session/big"), "session/big")


if __name__ == "__main__":
    unittest.main()