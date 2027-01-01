"""Programmatic tool calling: a program that runs tools, and the walls around it.

The point of the feature is one round trip where three would do; the point of these
tests is that nothing about a tool call changes because it arrived from inside a
program. Same ids, same results, same `is_error`, same stop, same policy refusals -
and a program that cannot finish is stopped by a bound that names itself, leaving the
calls it did make in the log.
"""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config, ptc  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._home = tempfile.TemporaryDirectory()
        self._proj = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._home.cleanup)
        self.addCleanup(self._proj.cleanup)
        home = Path(self._home.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._prior_home = config.HOME
        self.addCleanup(self._restore)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self.root = Path(self._proj.name)
        (self.root / "a.py").write_text("# alpha head\nz = 1\n", encoding="utf-8")
        (self.root / "b.py").write_text("# beta head\nz = 2\n", encoding="utf-8")
        (self.root / "c.py").write_text("# gamma head\nz = 3\n", encoding="utf-8")
        self.ctx = {"project": str(self.root), "session": "s-1"}
        self._env = {k: os.environ.get(k) for k in
                     ("TACIT_PTC", "TACIT_PTC_MODELS", "TACIT_PTC_CALLS", "TACIT_PTC_ITER")}
        os.environ["TACIT_PTC"] = "1"
        self.addCleanup(self._reset_env)

    def _reset_env(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _restore(self):
        config.HOME = self._prior_home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def prog(self, src, ctx=None):
        # Not called run(): TestCase.run is the runner itself.
        return ptc.run_program(src, ctx or self.ctx)


class TestGating(Isolated):
    def test_off_by_default(self):
        os.environ["TACIT_PTC"] = "0"
        self.assertFalse(ptc.available())
        self.assertEqual(ptc.extra_schemas(), [])

    def test_the_schema_is_appended_and_the_registry_is_not(self):
        names = [t["function"]["name"] for t in agent.tools_for(ref="p/m")]
        self.assertIn("run_program", names)
        self.assertEqual(len(agent.TOOLS), 24,
                         "the published per-profile figures are measured from the registry")

    def test_a_family_list_narrows_the_offer(self):
        os.environ["TACIT_PTC_MODELS"] = "gpt"
        self.assertTrue(ptc.available("openai/gpt-5"))
        self.assertFalse(ptc.available("anthropic/claude-x"))
        self.assertFalse(ptc.available(None))

    def test_a_model_with_no_family_is_refused_when_a_list_is_set(self):
        os.environ["TACIT_PTC_MODELS"] = "gpt"
        self.assertFalse(ptc.available("vendor/mystery-9000"))

    def test_run_program_is_a_read_in_the_scheduler(self):
        self.assertEqual(agent.tool_policy("run_program"), agent.POLICY_READONLY)


class TestProgramsRun(Isolated):
    def test_three_reads_cost_one_round_and_are_logged(self):
        text, log = self.prog(
            'heads = [read_file(path=p).splitlines()[0] for p in ["a.py", "b.py", "c.py"]]\n'
            '" | ".join(h.split("\\t")[-1] for h in heads)')
        self.assertIn("alpha head", text)
        self.assertIn("gamma head", text)
        self.assertEqual([r["name"] for r in log], ["read_file"] * 3)
        self.assertEqual([r["id"] for r in log], ["prog1", "prog2", "prog3"])
        self.assertFalse(any(r["is_error"] for r in log))

    def test_positional_arguments_mean_what_they_mean_at_the_top_level(self):
        text, log = self.prog('read_file("a.py")')
        self.assertIn("alpha head", text)
        self.assertEqual(log[0]["name"], "read_file")

    def test_a_failing_call_is_marked_and_the_program_survives_it(self):
        text, log = self.prog('read_file(path="nope.py")')
        self.assertTrue(log[0]["is_error"], log[0])
        self.assertIn("ERROR", text)

    def test_the_value_of_the_last_expression_is_the_answer(self):
        text, _ = self.prog('x = 2\nx * 21')
        self.assertTrue(text.startswith("42"), text)

    def test_fstrings_and_methods_of_values_work(self):
        text, _ = self.prog('name = "flarb"\nf"hello {name.upper()}"')
        self.assertTrue(text.startswith("hello FLARB"), text)

    def test_dict_and_list_shapes_survive(self):
        text, _ = self.prog('{"a": [1, 2], "b": "x"}')
        self.assertIn("'a': [1, 2]", text)

    def test_a_stop_set_before_a_call_ends_the_program_with_its_log(self):
        stop = threading.Event()
        stop.set()
        ctx = dict(self.ctx, stop=stop)
        text, log = self.prog('read_file(path="a.py")', ctx)
        self.assertIn("stopped", text)


class TestWalls(Isolated):
    def test_no_imports(self):
        self.assertIn("outside the program language", self.prog("import os")[0])

    def test_no_definitions_or_classes(self):
        self.assertIn("outside the program language", self.prog("def f():\n    return 1")[0])
        self.assertIn("outside the program language", self.prog("class A: pass")[0])

    def test_no_attribute_reach_into_the_harness(self):
        for src in ("read_file.__globals__", "'x'.__class__", "().__class__.__base__"):
            self.assertIn("ERROR", self.prog(src)[0], src)

    def test_no_file_or_network_reach_of_its_own(self):
        for src in ("open('/etc/passwd')", "__import__('os')", "eval('1')"):
            self.assertIn("ERROR", self.prog(src)[0], src)

    def test_a_mutating_tool_is_refused_by_name_and_policy(self):
        text, log = self.prog('write_file(path="x.py", content="hi")')
        self.assertIn("write_file is exclusive", text)
        self.assertIn("cannot run inside a program", text)
        self.assertEqual(log, [], "a refused call never happened")
        self.assertFalse((self.root / "x.py").exists())

    def test_shell_is_refused_too(self):
        self.assertIn("exclusive", self.prog('run_shell(command="ls")')[0])

    def test_the_call_budget_stops_a_runaway_program(self):
        os.environ["TACIT_PTC_CALLS"] = "3"
        text, log = self.prog("[read_file(path='a.py') for _ in range(9)]")
        self.assertIn("more than 3 tool calls", text)
        self.assertEqual(len(log), 3, "the calls that did run are still logged")

    def test_the_iteration_bound_refuses_before_it_walks(self):
        text, _ = self.prog("sum(1 for _ in range(1000000))")
        self.assertIn("capped at", text)

    def test_exponentiation_is_not_in_the_language_at_all(self):
        # The one operator that turns a constant into a denial of service is absent
        # from the grammar rather than bounded at run time, so it is refused before
        # anything runs and the refusal names the operator.
        self.assertIn("outside the program language", self.prog("2 ** 99999999")[0])
        self.assertIn("outside the program language", self.prog("2 ** 8")[0])

    def test_an_unbounded_loop_hits_the_step_budget(self):
        os.environ["TACIT_PTC_STEPS"] = "500"
        text, _ = self.prog("len([[x for x in range(40)] for _ in range(40)])")
        self.assertIn("ran out of steps", text)

    def test_a_deadline_stops_a_slow_program_and_keeps_its_log(self):
        # The clock is the module's own named callable, so the deadline can be
        # crossed deliberately: the first call lands inside the budget, the second
        # finds it gone, and the program returns the log of what actually ran.
        ticks = iter([0.0, 0.0, 0.0, 10.0, 10.0])
        orig = ptc._clock
        ptc._clock = lambda: next(ticks)
        self.addCleanup(setattr, ptc, "_clock", orig)

        class Work:
            deadline = 5.0
        text, log = self.prog('[read_file(path="a.py"), read_file(path="b.py")]',
                              dict(self.ctx, work=Work()))
        self.assertIn("wall budget", text)
        self.assertEqual(len(log), 1, "the call that had run is still reported")
        self.assertEqual(log[0]["name"], "read_file")

    def test_a_syntax_error_is_reported_as_one(self):
        self.assertIn("syntax error", self.prog("x = (")[0])

    def test_an_empty_program_says_so(self):
        self.assertIn("empty", self.prog("   ")[0])

    def test_an_unknown_name_names_itself(self):
        self.assertIn("unknown name 'nope'", self.prog("nope + 1")[0])


class TestThroughTheLoop(Isolated):
    def test_call_tool_routes_it_and_clips_the_answer(self):
        out = {}
        list(agent.call_tool("run_program",
                             {"program": 'read_file(path="a.py")'},
                             self.ctx, out, {"id": "c1"}))
        self.assertIn("alpha head", out["result"])

    def test_a_bad_program_is_an_error_the_loop_can_mark(self):
        out = {}
        list(agent.call_tool("run_program", {"program": "import os"}, self.ctx, out, {"id": "c2"}))
        self.assertTrue(out["result"].startswith("ERROR"), out["result"])

    def test_the_tool_is_refused_when_the_switch_is_off(self):
        os.environ["TACIT_PTC"] = "0"
        out = {}
        list(agent.call_tool("run_program", {"program": "1 + 1"}, self.ctx, out, {"id": "c3"}))
        self.assertIn("ERROR", out["result"])


if __name__ == "__main__":
    unittest.main()
