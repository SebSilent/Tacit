"""The provider's own input ceiling, and the two resolution bugs behind it.

A turn died with `HTTP 400: Range of input length should be [1, 983616]`. The
provider had named the exact ceiling - its tokenizer's, after its own output
reserve - and the loop threw it away and ended the turn, so a session that had
grown past the real limit could not be continued at all.

Three things are pinned here:

  * `input_cap` reads the ceiling out of a refusal, and only out of a 400 that is
    about length;
  * a turn that meets one folds to fit it and retries the step once, and a turn that
    meets no such error still runs all its steps (the wrap that added the retry also
    left a stray `return` that would have ended every turn after one step);
  * a provider id resolves across separators as well as case, and a freshly resolved
    window beats the stale memo a session cached earlier.

No test here reaches a network or a real model.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import agent, config, model_catalog, session_runtime  # noqa: E402
from backend.ai import engine  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

REFUSAL = ('HTTP 400: {"error":{"code":"invalid_parameter_error","message":'
           '"Range of input length should be [1, 983616]","type":"invalid_request_error"}}')


class ReadingTheCeiling(unittest.TestCase):
    def test_the_range_wording(self):
        self.assertEqual(agent.input_cap(engine.EngineError(REFUSAL, 400, REFUSAL)), 983616)

    def test_other_common_wordings(self):
        for text, want in (
            ("HTTP 400: maximum context length is 131072 tokens", 131072),
            ("HTTP 400: prompt is too long: 200000 tokens > 131072 maximum", 131072),
            ("HTTP 400: context window is 262144", 262144),
        ):
            self.assertEqual(agent.input_cap(engine.EngineError(text, 400, text)), want, text)

    def test_a_non_400_is_not_a_ceiling(self):
        self.assertEqual(agent.input_cap(engine.EngineError(REFUSAL, 500, REFUSAL)), 0)

    def test_an_unrelated_400_is_not_a_ceiling(self):
        text = "HTTP 400: invalid api key"
        self.assertEqual(agent.input_cap(engine.EngineError(text, 400, text)), 0)

    def test_a_400_with_no_number_is_not_a_ceiling(self):
        text = "HTTP 400: input length is invalid"
        self.assertEqual(agent.input_cap(engine.EngineError(text, 400, text)), 0)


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
            t = home / Path(self._orig[k]).name
            setattr(config, k, t)
            if k.endswith("_DIR"):
                t.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._restore)
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)


class _Engine:
    def __init__(self, refuse_first=0, steps=1):
        self.refuse_first = refuse_first
        self.steps = steps
        self.calls = 0
        self.prompts = []

    def __call__(self, messages, **kw):
        self.calls += 1
        self.prompts.append([dict(m) for m in messages])
        if self.calls <= self.refuse_first:
            raise engine.EngineError(REFUSAL, 400, REFUSAL)
        if self.calls < self.steps:
            return iter([{"type": "tool_calls", "calls": [
                {"id": f"c{self.calls}", "name": "read_file",
                 "arguments": '{"path": "x"}'}]},
                {"type": "usage", "usage": {"input": 10, "output": 5}},
                {"type": "done", "model": {"ref": "p/m"}}])
        return iter([{"type": "text", "delta": "ok"},
                     {"type": "usage", "usage": {"input": 10, "output": 5}},
                     {"type": "done", "model": {"ref": "p/m"}}])


def _long_transcript(rows=40):
    msgs = [{"role": "system", "content": "standing"},
            {"role": "user", "content": "do the thing"}]
    for n in range(rows):
        msgs.append({"role": "assistant" if n % 2 else "user",
                     "content": ("filler %d " % n) * 400})
    return msgs


class TheTurnRecovers(Isolated):
    def _run(self, fake, msgs=None):
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        oc = agent.call_tool
        agent.call_tool = lambda *a, **k: iter(())
        self.addCleanup(setattr, agent, "call_tool", oc)
        return list(agent.run_turn(msgs if msgs is not None else _long_transcript(),
                                   project=None, ref="p/m", max_steps=4))

    def test_a_named_ceiling_folds_and_retries(self):
        fake = _Engine(refuse_first=1)
        events = self._run(fake)
        self.assertEqual(fake.calls, 2, "the step must be retried, not abandoned")
        self.assertTrue(any(e.get("type") == "done" and e.get("status") == "completed"
                            for e in events), [e.get("type") for e in events])
        self.assertTrue(any("refused the input length" in str(e.get("message", ""))
                            for e in events))
        self.assertLess(len(fake.prompts[1]), len(fake.prompts[0]),
                        "the retry must send a folded transcript")

    def test_it_retries_only_once(self):
        fake = _Engine(refuse_first=99)
        events = self._run(fake)
        self.assertEqual(fake.calls, 2)
        self.assertTrue(any(e.get("status") == "infrastructure_failed" for e in events))

    def test_a_turn_with_no_refusal_still_runs_every_step(self):
        # The wrap that added the retry left a stray `return` that ended every turn
        # after one step. A multi-step turn is the guard.
        fake = _Engine(refuse_first=0, steps=3)
        events = self._run(fake)
        self.assertEqual(fake.calls, 3)
        self.assertTrue(any(e.get("status") == "completed" for e in events))


class TheWindowResolves(Isolated):
    def setUp(self):
        super().setUp()
        self._mf = config.MODELS_FILE
        self.addCleanup(setattr, config, "MODELS_FILE", self._mf)
        config.MODELS_FILE = Path(self._tmp.name) / "models.json"
        import json
        config.MODELS_FILE.write_text(json.dumps({
            "default": "alibaba_coding_plan/qwen3.8-flash",
            "providers": {"alibaba_coding_plan": {
                "baseUrl": "https://example.invalid/v1", "apiKey": "",
                "models": [{"id": "qwen3.8-flash", "name": "qwen3.8-flash",
                            "reasoning": False, "contextWindow": 0, "maxTokens": 0}]}},
        }), encoding="utf-8")

    def test_an_underscore_provider_meets_the_hyphen_catalog(self):
        self.assertTrue(model_catalog.find("alibaba_coding_plan", "qwen3.8-flash"))
        m = config.resolve_model("alibaba_coding_plan/qwen3.8-flash") or {}
        self.assertGreater(m.get("contextWindow") or 0, 0)

    def test_a_resolved_window_beats_the_cached_memo(self):
        rec = {"model": "alibaba_coding_plan/qwen3.8-flash",
               "usage": {"context": {"window": 262144, "tokens": 75000}}}
        self.assertGreater(session_runtime._context_window(rec), 262144)

    def test_the_cache_is_still_used_when_nothing_resolves(self):
        rec = {"model": "novendor/nomodel",
               "usage": {"context": {"window": 262144}}}
        self.assertEqual(session_runtime._context_window(rec), 262144)


if __name__ == "__main__":
    unittest.main()
