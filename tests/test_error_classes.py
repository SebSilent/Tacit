"""Provider failures: what they are called, and what the harness does about it.

A 429 covers a rate limit and an empty credit balance, and the two want opposite
answers - wait and resend, or stop and say so. These tests pin the classifier, the
retry ladder's use of it, the line the interface shows, and the one case where
resending a round is safe: a stream that died before it executed anything.
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config  # noqa: E402
from backend.ai import engine, errors  # noqa: E402
from tests.test_claims import Isolated, ScriptedEngine, _text_step  # noqa: E402


class TestClassify(unittest.TestCase):
    def test_billing_wearing_a_rate_limit_number(self):
        v = errors.classify(429, "You exceeded your current quota, check your billing")
        self.assertEqual(v["kind"], errors.BILLING)
        self.assertFalse(v["retryable"])

    def test_a_plain_rate_limit_is_retried(self):
        v = errors.classify(429, "Rate limit reached for gpt-5 in organization")
        self.assertEqual(v["kind"], errors.RATE_LIMIT)
        self.assertTrue(v["retryable"])

    def test_context_length_is_a_fold_not_a_resend(self):
        v = errors.classify(400, "This model's maximum context length is 8192 tokens")
        self.assertEqual(v["kind"], errors.CONTEXT_LENGTH)
        self.assertFalse(v["retryable"])

    def test_auth_and_payment(self):
        self.assertEqual(errors.classify(401, "Incorrect API key provided")["kind"], errors.AUTH)
        self.assertEqual(errors.classify(402, "")["kind"], errors.BILLING)
        self.assertFalse(errors.classify(401, "Invalid api key")["retryable"])

    def test_server_status_split(self):
        # A 500 with no other information fails identically when resent; the
        # gateway class does not.
        self.assertEqual(errors.classify(500, "Internal Server Error")["kind"], errors.SERVER)
        self.assertFalse(errors.classify(500, "Internal Server Error")["retryable"])
        self.assertTrue(errors.classify(502, "Bad gateway")["retryable"])
        self.assertTrue(errors.classify(504, "Gateway Timeout")["retryable"])

    def test_network(self):
        v = errors.classify(0, "", "connection error: [Errno 111] Connection refused")
        self.assertEqual(v["kind"], errors.NETWORK)
        self.assertTrue(v["retryable"])

    def test_payload(self):
        self.assertEqual(errors.classify(400, "unknown model `q3:8`")["kind"], errors.PAYLOAD)
        self.assertFalse(errors.classify(400, "unknown model")["retryable"])

    def test_an_unrecognised_failure_stays_unknown(self):
        v = errors.classify(418, "I am a teapot")
        self.assertEqual(v["kind"], errors.UNKNOWN)
        self.assertFalse(v["retryable"])
        self.assertIn("could not classify", errors.describe(v, "HTTP 418: I am a teapot"))

    def test_describe_leads_with_the_category(self):
        line = errors.describe(errors.classify(429, "quota exceeded"), "HTTP 429: quota exceeded")
        self.assertTrue(line.startswith("billing:"), line)


class TestEngineErrorCarriesIt(unittest.TestCase):
    def test_the_verdict_rides_the_error(self):
        e = engine.EngineError("HTTP 429: insufficient quota", 429, "insufficient quota")
        self.assertEqual(e.kind, errors.BILLING)
        self.assertFalse(e.retryable)
        self.assertIn("billing:", e.describe())

    def test_the_ladder_asks_the_verdict(self):
        self.assertFalse(engine._retryable(engine.EngineError("HTTP 429: spend limit", 429, "")))
        self.assertTrue(engine._retryable(engine.EngineError("HTTP 429: slow down", 429, "")))

    def test_an_error_without_a_verdict_keeps_the_old_rule(self):
        class Legacy(Exception):
            status = 503
            text = ""
        self.assertTrue(engine._retryable(Legacy()))
        legacy0 = type("L0", (Exception,), {"status": 0, "text": "connection error: x"})()
        self.assertTrue(engine._retryable(legacy0))
        legacy400 = type("L4", (Exception,), {"status": 400, "text": "nope"})()
        self.assertFalse(engine._retryable(legacy400))


class TestTheLadderHonoursTheVerdict(Isolated):
    """The retry loop counted in requests made, not in statuses believed."""

    def _serve(self, status, body):
        self.calls = []
        # A provider has to exist before the transport is reached, or the failure
        # under test is the configuration's rather than the provider's.
        config.save_registry({"default": "p/m", "providers": {
            "p": {"provider": "openai", "baseUrl": "http://provider.test/v1",
                  "apiKey": "k", "models": [{"id": "m"}]}}})

        class Resp:
            status_code = status
            text = body

            def raise_for_status(self_inner):
                # httpx builds the message from the request, so a real one is
                # handed over; None makes the exception itself raise.
                raise engine.httpx.HTTPStatusError(
                    "boom", request=engine.httpx.Request("POST", "http://provider.test/x"),
                    response=self_inner)

        class Client:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, url, headers=None, json=None):
                self.outer.calls.append(url)
                if len(self.outer.calls) > 8:
                    raise AssertionError("the fake provider was hammered")
                return Resp()

        Client.outer = self
        orig = engine.httpx.Client
        engine.httpx.Client = Client
        self.addCleanup(setattr, engine.httpx, "Client", orig)
        # A model the resolver accepts, so the failure is the provider's and not
        # the configuration's.
        reg = config.registry()
        return Resp

    def test_a_billing_refusal_is_sent_once(self):
        self._serve(429, "You exceeded your current quota")
        with self.assertRaises(engine.EngineError) as cm:
            engine.chat([{"role": "user", "content": "hi"}], ref="p/m")
        self.assertEqual(cm.exception.kind, errors.BILLING)
        self.assertEqual(len(self.calls), 1, "a refusal a resend cannot fix")

    def test_a_rate_limit_is_retried(self):
        self._serve(429, "Rate limit reached, slow down")
        with self.assertRaises(engine.EngineError) as cm:
            engine.chat([{"role": "user", "content": "hi"}], ref="p/m")
        self.assertEqual(cm.exception.kind, errors.RATE_LIMIT)
        self.assertGreater(len(self.calls), 1, "a rate limit is worth waiting out")
        self.assertLessEqual(len(self.calls), engine.RETRY_ATTEMPTS)


class TestErrorReachesTheInterface(Isolated):
    def _drive(self, exc):
        def boom(messages, **kw):
            def gen():
                if False:
                    yield {}
                raise exc
            return gen()
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = boom
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        return list(agent.run_turn(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}],
            project=None, ref="p/m", max_steps=2))

    def test_the_error_event_names_the_category(self):
        events = self._drive(engine.EngineError("HTTP 429: insufficient quota", 429, ""))
        err = next(e for e in events if e["type"] == "error")
        self.assertEqual(err["kind"], "billing")
        self.assertIn("billing:", err["message"])
        self.assertNotIn("429: You exceeded", err["message"],
                         "the raw body is not the person's sentence")

    def test_an_unclassifiable_failure_stays_generic(self):
        events = self._drive(engine.EngineError("HTTP 451: unavailable", 451, ""))
        err = next(e for e in events if e["type"] == "error")
        self.assertEqual(err["kind"], "unknown")
        self.assertIn("could not classify", err["message"])

    def test_the_turn_ends_infrastructure_failed(self):
        events = self._drive(engine.EngineError("HTTP 401: bad key", 401, ""))
        self.assertEqual(events[-1]["status"], "infrastructure_failed")


class TestStreamRecovery(Isolated):
    """A round that died mid-delivery, having executed nothing, is resent."""

    def _drive(self, drops):
        state = {"calls": 0}

        def stream(messages, **kw):
            state["calls"] += 1
            n = state["calls"]

            def gen():
                # Each attempt says which attempt it was, so a test can tell the
                # discarded round from the one that replaced it.
                yield {"type": "text", "delta": f"attempt{n} "}
                if n <= drops:
                    raise engine.EngineError("connection error: reset by peer", 0, "")
                yield {"type": "text", "delta": "finished"}
                yield {"type": "done", "model": {"ref": "p/m"}}
            return gen()

        orig = agent.engine.stream_chat
        agent.engine.stream_chat = stream
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        self.trace = []
        events = list(agent.run_turn(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}],
            project=None, ref="p/m", max_steps=4, trace=self.trace))
        return events, state

    def test_a_dropped_round_is_resent_and_the_turn_completes(self):
        events, state = self._drive(drops=1)
        self.assertEqual(state["calls"], 2, "one resend")
        self.assertEqual(events[-1]["status"], "completed")
        body = "".join(e.get("delta", "") for e in events if e["type"] == "text")
        self.assertIn("attempt2 finished", body)

    def test_the_half_round_is_taken_back_from_the_card(self):
        # The words were streamed before the drop, so they are said once and then
        # withdrawn: the card and the transcript must not keep a round the harness
        # threw away, or the retry splices two attempts into one answer.
        events, _ = self._drive(drops=1)
        resets = [e for e in events if e["type"] == "text_reset"]
        self.assertEqual(len(resets), 1)
        self.assertGreater(resets[0]["chars"], 0)
        kinds = [e["type"] for e in events]
        self.assertLess(kinds.index("text_reset"), kinds.index("done"))
        self.assertEqual(events[-1]["status"], "completed")
        recorded = "".join(step.get("text", "") for step in self.trace)
        self.assertNotIn("attempt1", recorded,
                         "the discarded round must not reach the transcript")
        self.assertIn("attempt2 finished", recorded)
        # And the screen saw the first attempt only until it was withdrawn.
        onscreen = "".join(e.get("delta", "") for e in events if e["type"] == "text")
        self.assertIn("attempt1", onscreen)

    def test_a_notify_says_what_happened(self):
        events, _ = self._drive(drops=1)
        notes = [e for e in events if e["type"] == "notify" and "resending" in e.get("message", "")]
        self.assertTrue(notes)
        self.assertIn("executed nothing", notes[0]["message"])

    def test_the_resends_are_bounded(self):
        events, state = self._drive(drops=99)
        self.assertEqual(state["calls"], agent.MAX_STREAM_RESUMES + 1,
                         "the first attempt plus the bound")
        self.assertEqual(events[-1]["status"], "infrastructure_failed")

    def test_a_failure_a_resend_cannot_fix_is_not_retried(self):
        state = {"calls": 0}

        def stream(messages, **kw):
            state["calls"] += 1

            def gen():
                yield {"type": "text", "delta": "half"}
                raise engine.EngineError("HTTP 429: insufficient quota", 429, "")
            return gen()

        orig = agent.engine.stream_chat
        agent.engine.stream_chat = stream
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        events = list(agent.run_turn(
            [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}],
            project=None, ref="p/m", max_steps=4))
        self.assertEqual(state["calls"], 1, "a billing refusal is not re-requested")
        err = next(e for e in events if e["type"] == "error")
        self.assertEqual(err["kind"], "billing")


class TestReasoningFloor(Isolated):
    """A replayed transcript keeps a row that carries reasoning, or the next
    step imitates a model that thinks it skipped thinking."""

    def _msgs(self):
        msgs = [{"role": "system", "content": "standing"},
                {"role": "user", "content": "THE TASK"}]
        # A filler row first: the walk never reaches rest[0], because the fold side
        # has to keep at least one row or compaction starves. That bound is its own
        # test below.
        msgs.append({"role": "assistant", "content": "warm-up " + "w" * 300})
        msgs.append({"role": "assistant", "content": "thought about it",
                     "reasoning_content": "I checked the file first"})
        for i in range(14):
            msgs.append({"role": "assistant", "content": f"step {i} " + "w" * 300})
        pin = agent._pinned(msgs)
        return msgs[len(pin):]

    def test_the_tail_is_widened_to_reach_recent_reasoning(self):
        rest = self._msgs()
        _old, tail = agent._tail_split(rest, 400, keep_reason=True)
        self.assertTrue(any(agent._carries_reason(m) for m in tail),
                        "keep_reason must pull the reasoning row into the tail")
        _old2, tail2 = agent._tail_split(rest, 400, keep_reason=False)
        self.assertFalse(any(agent._carries_reason(m) for m in tail2),
                         "and it is the gate doing it, not luck")

    def test_the_walk_never_empties_the_fold_side(self):
        # The reasoning row is the first row there is: pulling it into the tail
        # would leave the summariser nothing to summarise.
        rest = [{"role": "assistant", "content": "thought",
                 "reasoning_content": "I checked first"}]
        rest += [{"role": "assistant", "content": f"step {i} " + "w" * 300} for i in range(12)]
        old, tail = agent._tail_split(rest, 400, keep_reason=True)
        self.assertTrue(old, "the fold side keeps a row")

    def test_the_replay_keeps_the_reasoning_key(self):
        rows = [{"role": "assistant", "content": "answer", "reason": "because the file said so"}]
        out = agent.transcript_messages(rows, reasoning=True)
        wire = json.dumps(out)
        self.assertIn("reasoning_content", wire)
        self.assertIn("because the file said so", wire)
        off = agent.transcript_messages(rows, reasoning=False)
        self.assertNotIn("because the file said so", json.dumps(off))


if __name__ == "__main__":
    unittest.main()
