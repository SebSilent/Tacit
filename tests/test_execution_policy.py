"""P3.1: three explicit execution policies, and what each one may force.

The bug this pins: the delivery guarantee was one user preference consulted from
inside the loop, so the same answer applied to a person at the keyboard, an
unattended autonomy chain and a graded benchmark run. The consequence was a
switch that could not mean what it said in all three places: turning it off to
hand-steer a session also turned it off for a run nobody was watching.

The tests below hold the three meanings apart, and they hold the default one
byte for byte: an interactive prompt is the prompt that shipped, with no policy
wording added.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config, manifest, policy  # noqa: E402
from backend.ai import prompts  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    """Keep these tests off the machine's real preferences and state."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore_config)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)

    def _restore_config(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)


class ResolvingThePolicy(unittest.TestCase):
    def setUp(self):
        self._prev = os.environ.pop("TACIT_POLICY", None)
        self.addCleanup(self._restore)

    def _restore(self):
        if self._prev is not None:
            os.environ["TACIT_POLICY"] = self._prev
        else:
            os.environ.pop("TACIT_POLICY", None)

    def test_an_ordinary_turn_is_interactive(self):
        self.assertEqual(policy.active(), policy.INTERACTIVE)

    def test_an_autonomy_chain_is_autonomous(self):
        self.assertEqual(policy.active(autonomy=True), policy.AUTONOMOUS)

    def test_an_explicit_choice_wins_over_autonomy(self):
        self.assertEqual(policy.active(policy.BENCHMARK, autonomy=True),
                         policy.BENCHMARK)

    def test_the_operator_knob_is_honoured(self):
        os.environ["TACIT_POLICY"] = "benchmark"
        self.assertEqual(policy.active(), policy.BENCHMARK)

    def test_a_typo_relaxes_to_interactive(self):
        # A bad environment value must not stop a turn. The conservative
        # reading is the one that only relaxes forced work.
        os.environ["TACIT_POLICY"] = "benchmrk"
        self.assertEqual(policy.active(), policy.INTERACTIVE)


class WhatEachPolicyForces(unittest.TestCase):
    def setUp(self):
        self._orig = config.deliver_guarantee
        config.deliver_guarantee = lambda: False
        self.addCleanup(self._restore)

    def _restore(self):
        config.deliver_guarantee = self._orig

    def test_interactive_follows_the_persons_switch(self):
        self.assertFalse(policy.deliver(policy.INTERACTIVE))

    def test_autonomous_cannot_end_quietly_short_of_the_artifact(self):
        self.assertTrue(policy.deliver(policy.AUTONOMOUS))

    def test_benchmark_always_has_the_delivery_contract(self):
        self.assertTrue(policy.deliver(policy.BENCHMARK))


class TheStandingPrompt(Isolated):
    def test_interactive_is_byte_identical_to_the_old_prompt(self):
        plain = prompts.system_prompt(None, False, chat=False)
        chosen = prompts.system_prompt(None, False, chat=False,
                                       policy=policy.INTERACTIVE)
        self.assertEqual(plain, chosen)
        self.assertNotIn("running autonomously", chosen)

    def test_benchmark_adds_no_wording(self):
        # New benchmark wording has to earn its place through an ablation; until
        # then the prompt is the interactive one exactly.
        self.assertEqual(prompts.system_prompt(None, False, chat=False),
                         prompts.system_prompt(None, False, chat=False,
                                               policy=policy.BENCHMARK))

    def test_autonomous_states_the_stopping_rule(self):
        text = prompts.system_prompt(None, False, chat=False,
                                     policy=policy.AUTONOMOUS)
        self.assertIn("running autonomously", text)
        self.assertIn("evidence", text)

    def test_autonomy_flag_is_enough_without_an_explicit_name(self):
        text = prompts.system_prompt(None, False, chat=False, autonomy=True)
        self.assertEqual(text, prompts.system_prompt(None, False, chat=False,
                                                     policy=policy.AUTONOMOUS))

    def test_a_subagent_gets_no_policy_block(self):
        sub = prompts.system_prompt(None, False, subagent=True, autonomy=True)
        self.assertNotIn("running autonomously", sub)

    def test_chat_gets_no_policy_block(self):
        chat = prompts.system_prompt(None, False, chat=True, autonomy=True)
        self.assertNotIn("running autonomously", chat)


class TheTurnMechanics(Isolated):
    """The verify round is the observable consequence of the policy."""

    def _drive(self, name):
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        asks, runs = [], []

        def fake_stream(msgs, **k):
            last = str(next((m for m in reversed(msgs)
                             if m.get("role") in ("user", "system")), {}).get("content") or "")
            asks.append(last)
            if "never executed" in last:
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "v", "name": "run_shell",
                     "arguments": '{"command": "python check.py"}'}]},
                    {"type": "done", "model": None, "finish": "stop"}])
            if "write_file" not in [n for n, _a in runs]:
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "w", "name": "write_file",
                     "arguments": json.dumps({"path": "check.py",
                                              "content": "print(1)"})}]},
                    {"type": "done", "model": None, "finish": "stop"}])
            return iter([{"type": "text", "delta": "done"},
                         {"type": "done", "model": None, "finish": "stop"}])

        def fake_tool(tool, a, ctx, out, call=None):
            runs.append((tool, str(a.get("path") or "")))
            out["result"] = "ok"
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            list(agent.run_turn(
                [{"role": "system", "content": "base"},
                 {"role": "user", "content": "Write check.py and make sure it runs."}],
                project=None, max_steps=6, policy=name))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        return asks, runs

    def setUp(self):
        super().setUp()
        self._orig_deliver = config.deliver_guarantee
        config.deliver_guarantee = lambda: False
        self.addCleanup(self._restore_deliver)

    def _restore_deliver(self):
        config.deliver_guarantee = self._orig_deliver

    def test_interactive_with_the_switch_off_does_not_force_a_verify(self):
        asks, _runs = self._drive(policy.INTERACTIVE)
        self.assertFalse([a for a in asks if "never executed" in a], asks)

    def test_autonomous_forces_the_verify_round(self):
        asks, runs = self._drive(policy.AUTONOMOUS)
        self.assertTrue([a for a in asks if "never executed" in a], asks)
        self.assertIn("run_shell", [n for n, _a in runs])


class TheEvidence(unittest.TestCase):
    def test_the_manifest_names_the_policy(self):
        d = manifest.RunManifest(session="s", model="", kind="interactive",
                                 policy=policy.BENCHMARK).data
        self.assertEqual(d["execution_policy"], policy.BENCHMARK)

    def test_the_manifest_defaults_to_interactive(self):
        d = manifest.RunManifest(session="s", model="", kind="interactive").data
        self.assertEqual(d["execution_policy"], policy.INTERACTIVE)


class TheWorkerCarriesIt(unittest.TestCase):
    def test_the_policy_reaches_the_worker_argv(self):
        from backend import turn_worker

        class Capture(turn_worker.TurnWorker):
            def __init__(self):
                super().__init__("s")
                self.argv = []

            def _spawn_proc(self, role, argv, session):
                self.argv = argv
                return True

            def _handshake(self, payload):
                return True

        prev_mode, prev_cmd = turn_worker.worker_mode, turn_worker._worker_command
        turn_worker.worker_mode = lambda: "process"
        turn_worker._worker_command = lambda: ["python", "-m", "backend.turn_worker"]
        self.addCleanup(self._restore, prev_mode, prev_cmd)
        w = Capture()
        self.assertTrue(w.start(project=None, ref=None, chat=False, session="s",
                                has_instructions=False, reasoning=None,
                                max_steps=None, messages=[], trace=[],
                                policy=policy.AUTONOMOUS))
        self.assertIn("--policy", w.argv)
        self.assertEqual(w.argv[w.argv.index("--policy") + 1], policy.AUTONOMOUS)

    def _restore(self, prev_mode, prev_cmd):
        from backend import turn_worker
        turn_worker.worker_mode = prev_mode
        turn_worker._worker_command = prev_cmd


if __name__ == "__main__":
    unittest.main()