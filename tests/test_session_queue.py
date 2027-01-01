"""The busy-session queue: what waits, in what order, and who may start it.

A prompt typed while a turn runs is refused today. With the queue on it waits
in a file, and the turn's epilogue takes the head of the line. The two
properties that matter are that the wait never becomes a second running turn,
and that a message is never lost or run twice - so the tests drive the real
`start_turn` guard and the real delivery function, with only the model call
stubbed out.
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, session_queue, session_runtime, session_state, store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    """Points every storage path under the user's home at a temporary one."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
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
        session_state.reset()
        self.addCleanup(session_state.reset)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)


class TestQueueFile(Isolated):
    def test_the_line_is_fifo(self):
        a = session_queue.enqueue("s1", "first")["item"]
        b = session_queue.enqueue("s1", "second")["item"]
        session_queue.enqueue("s1", "third")
        self.assertEqual([i["id"] for i in session_queue.pending("s1")],
                         [a["id"], b["id"], session_queue.pending("s1")[2]["id"]])
        self.assertEqual(session_queue.pop("s1")["text"], "first")
        self.assertEqual(session_queue.pop("s1")["text"], "second")
        self.assertEqual(session_queue.pop("s1")["text"], "third")
        self.assertIsNone(session_queue.pop("s1"))

    def test_an_empty_queue_is_no_file(self):
        session_queue.enqueue("s1", "one")
        session_queue.pop("s1")
        self.assertFalse((config.QUEUES_DIR / "s1.json").exists())

    def test_the_queue_lands_in_the_redirected_home_and_survives_a_reload(self):
        session_queue.enqueue("s1", "remember me")
        path = config.QUEUES_DIR / "s1.json"
        self.assertTrue(path.is_file(), "the queue escaped the redirected home")
        self.assertIn("remember me", json.loads(path.read_text())[0]["text"])
        # "reload" for a file-backed store is a fresh read: nothing is cached.
        self.assertEqual(session_queue.pending("s1")[0]["text"], "remember me")

    def test_concurrent_writers_lose_nothing(self):
        # Twenty threads enqueue at once. A read-modify-write without the lock
        # drops all but the last writer's view of the file, which is the bug
        # this test exists to keep dead.
        threads = [threading.Thread(target=session_queue.enqueue,
                                    args=("s1", f"msg {i}")) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        texts = [i["text"] for i in session_queue.pending("s1")]
        self.assertEqual(len(texts), 20, texts)
        self.assertEqual(len(set(texts)), 20, "an item was written twice")

    def test_the_line_is_bounded_and_says_so(self):
        for i in range(session_queue.MAX_PENDING):
            self.assertTrue(session_queue.enqueue("s1", f"m{i}")["ok"])
        res = session_queue.enqueue("s1", "one too many")
        self.assertFalse(res["ok"])
        self.assertIn("full", res["error"])
        self.assertEqual(session_queue.count("s1"), session_queue.MAX_PENDING)

    def test_blank_text_is_refused(self):
        self.assertFalse(session_queue.enqueue("s1", "   ")["ok"])

    def test_remove_and_front(self):
        a = session_queue.enqueue("s1", "a")["item"]
        b = session_queue.enqueue("s1", "b")["item"]
        session_queue.front("s1", b["id"])
        self.assertEqual([i["id"] for i in session_queue.pending("s1")],
                         [b["id"], a["id"]])
        gone = session_queue.remove("s1", a["id"])
        self.assertEqual(gone["id"], a["id"])
        self.assertIsNone(session_queue.remove("s1", "q_nothere"))
        self.assertEqual([i["id"] for i in session_queue.pending("s1")], [b["id"]])

    def test_restore_puts_a_popped_message_back_at_the_head(self):
        session_queue.enqueue("s1", "a")
        b = session_queue.enqueue("s1", "b")["item"]
        session_queue.enqueue("s1", "c")
        session_queue.pop("s1")
        session_queue.restore("s1", b)
        self.assertEqual([i["text"] for i in session_queue.pending("s1")],
                         ["b", "c"])

    def test_clear_counts_what_went(self):
        session_queue.enqueue("s1", "a")
        session_queue.enqueue("s1", "b")
        self.assertEqual(session_queue.clear("s1"), 2)
        self.assertEqual(session_queue.pending("s1"), [])

    def test_a_torn_file_reads_as_empty_rather_than_raising(self):
        config.QUEUES_DIR.mkdir(parents=True, exist_ok=True)
        (config.QUEUES_DIR / "s1.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(session_queue.pending("s1"), [])
        # and a write still works over it
        self.assertTrue(session_queue.enqueue("s1", "fresh")["ok"])


class TestBusyGuardIsNotBypassed(Isolated):
    """The invariant the whole feature hangs on: queueing never starts a second
    turn, and with the switch off the refusal is exactly what it was."""

    def setUp(self):
        super().setUp()
        self._prefs = getattr(config, "PREFS_FILE", None)
        self._orig_pinned = os.environ.pop("TACIT_QUEUE_BUSY", None)
        self.addCleanup(lambda: os.environ.update(
            {"TACIT_QUEUE_BUSY": self._orig_pinned}) if self._orig_pinned else None)

    def _busy(self, sid="s1"):
        session_state.begin(sid, "turn")
        self.addCleanup(lambda: session_state.end(sid))

    def test_off_by_default_the_refusal_stands(self):
        self.assertFalse(config.queue_busy())
        self._busy()
        res = session_runtime.start_turn("s1", {"id": "s1"}, "second prompt")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "a turn is already running")
        self.assertEqual(session_queue.pending("s1"), [])

    def test_on_the_prompt_waits_and_no_second_turn_starts(self):
        config.save_prefs({"queueWhileBusy": True})
        self.assertTrue(config.queue_busy())
        self._busy()
        before = dict(session_state.all_states())
        res = session_runtime.start_turn("s1", {"id": "s1"}, "queued prompt")
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("queued"))
        self.assertEqual([i["text"] for i in session_queue.pending("s1")],
                         ["queued prompt"])
        # The guard held: the session's live state is the same single run.
        self.assertEqual({k: v["busy"] for k, v in session_state.all_states().items()},
                         {k: v["busy"] for k, v in before.items()})
        self.assertNotIn("s1", session_runtime._turns)

    def test_the_environment_pins_the_switch(self):
        os.environ["TACIT_QUEUE_BUSY"] = "1"
        self.assertTrue(config.queue_busy())
        os.environ["TACIT_QUEUE_BUSY"] = "0"
        self.assertFalse(config.queue_busy())

    def test_an_autonomous_origin_is_not_queued(self):
        # The loop's next cycle is not a person's message; queueing it would let
        # an unattended chain fill a line nobody typed into.
        config.save_prefs({"queueWhileBusy": True})
        self._busy()
        res = session_runtime.start_turn("s1", {"id": "s1"}, "chain turn",
                                         origin="autonomous")
        self.assertFalse(res["ok"])
        self.assertEqual(session_queue.pending("s1"), [])


class TestDelivery(Isolated):
    """The epilogue's half: one message per turn end, in order, never twice."""

    def setUp(self):
        super().setUp()
        self._orig_busy = os.environ.get("TACIT_QUEUE_BUSY")
        os.environ["TACIT_QUEUE_BUSY"] = "1"
        self.addCleanup(self._reset_env)
        self._orig_start = session_runtime.start_turn
        self._orig_get = store.get

    def _reset_env(self):
        if self._orig_busy is None:
            os.environ.pop("TACIT_QUEUE_BUSY", None)
        else:
            os.environ["TACIT_QUEUE_BUSY"] = self._orig_busy
        session_runtime.start_turn = self._orig_start
        store.get = self._orig_get

    def test_the_head_starts_and_the_rest_waits(self):
        session_queue.enqueue("s1", "one")
        session_queue.enqueue("s1", "two")
        started = []
        store.get = lambda sid: {"id": sid}
        session_runtime.start_turn = (
            lambda sid, rec, text, images=None, **kw: started.append(text) or {"ok": True})
        session_runtime._deliver_queue("s1", None)
        self.assertEqual(started, ["one"])
        self.assertEqual([i["text"] for i in session_queue.pending("s1")], ["two"])

    def test_a_refused_start_puts_the_message_back_at_the_head(self):
        item = session_queue.enqueue("s1", "one")["item"]
        session_queue.enqueue("s1", "two")
        store.get = lambda sid: {"id": sid}
        session_runtime.start_turn = lambda *a, **kw: {"ok": False, "error": "busy"}
        session_runtime._deliver_queue("s1", None)
        self.assertEqual([i["id"] for i in session_queue.pending("s1")],
                         [item["id"]] + [i["id"] for i in session_queue.pending("s1")[1:]])

    def test_a_deleted_session_drops_its_line(self):
        session_queue.enqueue("s1", "orphan")
        session_queue.enqueue("s1", "orphan two")
        store.get = lambda sid: None
        started = []
        session_runtime.start_turn = (
            lambda *a, **kw: started.append(a) or {"ok": True})
        session_runtime._deliver_queue("s1", None)
        self.assertEqual(started, [])
        self.assertEqual(session_queue.pending("s1"), [])

    def test_nothing_waits_nothing_starts(self):
        store.get = lambda sid: {"id": sid}
        started = []
        session_runtime.start_turn = (
            lambda *a, **kw: started.append(a) or {"ok": True})
        session_runtime._deliver_queue("s1", None)
        self.assertEqual(started, [])

    def test_the_switch_being_off_leaves_the_line_alone(self):
        os.environ["TACIT_QUEUE_BUSY"] = "0"
        session_queue.enqueue("s1", "waiting")
        store.get = lambda sid: {"id": sid}
        started = []
        session_runtime.start_turn = (
            lambda *a, **kw: started.append(a) or {"ok": True})
        session_runtime._deliver_queue("s1", None)
        self.assertEqual(started, [])
        self.assertEqual(session_queue.count("s1"), 1)


class TestQueueActions(Isolated):
    def setUp(self):
        super().setUp()
        self._orig_start = session_runtime.start_turn
        self._orig_get = store.get
        self.addCleanup(self._restore)
        store.get = lambda sid: {"id": sid}

    def _restore(self):
        session_runtime.start_turn = self._orig_start
        store.get = self._orig_get

    def test_send_now_on_an_idle_session_starts_it(self):
        item = session_queue.enqueue("s1", "go now")["item"]
        started = []
        session_runtime.start_turn = (
            lambda sid, rec, text, images=None, **kw: started.append(text) or {"ok": True})
        res = session_runtime.queue_send_now("s1", item["id"])
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("started"))
        self.assertEqual(started, ["go now"])
        self.assertEqual(session_queue.pending("s1"), [])

    def test_send_now_while_busy_moves_it_to_the_head(self):
        session_state.begin("s1", "turn")
        self.addCleanup(lambda: session_state.end("s1"))
        session_queue.enqueue("s1", "a")
        b = session_queue.enqueue("s1", "b")["item"]
        started = []
        session_runtime.start_turn = (
            lambda *a, **kw: started.append(a) or {"ok": True})
        res = session_runtime.queue_send_now("s1", b["id"])
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("moved"))
        self.assertEqual(started, [], "a busy session must not start a second turn")
        self.assertEqual([i["id"] for i in session_queue.pending("s1")],
                         [b["id"], session_queue.pending("s1")[1]["id"]])

    def test_send_now_of_a_gone_message_is_an_error(self):
        res = session_runtime.queue_send_now("s1", "q_missing")
        self.assertFalse(res["ok"])

    def test_cancel_reports_the_remaining_line(self):
        a = session_queue.enqueue("s1", "a")["item"]
        session_queue.enqueue("s1", "b")
        res = session_runtime.queue_cancel("s1", a["id"])
        self.assertTrue(res["ok"])
        self.assertEqual([i["text"] for i in res["items"]], ["b"])

    def test_state_reports_the_switch_and_the_line(self):
        session_queue.enqueue("s1", "one")
        st = session_runtime.queue_state("s1")
        self.assertTrue(st["ok"])
        self.assertFalse(st["enabled"])
        self.assertEqual([i["text"] for i in st["items"]], ["one"])


class TestDeleteClears(Isolated):
    def test_deleting_a_session_drops_its_waiting_prompts(self):
        import asyncio
        from backend.routers import api
        rec = store.create({"title": "doomed", "project": ""})
        sid = rec["id"]
        session_queue.enqueue(sid, "never runs")
        out = asyncio.run(api.delete_session(sid))
        self.assertTrue(out["ok"])
        self.assertEqual(out["queued_dropped"], 1)
        self.assertEqual(session_queue.pending(sid), [])


if __name__ == "__main__":
    unittest.main()
