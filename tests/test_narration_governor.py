"""The wire copy is bounded and neutralised. The transcript is neither.

A thinking model imitates what it is shown, and two measured failures came from
that: a step that disclaims the replay ("there is no previous thinking to
reproduce") teaches the next step to disclaim it too, and a step that monologues
for five thousand characters teaches the next step to monologue. Both are real,
and both are properties of the REQUEST, not of the conversation.

So the split this suite pins is the one Hermes uses and Anthropic's API enforces:
the canonical transcript keeps the model's own words, and only the copy a request
is built from is transformed.

  * the record is verbatim - repetitive planning prose ("Let me read… Let me
    check…") is ordinary reasoning, not a fault, and is stored and replayed whole;
  * an intermediate step's prose and reasoning are capped and attractor-neutralised
    on the wire, so the next step cannot imitate either;
  * the final answer is never capped, on the wire or in the record;
  * the loop's own prose guard is the one-time narrating directive, and the loop
    guard with teeth is at the action layer (an identical call repeated), not here.

The style gate that used to live here - counting "Let me" openers per turn and
replacing them with "(reasoning elided)" - is gone. It rewrote the stored
transcript on a heuristic, which shredded long legitimate work and left the
person reading a paraphrase of their own session.

No test here reaches a network or a real model.
"""

import inspect
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config, guidance  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

REAL = ("The user asked for the fix in the parser. The failing branch is the "
        "one that assumes `args` is always a dict; when the call was severed "
        "mid-arguments it is a string, so the guard has to come first.")
LONG = "word " * 1000          # 5000 characters of prose
SPAM = ("There is no previous thinking to reproduce. This is the start of our "
        "conversation and the user hasn't actually asked anything yet.")
PLANNING = ("Let me read a. Let me read b. Let me read c. "
            "Let me read d. Let me read e. Let me read f.")


class Isolated(unittest.TestCase):
    """Points every storage path at a temporary home, so an operator's prefs
    cannot decide whether these pass (same reason as test_reason_replay)."""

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


class TestNoStylePolicing(unittest.TestCase):
    """Planning language is not a loop signal, and nothing may rewrite it."""

    def test_repetitive_planning_prose_passes_through_whole(self):
        self.assertEqual(agent.clean_reason(PLANNING), PLANNING)

    def test_real_reasoning_passes_through_untouched(self):
        self.assertEqual(agent.clean_reason(REAL), REAL)

    def test_the_style_gate_is_gone(self):
        self.assertFalse(hasattr(agent, "_dedup_scaffold"))
        self.assertFalse(hasattr(agent, "SCAFFOLD_REPEAT_MAX"))
        self.assertFalse(hasattr(agent, "_SCAFFOLD"))
        params = inspect.signature(agent.clean_reason).parameters
        self.assertNotIn("scaffold_seen", params,
                         "a per-turn style counter is how a long turn got shredded")

    def test_a_long_chain_of_planning_is_not_elided_anywhere(self):
        text = " ".join(f"Let me look at item {n}." for n in range(40))
        self.assertEqual(agent.clean_reason(text), text)
        self.assertNotIn(agent.REASON_ELIDED, agent.clean_reason(text))


class TestStepCap(unittest.TestCase):
    """The bound on what an intermediate step replays."""

    def test_long_text_is_capped_with_a_marker(self):
        out = agent._cap_step_text(LONG, 1500)
        self.assertLessEqual(len(out), 1500 + len(" […]"))
        self.assertTrue(out.endswith("…]"))

    def test_short_text_is_untouched(self):
        self.assertEqual(agent._cap_step_text("short", 1500), "short")

    def test_zero_disables_the_cap(self):
        self.assertEqual(agent._cap_step_text(LONG, 0), LONG)

    def test_a_non_empty_reason_stays_non_empty(self):
        # DeepSeek 400s on a tools request whose assistant turn omits reasoning.
        self.assertTrue(agent._cap_step_text("abc", 1))


class TestMsgTokensCountsWireReasoning(unittest.TestCase):
    def test_reasoning_content_is_counted(self):
        plain = {"role": "assistant", "content": "hi"}
        reasoned = {"role": "assistant", "content": "hi",
                    "reasoning_content": "y" * 4000}
        self.assertGreater(agent._msg_tokens(reasoned), agent._msg_tokens(plain))


class _FakeEngine:
    """A scripted stream that records the request each step was sent."""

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


def _call_step(text, reason=""):
    evs = []
    if reason:
        evs.append({"type": "reason", "delta": reason})
    evs += [{"type": "text", "delta": text},
            {"type": "tool_calls", "calls": [
                {"id": "c1", "name": "read_file",
                 "arguments": json.dumps({"path": "x"})}]},
            {"type": "usage", "usage": {"input": 100, "output": 5}},
            {"type": "done", "model": {"ref": "p/m"}}]
    return evs


def _answer_step(text):
    return [{"type": "text", "delta": text},
            {"type": "usage", "usage": {"input": 100, "output": 5}},
            {"type": "done", "model": {"ref": "p/m"}}]


def _assistant_rows(prompt):
    return [m for m in prompt if m.get("role") == "assistant"]


class TestTheLoop(Isolated):
    """End to end: the record keeps the words, the request gets the bounded copy."""

    def _drive(self, steps, max_steps=4):
        fake = _FakeEngine(steps)
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)

        def fake_call(name, args, ctx, out, call=None):
            out["result"] = "file contents"
            return iter(())

        orig_call = agent.call_tool
        agent.call_tool = fake_call
        self.addCleanup(setattr, agent, "call_tool", orig_call)
        trace = []
        msgs = [{"role": "system", "content": "s"},
                {"role": "user", "content": "do the thing"}]
        list(agent.run_turn(msgs, project=None, ref="p/m",
                            max_steps=max_steps, trace=trace))
        return trace, fake

    def test_an_intermediate_monologue_is_stored_whole(self):
        trace, _ = self._drive([_call_step(LONG), _answer_step("Done.")])
        self.assertEqual(trace[0]["text"], LONG.strip(),
                         "the record is the conversation; it is not paraphrased")

    def test_the_next_request_carries_the_bounded_copy(self):
        _trace, fake = self._drive([_call_step(LONG), _answer_step("Done.")])
        row = _assistant_rows(fake.prompts[1])[0]
        self.assertLessEqual(len(row["content"]),
                             agent.STEP_NARRATION_CAP + len(" […]"))
        self.assertTrue(row["content"].endswith("…]"),
                        "the next step imitates a bounded step, not the monologue")

    def test_the_final_answer_is_not_capped(self):
        trace, _ = self._drive([_answer_step(LONG)])
        self.assertEqual(trace[0]["text"], LONG.strip(),
                         "the deliverable is the answer; it is never trimmed")
        self.assertGreater(len(trace[0]["text"]), agent.STEP_NARRATION_CAP)

    def test_the_final_answer_reaches_the_next_turn_whole(self):
        # A final answer is not re-sent inside its own turn - there is no next call.
        # The place it must survive untrimmed is the following turn's request.
        trace, _ = self._drive([_call_step("ok"), _answer_step(LONG)])
        rows = [{"role": "user", "content": "do the thing"}]
        rows += [{"role": "assistant", "content": s.get("text") or "",
                  "reason": s.get("reason") or ""} for s in trace]
        msgs = agent.transcript_messages(rows, reasoning=True)
        self.assertEqual(msgs[-1]["content"], LONG.strip())

    def test_the_narrating_directive_fires_once_per_turn(self):
        _trace, fake = self._drive([_call_step(LONG), _call_step(LONG),
                                    _answer_step("Done.")])
        block = guidance.narrating()
        hits = [i for i, p in enumerate(fake.prompts)
                if any(m.get("content") == block for m in p)]
        self.assertEqual(hits, [1],
                         "the step after the first over-narration is told once, "
                         "and not again")

    def test_repetitive_reasoning_is_stored_and_replayed_verbatim(self):
        trace, fake = self._drive([_call_step("ok", reason=PLANNING),
                                   _answer_step("Done.")])
        self.assertEqual(trace[0]["reason"], PLANNING)
        row = _assistant_rows(fake.prompts[1])[0]
        self.assertEqual(row.get("reasoning_content"), PLANNING)
        self.assertNotIn(agent.REASON_ELIDED, json.dumps(fake.prompts[1]))

    def test_attractor_reasoning_is_stored_verbatim_and_neutralised_on_the_wire(self):
        # The one rewrite that earns its place: a disclaimer about the replay is
        # the example the next step imitates. The person still reads what the model
        # actually said; only the request is neutralised.
        trace, fake = self._drive([_call_step("ok", reason=SPAM),
                                   _answer_step("Done.")])
        self.assertEqual(trace[0]["reason"], SPAM)
        row = _assistant_rows(fake.prompts[1])[0]
        self.assertEqual(row.get("reasoning_content"), agent.REASON_ELIDED)
        self.assertNotIn(agent.REASON_ATTRACTOR,
                         json.dumps(fake.prompts[1]).lower())


class TestReplayFromTheRecord(unittest.TestCase):
    """A new turn rebuilds its request from stored rows: bound there, not in storage."""

    def test_an_intermediate_row_is_capped_on_replay(self):
        rows = [{"role": "assistant", "content": LONG, "reason": LONG,
                 "tools": [{"id": "c1", "name": "read_file", "args": {"path": "x"},
                            "result": "body"}]}]
        msgs = agent.transcript_messages(rows, reasoning=True)
        self.assertLessEqual(len(msgs[0]["content"]),
                             agent.STEP_NARRATION_CAP + len(" […]"))
        self.assertLessEqual(len(msgs[0]["reasoning_content"]),
                             agent.STEP_REASON_CAP + len(" […]"))

    def test_a_final_answer_row_is_not_capped(self):
        # Stored as the loop stores it: stripped, whole, no calls.
        rows = [{"role": "assistant", "content": LONG.strip(), "reason": LONG.strip()}]
        msgs = agent.transcript_messages(rows, reasoning=True)
        self.assertEqual(msgs[0]["content"], LONG.strip())
        self.assertEqual(msgs[0]["reasoning_content"], LONG.strip())

    def test_the_stored_rows_are_never_mutated(self):
        rows = [{"role": "assistant", "content": LONG, "reason": SPAM,
                 "tools": [{"id": "c1", "name": "read_file", "args": {},
                            "result": "body"}]}]
        before = json.dumps(rows, sort_keys=True)
        agent.transcript_messages(rows, reasoning=True)
        self.assertEqual(json.dumps(rows, sort_keys=True), before,
                         "building a request must not edit the session")

    def test_attractor_text_is_neutralised_on_replay(self):
        rows = [{"role": "assistant", "content": "x", "reason": SPAM,
                 "tools": [{"id": "c1", "name": "read_file", "args": {},
                            "result": "body"}]}]
        msgs = agent.transcript_messages(rows, reasoning=True)
        self.assertEqual(msgs[0]["reasoning_content"], agent.REASON_ELIDED)
        self.assertEqual(rows[0]["reason"], SPAM)


if __name__ == "__main__":
    unittest.main()
