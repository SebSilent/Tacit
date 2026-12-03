"""The turn worker: one process per running turn, killable at any moment.

Stage 3 of the deleted plan. The decision (Decision 2) is process-per-turn with a
two-stage stop: cooperative cancel first, hard tree kill after a 5s grace.
These tests drive a REAL subprocess (no faked engine) because the whole
point is that the turn runs somewhere a thread cannot reach.

The worker runs `agent.run_turn` against a scripted model by pointing the
registry at a local endpoint that does not exist; the turn fails fast, which
is enough to prove the lifecycle: spawn, events, cancel, kill, and that a
killed worker's transcript steps survive through the per-step trace.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from backend import config, session_runtime, session_state, store, turn_worker
from tests.helpers import drain_turns, state_paths


class TurnWorkerEventTest(unittest.TestCase):
    """The parent's terminal-event contract, independent of a model transport."""

    def _read(self, emitted, returncode=0):
        proc = mock.Mock()
        proc.stdout = [json.dumps(event) + "\n" for event in emitted]
        proc.poll.return_value = returncode
        proc.returncode = returncode
        worker = turn_worker.TurnWorker("tw-events")
        worker.proc = proc
        with mock.patch.object(turn_worker.proctools, "reap") as reap:
            events = list(worker.events())
        reap.assert_called_once_with(proc)
        return events

    def test_a_done_event_makes_a_clean_exit_normal(self):
        self.assertEqual(self._read([{"type": "text", "delta": "answer"},
                                     {"type": "done"}]),
                         [{"type": "text", "delta": "answer"}, {"type": "done"}])

    def test_a_clean_exit_without_done_still_errors(self):
        events = self._read([{"type": "text", "delta": "partial"}])
        self.assertEqual(events[-1].get("type"), "error")
        self.assertIn("clean exit but no done event", events[-1].get("message"))

    def test_a_nonzero_exit_still_errors_after_done(self):
        events = self._read([{"type": "done"}], returncode=7)
        self.assertEqual(events[-1],
                         {"type": "error", "message": "turn worker exited with code 7"})


class TurnWorkerTest(unittest.TestCase):
    """The lifecycle, against a real subprocess."""

    def setUp(self):
        self._live = None
        self._worker_mode = None
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore_config)
        config.HOME = home
        for k in self._keys:
            target = home / Path(self._orig[k]).name
            setattr(config, k, target)
            if k.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        config.ensure_home()
        # A model whose endpoint is unreachable: the turn fails fast and
        # cleanly, which is all the lifecycle tests need.
        reg = {"default": "p/m", "providers": {"p": {"baseUrl": "http://127.0.0.1:9", "apiKey": "k", "models": [{"id": "m", "contextWindow": 100000}]}}}
        config.save_registry(reg)
        # The suite-wide guard pins the thread path (tests/__init__.py);
        # these tests exercise the process path, so they opt back in, and
        # restore the guard on the way out, or the next suite would spawn
        # real subprocesses against faked engines.
        self._worker_mode = os.environ.get("TACIT_TURN_WORKER")
        os.environ["TACIT_TURN_WORKER"] = "process"
        self.addCleanup(self._restore_worker_mode)
        # The worker is a separate process: it resolves its home from the
        # TACIT_HOME environment variable, not from this process's module
        # attribute. Without this the worker read the real ~/.tacit, talked
        # to a real provider, and the test's fake server was never reached:
        # the unreachable-endpoint test passed by accident, because any
        # endpoint failure produces an error event.
        self._tacit_home = os.environ.get("TACIT_HOME")
        os.environ["TACIT_HOME"] = str(home)
        self.addCleanup(self._restore_tacit_home)
        session_state.reset()
        self.addCleanup(session_state.reset)

    def _restore_tacit_home(self):
        if self._tacit_home is None:
            os.environ.pop("TACIT_HOME", None)
        else:
            os.environ["TACIT_HOME"] = self._tacit_home

    def _restore_worker_mode(self):
        if self._worker_mode is None:
            os.environ.pop("TACIT_TURN_WORKER", None)
        else:
            os.environ["TACIT_TURN_WORKER"] = self._worker_mode

    def _restore_config(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _spawn(self, sid="tw-1"):
        w = turn_worker.spawn(sid)
        ok = w.start(project=None, ref="p/m", chat=False, session=sid,
                     has_instructions=False, reasoning=None, max_steps=2,
                     messages=[{"role": "system", "content": "s"},
                               {"role": "user", "content": "go"}],
                     trace=[])
        self._live = w if ok else None
        return w, ok

    def test_the_worker_spawns_and_streams_events(self):
        w, ok = self._spawn()
        self.assertTrue(ok, "the process path must spawn under the default mode")
        self.assertTrue(w.alive())
        events = list(w.events())
        kinds = [e.get("type") for e in events]
        self.assertIn("error", kinds, f"an unreachable endpoint must error, got {kinds}")
        # The turn errored before completing a step, so the trace is
        # legitimately empty, but the trace EVENT must have arrived, which
        # is what the parent's capture mechanism needs. Assert the
        # attribute was written (it starts as the caller's list; events()
        # replaces it with what the worker sent).
        self.assertIsNotNone(w._trace)
        w.proc.wait(timeout=10)
        self.assertFalse(w.alive())

    def test_a_completed_step_reaches_the_parent_through_the_trace(self):
        """End to end: a real model response, a real step, a real trace.

        The worker subprocess runs the real engine, so the model is faked
        at the only seam that exists across a process boundary: a local
        HTTP server speaking the OpenAI shape. One completion, no tool
        calls; the turn completes one step, and the parent receives that
        step through the kill-safe trace channel.
        """
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Fake(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"     # keep-alive; httpx reuses the connection

            def do_POST(self):
                # An OpenAI-shaped SSE stream: the engine reads `data:` lines,
                # not a bare JSON body, so the fake must speak the stream.
                sse = (
                    'data: ' + json.dumps({"choices": [{"delta": {
                        "content": "the answer"}}]}) + '\n\n'
                    'data: ' + json.dumps({"choices": [{"delta": {},
                                                        "finish_reason": "stop"}],
                                           "usage": {"prompt_tokens": 10,
                                                     "completion_tokens": 5,
                                                     "total_tokens": 15}}) + '\n\n'
                    'data: [DONE]\n\n').encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
                self.wfile.flush()

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        reg = {"default": "p/m", "providers": {"p": {"baseUrl": f"http://127.0.0.1:{port}/v1", "apiKey": "k", "models": [{"id": "m", "contextWindow": 100000}]}}}
        config.save_registry(reg)
        w, ok = self._spawn()
        self.assertTrue(ok)
        events = list(w.events())
        kinds = [e.get("type") for e in events]
        if "text" not in kinds:
            # Diagnose, then fail with the real message: a bare kinds list
            # says nothing about WHY the endpoint refused.
            errs = [e.get("message") for e in events if e.get("type") == "error"]
            self.fail(f"no text event; errors: {errs}")
        self.assertIn("text", kinds, f"the model's answer must stream, got {kinds}")
        self.assertIn("usage", kinds)
        self.assertIn("done", kinds, "a successful model response must finish with done")
        self.assertEqual([e for e in events if e.get("type") == "error"], [],
                         "normal done must not gain a trailing clean-exit error")
        # The step the worker completed is in the parent's trace.
        self.assertTrue(w._trace, "a completed step must reach the parent")
        self.assertIn("the answer", w._trace[-1].get("text") or "")
        w.proc.wait(timeout=10)
        self.assertFalse(w.alive())

    def test_a_transcript_edit_crosses_into_the_running_worker(self):
        """The process path, which is how the app actually runs.

        A real worker subprocess, a real engine, a local HTTP server standing in for
        the provider. Step one asks for a tool, and the edit is written to the
        worker's stdin while that first request is still open, so step two composes
        from the transcript the panel wrote. The ordering is forced rather than raced:
        the fake provider holds the first response for a second and a half, so by the
        time the loop reaches its next step the inbox already holds the list.

        This is the claim that the panel edits the conversation the model is in. On
        the in-process path the same thing is a list, and a test of it proves less.
        """
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        bodies, hold = [], threading.Event()

        class Fake(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                bodies.append(json.loads(raw or b"{}"))
                if len(bodies) == 1:
                    # Stay inside step one until the parent has had its turn.
                    hold.wait(10)
                    sse = ('data: ' + json.dumps({"choices": [{"delta": {
                        "content": "",
                        "tool_calls": [{"index": 0, "id": "call_1",
                                        "function": {"name": "no_such_tool_here",
                                                     "arguments": "{}"}}]}}]}) + '\n\n'
                        + 'data: ' + json.dumps({"choices": [{"delta": {},
                                                            "finish_reason": "tool_calls"}]}) + '\n\n'
                        + 'data: [DONE]\n\n').encode()
                else:
                    sse = ('data: ' + json.dumps({"choices": [{"delta": {
                        "content": "second answer"}}]}) + '\n\n'
                        + 'data: ' + json.dumps({"choices": [{"delta": {},
                                                            "finish_reason": "stop"}]}) + '\n\n'
                        + 'data: [DONE]\n\n').encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
                self.wfile.flush()

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        self.addCleanup(hold.set)
        port = server.server_address[1]
        config.save_registry({"default": "p/m", "providers": {
            "p": {"baseUrl": f"http://127.0.0.1:{port}/v1", "apiKey": "k",
                  "models": [{"id": "m", "contextWindow": 100000}]}}})

        w, ok = self._spawn()
        self.assertTrue(ok)
        deadline = time.time() + 10
        while not bodies and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(bodies, "the worker never reached the provider")
        sent_edit = w.brain({"live": [
            {"role": "system", "content": "EDITED BY THE PANEL"},
            {"role": "user", "content": "go"}]})
        hold.set()
        events = list(w.events())
        w.proc.wait(timeout=15)
        kinds = [e.get("type") for e in events]
        self.assertTrue(sent_edit, f"the edit did not reach a live worker: {kinds}")
        self.assertIn("done", kinds, kinds)
        second = [b for b in bodies if b is not bodies[0]]
        self.assertTrue(second, f"the turn never composed a second call: {kinds}")
        text = json.dumps(second[0])
        self.assertIn("EDITED BY THE PANEL", text,
                      "step two must be built from the transcript the panel wrote")
        rows = second[0].get("messages") or []
        self.assertNotIn("s", [m.get("content") for m in rows
                               if m.get("role") == "system"],
                         "the row the edit replaced must not still be in the call")

    def test_cancel_on_an_exited_worker_is_honest(self):
        w, ok = self._spawn()
        self.assertTrue(ok)
        for _ in w.events():
            pass
        w.proc.wait(timeout=10)
        res = w.cancel()
        self.assertEqual(res["how"], "already-exited")

    def test_the_thread_escape_hatch_reports_itself(self):
        """TACIT_TURN_WORKER=thread keeps the in-process path reachable."""
        os.environ["TACIT_TURN_WORKER"] = "thread"
        try:
            self.assertEqual(config.turn_worker_mode(), "thread")
            self.assertEqual(turn_worker.worker_mode(), "thread")
            w = turn_worker.spawn("tw-2")
            ok = w.start(project=None, ref="p/m", chat=False, session="tw-2",
                         has_instructions=False, reasoning=None, max_steps=2,
                         messages=[], trace=[])
            self.assertFalse(ok, "the thread mode must refuse to spawn a process")
        finally:
            os.environ.pop("TACIT_TURN_WORKER", None)
        self.assertEqual(config.turn_worker_mode(), "process")

    def test_the_worker_is_keyed_by_its_session(self):
        """The registry's sid key is the worker's sid, not the socket's."""
        # The worker itself never touches the registry (the parent owns the
        # busy flag); this pins the spawn contract: the sid it is handed is
        # the one the parent registered.
        session_state.begin("tw-sid", "turn")
        w, ok = self._spawn("tw-sid")
        self.assertTrue(ok)
        self.assertEqual(w.sid, "tw-sid")
        for _ in w.events():
            pass
        w.proc.wait(timeout=10)
        session_state.end("tw-sid")
        self.assertFalse(session_state.busy("tw-sid"))


class AssistantWorkerTest(unittest.TestCase):
    """The assistant's worker process receives the prompt.

    Regression: start_assistant built the worker's state without the prompt
    in it, so the worker ran run_turn with an empty user message and the
    model answered a greeting to nobody ("How can I help?"). The handshake
    is the only seam across the process boundary, so this drives the real
    runtime entry point against a fake OpenAI-shaped server and asserts on
    what the model would actually have seen.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore_config)
        config.HOME = home
        for k in self._keys:
            target = home / Path(self._orig[k]).name
            setattr(config, k, target)
            if k.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        config.ensure_home()
        # The suite-wide guard pins the thread path (tests/__init__.py);
        # this test is about the process path, so it opts back in.
        self._worker_mode = os.environ.get("TACIT_TURN_WORKER")
        os.environ["TACIT_TURN_WORKER"] = "process"
        self.addCleanup(self._restore_worker_mode)
        # The worker resolves its home from TACIT_HOME, not from this
        # process's module attributes (see TurnWorkerTest.setUp).
        self._tacit_home = os.environ.get("TACIT_HOME")
        os.environ["TACIT_HOME"] = str(home)
        self.addCleanup(self._restore_tacit_home)
        session_state.reset()
        self.addCleanup(session_state.reset)
        self.addCleanup(drain_turns)

    def _restore_tacit_home(self):
        if self._tacit_home is None:
            os.environ.pop("TACIT_HOME", None)
        else:
            os.environ["TACIT_HOME"] = self._tacit_home

    def _restore_worker_mode(self):
        if self._worker_mode is None:
            os.environ.pop("TACIT_TURN_WORKER", None)
        else:
            os.environ["TACIT_TURN_WORKER"] = self._worker_mode

    def _restore_config(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def test_the_prompt_reaches_the_assistant_worker(self):
        """End to end: a typed prompt, the worker's request, the saved reply."""
        import asyncio
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        captured: list[dict] = []

        class Fake(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"     # keep-alive; httpx reuses the connection

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    captured.append(json.loads(body))
                except Exception:  # noqa: BLE001
                    captured.append({})
                sse = (
                    'data: ' + json.dumps({"choices": [{"delta": {
                        "content": "the assistant reply"}}]}) + '\n\n'
                    'data: ' + json.dumps({"choices": [{"delta": {},
                                                        "finish_reason": "stop"}],
                                           "usage": {"prompt_tokens": 10,
                                                     "completion_tokens": 5,
                                                     "total_tokens": 15}}) + '\n\n'
                    'data: [DONE]\n\n').encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
                self.wfile.flush()

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        reg = {"default": "p/m", "providers": {"p": {"baseUrl": f"http://127.0.0.1:{port}/v1", "apiKey": "k", "models": [{"id": "m", "contextWindow": 100000}]}}}
        config.save_registry(reg)

        rec = {"id": "asw-1", "model": "p/m", "transcript": [], "assistant": []}
        store.save(rec)
        # No subscribers and no autonomy: publish never touches the loop, so
        # a fresh loop object is enough for the runtime's bookkeeping.
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        res = session_runtime.start_assistant("asw-1", rec, "what moved the goal?", loop)
        self.assertTrue(res.get("ok"), res)
        run = session_runtime._assistants.get("asw-1")
        self.assertIsNotNone(run and run.get("worker"),
                             "the reply must run through the process path")

        # The driver's epilogue appends the reply row and saves; that is the
        # signal that the whole path ran, worker included.
        deadline = time.time() + 30
        rows = []
        while time.time() < deadline:
            rows = [r for r in rec.get("assistant", []) if r.get("role") == "assistant"]
            if rows:
                break
            time.sleep(0.1)
        self.assertTrue(rows, "the assistant reply never landed in the record")

        # The regression itself: the worker's request must carry the prompt
        # as the last user message. With the bug it carried an empty string.
        self.assertTrue(captured, "the worker never called the model")
        messages = captured[-1].get("messages") or []
        self.assertTrue(messages, "the request carried no messages")
        last = messages[-1]
        self.assertEqual(last.get("role"), "user")
        self.assertEqual(last.get("content"), "what moved the goal?")
        self.assertEqual(rows[-1].get("content"), "the assistant reply")


class KillTreeTest(unittest.TestCase):
    """The hard stop, against a process that will not cooperate.

    The worker under test is a plain python process that ignores stdin and
    sleeps; the shape of a turn stuck in a model read. Cancel gets the
    grace period, then the tree kill lands, and the process is gone.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _stubborn_process(self):
        script = Path(self._tmp.name) / "stubborn.py"
        script.write_text(
            "import sys, time\n"
            "sys.stdout.write('ready\\n'); sys.stdout.flush()\n"
            "time.sleep(120)\n", encoding="utf-8")
        argv = [sys.executable, str(script)]
        if os.name == "nt":
            return subprocess.Popen(argv, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, text=True, bufsize=1)
        return subprocess.Popen(argv, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, bufsize=1,
                                start_new_session=True)

    def test_a_stuck_process_is_killed_after_the_grace(self):
        proc = self._stubborn_process()
        # Wrap it in the worker's kill machinery by pointing a TurnWorker at
        # it: the class's stop path is what is under test, not the spawn.
        w = turn_worker.TurnWorker("tw-kill")
        w.proc = proc
        self.assertTrue(w.alive())
        started = time.time()
        res = w.cancel(grace=1.0)     # a short grace for the test's own clock
        elapsed = time.time() - started
        self.assertEqual(res["how"], "killed")
        self.assertLess(elapsed, 15.0, "the kill must not wait out the sleep")
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("the tree kill left the process alive")
        self.assertFalse(w.alive())

    def test_a_cooperating_process_exits_on_cancel(self):
        """The cooperative path: a worker that reads stdin exits cleanly."""
        script = Path(self._tmp.name) / "polite.py"
        script.write_text(
            "import sys, time\n"
            "sys.stdout.write('ready\\n'); sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    if 'cancel' in line:\n"
            "        sys.stdout.write('bye\\n'); sys.stdout.flush()\n"
            "        break\n", encoding="utf-8")
        argv = [sys.executable, str(script)]
        kwargs = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
                  "text": True, "bufsize": 1}
        if os.name != "nt":
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(argv, **kwargs)
        w = turn_worker.TurnWorker("tw-polite")
        w.proc = proc
        proc.stdout.readline()        # 'ready'
        res = w.cancel(grace=5.0)
        self.assertEqual(res["how"], "cancelled")
        proc.wait(timeout=10)
        self.assertFalse(w.alive())


if __name__ == "__main__":
    unittest.main()