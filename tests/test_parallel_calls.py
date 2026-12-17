"""The parallel tool-call scheduler end to end.

A model that issues several calls in one round hands the harness a claim about
independence the model cannot prove. The scheduler owns the decision: a policy
table classifies every tool name by what it can disturb, unknown names fail
closed, and the round is planned in model order with a barrier at every call
whose policy is exclusive. These tests hold that behaviour from both ends -
the planner alone, and the loop driving real tool calls through it - because
a planner that never runs is the same lie as a plan nobody checked.
"""

import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    """Points every storage path under the user's home at a temporary one."""

    def setUp(self):
        self._tmp_dir = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self._tmp_dir.cleanup)
        home = Path(self._tmp_dir.name)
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


class ProjectFixture(Isolated):
    """A small throwaway project to point the file tools at."""

    def setUp(self):
        super().setUp()
        import tempfile
        self._proj = tempfile.TemporaryDirectory()
        self.addCleanup(self._proj.cleanup)
        root = Path(self._proj.name)
        for n in range(6):
            (root / f"file_{n}.py").write_text(
                f"def marker_{n}():\n    return {n}\n", encoding="utf-8")
        self.root = root

    def proj(self) -> str:
        return str(self.root)


def _tool_step(*calls):
    """One model round of tool calls, ending the step the way a provider does."""
    return [{"type": "tool_calls", "calls": [
        {"id": cid, "name": name, "arguments": json.dumps(args)}
        for cid, name, args in calls]},
        {"type": "usage", "usage": {"input": 100, "output": 5, "total": 105}},
        {"type": "done", "model": {"ref": "p/m"}}]


def _text_step(text):
    """A closing round with no tool calls."""
    return [{"type": "text", "delta": text},
            {"type": "usage", "usage": {"input": 120, "output": 8, "total": 128}},
            {"type": "done", "model": {"ref": "p/m"}}]


# ── the policy table ─────────────────────────────────────────────────────
class TestToolPolicy(unittest.TestCase):
    def test_known_reads_are_readonly(self):
        for name in ("read_file", "list_files", "glob_files", "grep_files"):
            self.assertEqual(agent.tool_policy(name), agent.POLICY_READONLY)

    def test_delegations_and_fetch_are_parallel(self):
        self.assertEqual(agent.tool_policy(agent.SUBTASK), agent.POLICY_PARALLEL)
        self.assertEqual(agent.tool_policy("fetch"), agent.POLICY_PARALLEL)

    def test_unknown_names_fail_closed(self):
        # Fail closed is the whole rule: a tool the table has never read, a
        # plugin call, a direct MCP tool, all run alone until someone decides
        # otherwise on purpose.
        for name in ("mcp__some_server_thing", "some_plugin_tool",
                     "research", "run_shell", "write_file", "browser", ASK):
            self.assertEqual(agent.tool_policy(name), agent.POLICY_EXCLUSIVE)

    def test_evidence_splits_by_action(self):
        self.assertEqual(agent.tool_policy("evidence", {"action": "get"}),
                         agent.POLICY_READONLY)
        self.assertEqual(agent.tool_policy("evidence", {"action": "list"}),
                         agent.POLICY_READONLY)
        self.assertEqual(agent.tool_policy("evidence", {"action": "add"}),
                         agent.POLICY_EXCLUSIVE)
        self.assertEqual(agent.tool_policy("evidence", {}),
                         agent.POLICY_READONLY)
        self.assertEqual(agent.tool_policy("evidence", {"action": "purge"}),
                         agent.POLICY_EXCLUSIVE)


ASK = "ask"


# ── the round planner ────────────────────────────────────────────────────
class TestRoundRung(unittest.TestCase):
    def test_two_reads_may_run_together(self):
        specs = [("a", "read_file", {"path": "x.py"}),
                 ("b", "read_file", {"path": "y.py"})]
        self.assertEqual(agent._round_rung(specs), specs)

    def test_the_first_exclusive_call_is_a_barrier(self):
        # The single read ahead of the barrier cannot overlap with anything, so
        # the whole round stays serial: a group of one is no concurrency.
        specs = [("a", "read_file", {"path": "x.py"}),
                 ("b", "run_shell", {"command": "pwd"}),
                 ("c", "read_file", {"path": "y.py"})]
        self.assertEqual(agent._round_rung(specs), [])

    def test_a_leading_write_bars_everything(self):
        specs = [("a", "write_file", {"path": "x.py", "content": "hi"}),
                 ("b", "read_file", {"path": "y.py"})]
        self.assertEqual(agent._round_rung(specs), [])

    def test_an_unknown_tool_is_its_own_barrier_after_a_read(self):
        specs = [("a", "read_file", {"path": "x.py"}),
                 ("b", "mcp__unknown", {})]
        self.assertEqual(agent._round_rung(specs), [])

    def test_the_cap_bounds_the_rung(self):
        original = config.PARALLEL_CALLS_MAX
        config.PARALLEL_CALLS_MAX = 2
        self.addCleanup(setattr, config, "PARALLEL_CALLS_MAX", original)
        specs = [("a", "read_file", {"path": "x.py"}),
                 ("b", "read_file", {"path": "y.py"}),
                 ("c", "read_file", {"path": "z.py"})]
        self.assertEqual(agent._round_rung(specs), specs[:2])

    def test_an_identical_repeat_closes_the_rung(self):
        # Two identical calls never race in two workers; the twin is left to
        # the serial loop, where the repeat guard answers it. Here the twin is
        # the whole remaining round, so no group forms at all.
        specs = [("a", "read_file", {"path": "x.py"}),
                 ("b", "read_file", {"path": "x.py"})]
        self.assertEqual(agent._round_rung(specs), [])

    def test_an_identical_repeat_closes_the_rung_for_everyone_behind_it(self):
        # The twin closes the rung; the distinct read behind it is past the
        # barrier too, so it runs in its model position after the group lands.
        specs = [("a", "read_file", {"path": "x.py"}),
                 ("b", "read_file", {"path": "x.py"}),
                 ("c", "read_file", {"path": "z.py"})]
        self.assertEqual(agent._round_rung(specs), [])

    def test_a_single_call_never_becomes_a_rung(self):
        self.assertEqual(agent._round_rung([("a", "read_file", {"path": "x.py"})]), [])

    def test_delegation_mixed_with_reads_runs_whole(self):
        specs = [("a", agent.SUBTASK, {"prompt": "map lib"}),
                 ("b", "grep_files", {"pattern": "def", "path": "."}),
                 ("c", "fetch", {"url": "https://example.com"})]
        self.assertEqual(agent._round_rung(specs), specs)


# ── the planner inside the run loop ──────────────────────────────────────
class TestConcurrentRound(ProjectFixture):
    def _drive(self, script, **kwargs):
        from tests.test_claims import ScriptedEngine
        fake = ScriptedEngine(script)
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        msgs = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "go"}]
        events = list(agent.run_turn(msgs, project=self.proj(), ref="p/m", **kwargs))
        return events, fake

    def test_whole_readonly_round_runs_at_once(self):
        # A barrier no planner can see: both workers must reach it before either
        # leaves. Serial execution deadlocks one worker and times the other out.
        barrier = threading.Barrier(2, timeout=10)

        def fake_tool(name, args, ctx, out, call=None):
            barrier.wait()
            out["result"] = f"read {args.get('path')}"
            return iter(())

        orig_tool = agent.call_tool
        agent.call_tool = fake_tool
        self.addCleanup(setattr, agent, "call_tool", orig_tool)
        events, _ = self._drive([_tool_step(("c1", "read_file", {"path": "a"}),
                                            ("c2", "read_file", {"path": "b"})),
                                 _text_step("done")])
        ends = [e for e in events if e["type"] == "tool_end"]
        self.assertEqual({e["id"] for e in ends}, {"c1", "c2"})
        self.assertTrue(all("read " in e["result"] for e in ends), ends)

    def test_results_pair_back_in_model_order(self):
        # The wire shape is produced by transcript_messages: one assistant row of
        # tool_calls, then one tool row per call. A concurrent round must replay
        # in the model's order, whatever the workers' own finish order was.

        def fake_tool(name, args, ctx, out, call=None):
            # Finish in the opposite order the model asked for them.
            time.sleep(0.03 if args.get("path") == "a" else 0)
            out["result"] = f"RESULT {args.get('path')}"
            return iter(())

        orig_tool = agent.call_tool
        agent.call_tool = fake_tool
        self.addCleanup(setattr, agent, "call_tool", orig_tool)
        events, _ = self._drive([_tool_step(("c1", "read_file", {"path": "a"}),
                                            ("c2", "read_file", {"path": "b"})),
                                 _text_step("done")])
        self.assertEqual([e["id"] for e in (e for e in events
                                            if e["type"] == "tool_end")], ["c1", "c2"])
        # The stored transcript answers exactly those ids, in that order.
        ends = [e for e in events if e["type"] == "tool_end"]
        self.assertTrue(ends[0]["result"].endswith("a"), ends[0])
        self.assertTrue(ends[1]["result"].endswith("b"), ends[1])

    def test_a_mixed_round_bars_the_write_until_reads_land(self):
        # The planner runs the two reads together and leaves the write to the
        # serial loop, so nothing observes a pre-write state the order cannot
        # explain: the write's start event is the proof it ran after both.
        ran: list[str] = []
        lock = threading.Lock()

        def fake_tool(name, args, ctx, out, call=None):
            with lock:
                ran.append(args.get("path"))
            out["result"] = f"ran {args.get('path')}"
            return iter(())

        orig_tool = agent.call_tool
        agent.call_tool = fake_tool
        self.addCleanup(setattr, agent, "call_tool", orig_tool)
        events, _ = self._drive([_tool_step(("c1", "read_file", {"path": "a"}),
                                            ("c2", "read_file", {"path": "b"}),
                                            ("c3", "write_file",
                                             {"path": "c.py", "content": "x"})),
                                 _text_step("done")])
        # The reads overlap in one worker launch; the write runs after the group.
        self.assertEqual(ran[2], "c.py", ran)
        ends = [e for e in events if e["type"] == "tool_end"]
        self.assertEqual([e["id"] for e in ends], ["c1", "c2", "c3"])

    def test_one_failing_call_leaves_its_sibling_whole(self):

        def fake_tool(name, args, ctx, out, call=None):
            if args.get("path") == "absent.py":
                raise RuntimeError("no such file")
            out["result"] = f"read {args.get('path')}"
            return iter(())

        orig_tool = agent.call_tool
        agent.call_tool = fake_tool
        self.addCleanup(setattr, agent, "call_tool", orig_tool)
        events, _ = self._drive([_tool_step(("c1", "read_file", {"path": "absent.py"}),
                                            ("c2", "read_file", {"path": "b.py"})),
                                 _text_step("done")])
        ends = {e["id"]: e for e in events if e["type"] == "tool_end"}
        self.assertTrue(ends["c1"]["is_error"], ends["c1"])
        self.assertIn("ERROR", ends["c1"]["result"])
        self.assertFalse(ends["c2"]["is_error"], ends["c2"])



    def test_a_serialised_round_keeps_the_model_order_without_workers(self):
        # No rung at all (a write first), so every call keeps its position: the
        # transcript still pairs one result per id, in the model's order.

        def fake_tool(name, args, ctx, out, call=None):
            out["result"] = f"ran {args.get('path')} via {name}"
            return iter(())

        orig_tool = agent.call_tool
        agent.call_tool = fake_tool
        self.addCleanup(setattr, agent, "call_tool", orig_tool)
        events, _ = self._drive([_tool_step(("c1", "write_file",
                                            {"path": "a.py", "content": "x"}),
                                            ("c2", "read_file", {"path": "a.py"})),
                                 _text_step("done")])
        ends = [e for e in events if e["type"] == "tool_end"]
        self.assertEqual([e["id"] for e in ends], ["c1", "c2"])
        self.assertIn("via write_file", ends[0]["result"])
        self.assertIn("via read_file", ends[1]["result"])


class TestRunnerStopGuard(Isolated):
    def test_a_worker_never_starts_after_the_turn_stopped(self):
        # Stop is set between the model's answer and the dispatch: the workers
        # are planned but never launch, and each call reports it plainly.
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stop = threading.Event()
        stop.set()
        started = []

        def fake_tool(name, args, ctx, out, call=None):
            started.append(name)
            out["result"] = "ran"
            return iter(())

        orig_tool = agent.call_tool
        agent.call_tool = fake_tool
        self.addCleanup(setattr, agent, "call_tool", orig_tool)
        results: dict = {}
        specs = [("c1", "read_file", {"path": "a"}),
                 ("c2", "read_file", {"path": "b"})]
        list(agent._run_parallel(specs, {"session": "s", "stop": stop}, results))
        self.assertEqual(started, [], "a stopped turn must not start new work")
        self.assertEqual({out["result"] for out in results.values()},
                         {"cancelled before the call started (the turn was stopped)"})
