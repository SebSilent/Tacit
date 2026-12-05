"""`ask`: a question is an action the loop can see, not a hope.

The observed failure was in the reasoning: the agent wondered what the person
meant, reasoned its way to a private conclusion, and acted on it. The person only
caught the doubt by reading the thinking stream. A directive alone is a soft lever
on private reasoning, so asking became a tool call - and the call ENDS the turn, so
the answer arrives as the next message and the work continues from what the person
actually said.

What these pin:

  * calling `ask` ends the turn after one model call, and the other calls in that
    same step are NOT executed - doing work and then asking about it is the
    behaviour this exists to stop;
  * the call is stored like any tool, so the next turn replays the question and its
    result and the model knows it asked;
  * a sub-agent is not offered it: its output goes to its parent, and a question
    asked from down there would end a turn nobody is watching;
  * an empty question is not a turn end;
  * the low-latitude directives name the tool, and level 7 still adds no text.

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

from backend import agent, config  # noqa: E402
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


def _ask_step(question="Which drive should I use?", options=("C:", "D:"), extra=()):
    calls = [{"id": "a1", "name": "ask",
              "arguments": json.dumps({"question": question, "options": list(options)})}]
    calls += list(extra)
    return [{"type": "tool_calls", "calls": calls},
            {"type": "usage", "usage": {"input": 10, "output": 5}},
            {"type": "done", "model": {"ref": "p/m"}}]


def _answer(text="Done."):
    return [{"type": "text", "delta": text},
            {"type": "usage", "usage": {"input": 10, "output": 5}},
            {"type": "done", "model": {"ref": "p/m"}}]


class TheToolExists(Isolated):
    def test_it_is_offered_to_the_person_s_turn(self):
        names = [t["function"]["name"] for t in agent.tools_for()]
        self.assertIn("ask", names)

    def test_a_sub_agent_is_not_offered_a_line_to_the_person(self):
        names = [t["function"]["name"] for t in agent.tools_for(depth=1)]
        self.assertNotIn("ask", names)

    def test_the_schema_takes_a_question_and_options(self):
        row = next(t for t in agent.TOOLS if t["function"]["name"] == "ask")
        params = row["function"]["parameters"]
        self.assertEqual(params["required"], ["question"])
        self.assertEqual(params["properties"]["options"]["type"], "array")
        self.assertIn("ENDS the turn", row["function"]["description"])


class CallingItEndsTheTurn(Isolated):
    def _drive(self, steps, depth=0):
        fake = _FakeEngine(steps)
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        ran = []

        def fake_call(name, args, ctx, out, call=None):
            ran.append(name)
            out["result"] = "file contents"
            return iter(())

        orig_call = agent.call_tool
        agent.call_tool = fake_call
        self.addCleanup(setattr, agent, "call_tool", orig_call)
        trace = []
        events = list(agent.run_turn([{"role": "system", "content": "s"},
                                      {"role": "user", "content": "go"}],
                                     project=None, ref="p/m", max_steps=4,
                                     trace=trace, depth=depth))
        return events, fake, trace, ran

    def test_one_model_call_and_then_done(self):
        events, fake, trace, ran = self._drive([_ask_step(), _answer()])
        self.assertEqual(len(fake.prompts), 1, "the turn must not continue past a question")
        self.assertEqual([e.get("type") for e in events][-1], "done")
        self.assertEqual(ran, [], "nothing executes in a step that asks")

    def test_the_other_calls_in_that_step_are_not_run(self):
        extra = [{"id": "r1", "name": "read_file", "arguments": json.dumps({"path": "x"})}]
        events, fake, trace, ran = self._drive([_ask_step(extra=extra), _answer()])
        self.assertEqual(ran, [])
        self.assertEqual(len(fake.prompts), 1)

    def test_the_question_and_options_reach_the_interface(self):
        events, _fake, _trace, _ran = self._drive(
            [_ask_step("Which drive?", ("C:", "D:", "  ", "E:")), _answer()])
        start = next(e for e in events if e.get("type") == "tool_start" and e.get("name") == "ask")
        self.assertEqual(start["args"]["question"], "Which drive?")
        self.assertEqual(start["args"]["options"], ["C:", "D:", "E:"])

    def test_options_are_capped(self):
        events, _f, _t, _r = self._drive(
            [_ask_step(options=tuple(f"o{n}" for n in range(12))), _answer()])
        start = next(e for e in events if e.get("type") == "tool_start")
        self.assertEqual(len(start["args"]["options"]), 6)

    def test_the_call_is_stored_so_the_next_turn_replays_it(self):
        _events, _fake, trace, _ran = self._drive([_ask_step(), _answer()])
        step = trace[-1]
        self.assertEqual(step["tools"][0]["name"], "ask")
        self.assertEqual(step["tools"][0]["args"]["question"], "Which drive should I use?")
        rows = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": step.get("text") or "",
                 "tools": step["tools"]}]
        msgs = agent.transcript_messages(rows, reasoning=False)
        self.assertTrue(any(m.get("tool_calls") for m in msgs))
        self.assertTrue(any(m.get("role") == "tool" for m in msgs))

    def test_an_empty_question_is_not_a_turn_end(self):
        events, fake, trace, ran = self._drive([_ask_step(question="   "), _answer()])
        self.assertGreater(len(fake.prompts), 1, "an empty ask must not end the turn")

    def test_a_sub_agent_call_does_not_end_the_parent_s_turn(self):
        # depth>0 is not offered the tool; if one arrives anyway it must not strand
        # a turn nobody is watching.
        events, fake, trace, ran = self._drive([_ask_step(), _answer()], depth=1)
        self.assertGreater(len(fake.prompts), 1)


class ThePromptNamesIt(Isolated):
    def test_low_latitude_directs_uncertainty_to_the_tool(self):
        for n in (0, 2, 3, 4, 5, 6):
            self.assertIn("ask", prompts.autonomy_directive(n).lower(), n)

    def test_seven_still_adds_nothing(self):
        config.set_autonomy_level(7)
        self.assertEqual(prompts.autonomy_directive(), "")

    def test_the_tool_description_carries_the_rule_at_every_level(self):
        row = next(t for t in agent.TOOLS if t["function"]["name"] == "ask")
        d = row["function"]["description"].lower()
        self.assertIn("ends the turn", d)
        self.assertIn("private", d)


class TheQuestionIsReadable(unittest.TestCase):
    def setUp(self):
        self.js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
        self.css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

    def test_both_renderers_draw_a_question_card(self):
        self.assertIn("function paintAsk(card, args)", self.js)
        self.assertEqual(self.js.count("paintAsk(card, m.args)"), 1)
        self.assertEqual(self.js.count("paintAsk(card, t.args)"), 1)

    def test_an_option_sends_the_answer(self):
        self.assertIn("if (!live()) return;", self.js)
        self.assertIn("send(String(o));", self.js)

    def test_only_the_newest_question_is_live(self):
        self.assertIn("function markAskActive()", self.js)
        self.assertIn("if (last && !streaming) last.classList.add('ask-live');", self.js)
        self.assertIn(".ask-live .ask-opt", self.css)

    def test_the_options_go_live_only_after_the_turn_is_released(self):
        # The bug: markAskActive ran before `streaming = null`, so `ask-live` was
        # never applied and every option was inert - the card looked clickable and
        # did nothing, and the person had to type the answer by hand.
        i = self.js.index("function endStream()")
        body = self.js[i:i + 2600]
        self.assertLess(body.index("streaming = null;"), body.index("markAskActive();"),
                        "the question must go live after the turn is released, not before")

    def test_picking_an_option_sends_it(self):
        self.assertIn("card.classList.remove('ask-live');\n      send(String(o));", self.js)

    def test_there_is_always_one_more_option_than_the_model_offered(self):
        self.assertIn("other.textContent = 'Something else…';", self.js)
        self.assertIn("box.appendChild(other);", self.js)
        self.assertNotIn("if (!opts.length) box.remove();", self.js)

    def test_something_else_points_at_the_composer(self):
        self.assertIn("function hintComposer()", self.js)
        self.assertIn("inputEl.focus({ preventScroll: true });", self.js)
        self.assertIn("box.classList.add('ask-hint');", self.js)
        self.assertIn(".composer.ask-hint", self.css)
        self.assertIn("@keyframes ask-hint-flicker", self.css)

    def test_finishing_an_ask_card_does_not_assume_a_result_body(self):
        # Caught in a browser against the real server: tool_end for the ask call
        # reached finishToolCard, which wrote into `.tool-body pre` - a node a
        # question card does not have - and threw on every ask.
        self.assertIn("const pre = card.querySelector('.tool-body pre');\n  if (!pre) return;", self.js)

    def test_an_option_cannot_answer_a_turn_in_flight(self):
        self.assertIn("card.classList.contains('ask-live') && !streaming", self.js)

    def test_the_card_reads_as_a_question(self):
        self.assertIn("a question for you", self.js)
        self.assertIn("Pick one, or type your own answer below.", self.js)
        self.assertIn(".ask-q", self.css)


if __name__ == "__main__":
    unittest.main()
