"""P4.2 backoff: transport failures retry, payload failures do not.

Connection errors, 429 and the transient 5xx class (502/503/504) used to fail a
round immediately, which spent a whole turn step on a provider hiccup. A 500
stays un-retried on purpose: the same body fails identically, and the one
normalization resend is gated and exactly once. Streaming retries only while
nothing has been delivered, because a resend after the first event would replay
a partially executed round.
"""

import json
import time
import unittest
from pathlib import Path

import httpx
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.ai import engine  # noqa: E402
from tests.test_engine import FakeResponse  # noqa: E402  (the shared SSE fake)


def _ok_response(call_counter, fail_status, lines):
    """A client that fails with `fail_status` on the first calls, then streams."""

    class RetryClient:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *a, **kw):
            call_counter[0] += 1
            if call_counter[0] <= fail_times[0]:
                return _Status(fail_status[0])
            return _Status(200, body={"choices": [
                {"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {}})

    return RetryClient


fail_times = [0]
fail_status = [500]


class _Status:
    def __init__(self, status, body=None):
        self.status_code = status
        self.text = "transient"

    def raise_for_status(self):
        if self.status_code >= 400:
            resp = httpx.Response(self.status_code, text=self.text,
                                  request=httpx.Request("POST", "http://t/x"))
            raise httpx.HTTPStatusError("err", request=resp.request, response=resp)

    def json(self):
        return getattr(self, "_body", None)


class _JsonStatus(_Status):
    json_data = None

    def json(self):
        return self.json_data


class TheRetryRule(unittest.TestCase):
    def setUp(self):
        self._orig_sleep, self._orig_client = time.sleep, engine.httpx.Client
        self._sleeps = []
        self.addCleanup(self._restore)
        time.sleep = self._sleeps.append
        engine.RETRY_DELAYS = (0.0, 0.0)
        self._orig_target = engine._target
        engine._target = lambda ref=None: {"ref": "p/m", "model": "m",
                                           "baseUrl": "http://t/v1", "apiKey": ""}
        self.addCleanup(self._restore_target)

    def _restore_target(self):
        engine._target = self._orig_target

    def _restore(self):
        time.sleep = self._orig_sleep
        engine.httpx.Client = self._orig_client
        engine.RETRY_DELAYS = (0.5, 1.5)
        fail_times[0] = 0

    def _client(self, status, fails):
        calls = [0]
        fail_times[0] = fails
        fail_status[0] = status

        class RetryClient:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def post(self, *a, **kw):
                calls[0] += 1
                self.calls = calls[0]
                if calls[0] <= fails:
                    return _Status(status)
                body = {"choices": [{"message": {"content": "ok"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
                out = _Status(200)
                out.json = lambda: body
                return out

        RetryClient.calls_for = calls
        return RetryClient, calls

    def _patch(self, retry_client):
        engine.httpx.Client = lambda **kw: retry_client()
        return retry_client

    def test_429_then_success_is_retried(self):
        client, calls = self._client(429, fails=1)
        self._patch(client)
        res = engine.chat([{"role": "user", "content": "hi"}], ref="p/m")
        self.assertEqual(res["content"], "ok")
        self.assertEqual(len(self._sleeps), 1)

    def test_503_twice_then_success(self):
        client, calls = self._client(503, fails=2)
        self._patch(client)
        res = engine.chat([{"role": "user", "content": "hi"}], ref="p/m")
        self.assertEqual(res["content"], "ok")

    def test_a_plain_500_is_never_retried(self):
        client, calls = self._client(500, fails=1)
        self._patch(client)
        with self.assertRaises(engine.EngineError):
            engine.chat([{"role": "user", "content": "hi"}], ref="p/m")
        self.assertEqual(calls[0], 1)
        self.assertEqual(self._sleeps, [])

    def test_persistent_429_gives_up_bounded(self):
        client, calls = self._client(429, fails=99)
        self._patch(client)
        with self.assertRaises(engine.EngineError):
            engine.chat([{"role": "user", "content": "hi"}], ref="p/m")
        self.assertEqual(calls[0], engine.RETRY_ATTEMPTS)
        self.assertEqual(len(self._sleeps), engine.RETRY_ATTEMPTS - 1)

    def test_429_on_a_400_body_is_not_confused_with_the_marker(self):
        # The 500-with-marker is the only payload retry; a 429 is transport.
        client, calls = self._client(429, fails=1)
        self._patch(client)
        self._marker_resend_seen = False
        res = engine.chat([{"role": "user", "content": "hi"}], ref="p/m")
        self.assertEqual(res["content"], "ok")
        self.assertEqual(calls[0], 2)


class TheStreamRule(unittest.TestCase):
    def setUp(self):
        self._orig_sleep, self._orig_client = time.sleep, engine.httpx.Client
        self.addCleanup(self._restore)
        time.sleep = lambda s: None
        engine.RETRY_DELAYS = (0.0, 0.0)
        self._orig_target = engine._target
        engine._target = lambda ref=None: {"ref": "p/m", "model": "m",
                                           "baseUrl": "http://t/v1", "apiKey": ""}
        self.addCleanup(self._restore_target)

    def _restore_target(self):
        engine._target = self._orig_target

    def _restore(self):
        time.sleep = self._orig_sleep
        engine.httpx.Client = self._orig_client
        engine.RETRY_DELAYS = (0.5, 1.5)

    def test_stream_429_before_any_delivery_is_retried(self):
        calls = [0]
        lines = ["data: " + json.dumps({"choices": [{"delta": {"content": "hello"},
                                                     "index": 0}]}),
                 "data: [DONE]"]

        class StreamClient:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def stream(self, *a, **kw):
                calls[0] += 1
                if calls[0] < 3:
                    return FakeResponse([], status=429, body=b"rate limited")
                return FakeResponse(lines)

        engine.httpx.Client = lambda **kw: StreamClient()
        events = list(engine.stream_chat([{"role": "user", "content": "hi"}], ref="p/m"))
        self.assertEqual(calls[0], 3)
        self.assertTrue(any(e.get("type") == "text" and e.get("delta") == "hello"
                            for e in events))

    def test_stream_500_marker_path_is_untouched_by_backoff(self):
        # The normalization resend is its own gated path and must run exactly once.
        marker = "System message must be at the beginning."
        lines = ["data: " + json.dumps({"choices": [{"delta": {"content": "hello"},
                                                     "index": 0}]}),
                 "data: [DONE]"]
        calls = [0]

        class StreamClient:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def stream(self, *a, **kw):
                calls[0] += 1
                if calls[0] == 1:
                    # A 500 carrying the marker: the normalize resend follows.
                    return FakeResponse([], status=500, body=marker.encode())
                return FakeResponse(lines)

        engine.httpx.Client = lambda **kw: StreamClient()
        events = list(engine.stream_chat([{"role": "system", "content": "x"},
                                          {"role": "user", "content": "hi"}],
                                         ref="p/m"))
        self.assertEqual(calls[0], 2)
        self.assertTrue(any(e.get("type") == "text" and e.get("delta") == "hello"
                            for e in events))


if __name__ == "__main__":
    unittest.main()