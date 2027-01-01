"""Background jobs across a restart: who notices they ended, and who gets told.

The record and the log already survived a server dying; the knowledge of how the
job ended did not. These tests restart nothing - they do what a restart does to
the process's view (drop the in-memory handle map) and check that the durable
state is enough to notice, report once, and reclaim what nobody owns any more.

Real short-lived children are used, because a fake process cannot exit with a
code and cannot outlive the handle that spawned it, which is the exact situation.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, extras, session_queue, session_runtime, store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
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
        self._orig_bg = dict(extras.BG)
        self._orig_loop = extras._JOB_LOOP
        extras._JOB_LOOP = object()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        extras.BG.clear()
        extras.BG.update(self._orig_bg)
        extras._JOB_LOOP = self._orig_loop

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def session(self, sid="s-1", title="work"):
        rec = store.create(title=title, sid=sid)
        return rec

    def wait_done(self, bid, timeout=6.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if extras._job_state(bid, extras._load_job(bid) or {}) != "running":
                return True
            time.sleep(0.05)
        return False

    def start(self, command, **kw):
        """Start a job, return its id, and guarantee it is gone at teardown.

        The handle is taken before anything can drop it, because a reaped child is
        the difference between a test that cleans up and one that leaves a live
        process for the interpreter to complain about.
        """
        out = extras.bg_start(command, **kw)
        bid = out.split("[")[1].split("]")[0]
        held = (extras.BG.get(bid) or {}).get("proc")

        def _finish():
            try:
                extras.bg_stop(bid)
            except Exception:
                pass
            if held is not None:
                try:
                    if held.poll() is None:
                        held.kill()
                    held.wait(timeout=2)
                except Exception:
                    pass
        self.addCleanup(_finish)
        return out

    def restart(self):
        """What a server restart does to this process's view of its jobs."""
        extras.BG.clear()

    def stub_turns(self, busy=False):
        self.turns, self.queued = [], []
        orig = (session_runtime.start_turn, session_runtime.turn_running,
                session_queue.enqueue)

        def restore():
            (session_runtime.start_turn, session_runtime.turn_running,
             session_queue.enqueue) = orig
        self.addCleanup(restore)
        session_runtime.start_turn = (
            lambda sid, rec, text, images=None, **kw:
            self.turns.append({"sid": sid, "text": text, "origin": kw.get("origin")})
            or {"ok": True})
        session_runtime.turn_running = lambda sid: busy
        session_queue.enqueue = (
            lambda sid, text, images=None, origin="you":
            self.queued.append({"sid": sid, "text": text, "origin": origin})
            or {"ok": True, "item": {"id": "q1", "text": text}})
        return self


class TestNotifyFlag(Isolated):
    def test_a_plain_job_records_no_notify(self):
        self.session()
        out = self.start("echo hi", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.addCleanup(lambda: extras.bg_stop(bid))
        rec = extras._load_job(bid)
        self.assertFalse(rec["notify"])
        self.assertNotIn("report back", out)

    def test_notify_is_recorded_and_said(self):
        self.session()
        out = self.start("echo hi", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.addCleanup(lambda: extras.bg_stop(bid))
        self.assertTrue(extras._load_job(bid)["notify"])
        self.assertIn("report back", out)
        self.assertIn("restart", out)


class TestReap(Isolated):
    def test_a_finished_job_is_stamped_once(self):
        self.session()
        h = self.stub_turns()
        out = self.start("echo done", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid), "the job never finished")
        first = extras.reap()
        self.assertIn(bid, first["finished"])
        self.assertIn(bid, first["notified"])
        second = extras.reap()
        self.assertEqual(second["finished"], [], "a stamp is not handed out twice")
        self.assertEqual(second["notified"], [])

    def test_the_completion_turn_carries_the_last_line_and_the_id(self):
        self.session()
        h = self.stub_turns()
        out = self.start("echo the-flarb-result", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        extras.reap()
        self.assertEqual(len(h.turns), 1)
        text = h.turns[0]["text"]
        self.assertIn(f"[{bid}]", text)
        self.assertIn("the-flarb-result", text)
        self.assertIn(f"bg_output(id='{bid}')", text)
        self.assertEqual(h.turns[0]["origin"], "job")

    def test_a_busy_session_is_queued_instead_of_double_started(self):
        self.session()
        h = self.stub_turns(busy=True)
        out = self.start("echo x", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        extras.reap()
        self.assertEqual(h.turns, [])
        self.assertEqual([q["origin"] for q in h.queued], ["job"])

    def test_a_job_without_notify_stamps_but_stays_quiet(self):
        self.session()
        h = self.stub_turns()
        out = self.start("echo x", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        res = extras.reap()
        self.assertIn(bid, res["finished"])
        self.assertEqual(res["notified"], [])
        self.assertEqual(h.turns, [])

    def test_a_running_job_is_not_touched(self):
        self.session()
        out = self.start("sleep 5", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.addCleanup(lambda: extras.bg_stop(bid))
        res = extras.reap()
        self.assertEqual(res["finished"], [])
        self.assertEqual(extras._load_job(bid).get("finished"), None)


class TestReattach(Isolated):
    def test_a_job_that_ended_while_the_server_was_down_is_reported_once(self):
        self.session()
        h = self.stub_turns()
        out = self.start("echo bye", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        self.restart()
        first = extras.reattach()
        self.assertIn(bid, first["finished_now"])
        self.assertIn(bid, first["notified"])
        self.assertEqual(len(h.turns), 1)
        second = extras.reattach()
        self.assertEqual(second["notified"], [], "a restart must not deliver twice")
        self.assertEqual(len(h.turns), 1)

    def test_a_job_still_running_is_adopted_not_restarted(self):
        self.session()
        h = self.stub_turns()
        out = self.start("sleep 5", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.addCleanup(lambda: extras.bg_stop(bid))
        self.restart()
        res = extras.reattach()
        self.assertIn(bid, res["running"])
        self.assertNotIn(bid, res["finished_now"])
        self.assertTrue(extras._load_job(bid)["adopted"])
        self.assertEqual(h.turns, [], "adopting a job is not running it again")

    def test_reattach_is_idempotent_for_a_live_job(self):
        self.session()
        out = self.start("sleep 5", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.addCleanup(lambda: extras.bg_stop(bid))
        self.restart()
        a = extras.reattach()
        stamp = extras._load_job(bid)["adopted"]
        b = extras.reattach()
        self.assertIn(bid, a["running"])
        self.assertIn(bid, b["running"])
        self.assertEqual(extras._load_job(bid)["adopted"], stamp,
                         "the adoption stamp is the first one")

    def test_a_torn_record_does_not_break_the_boot(self):
        config.JOBS_DIR.mkdir(parents=True, exist_ok=True)
        (config.JOBS_DIR / "junk.json").write_text("{oops", encoding="utf-8")
        self.session()
        out = self.start("echo x", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        res = extras.reattach()
        self.assertIn(bid, res["finished_now"])


class TestReclaim(Isolated):
    def test_a_job_whose_session_is_gone_is_dropped_and_stopped(self):
        rec = self.session("doomed")
        out = self.start("sleep 5", session="doomed")
        bid = out.split("[")[1].split("]")[0]
        store.remove("doomed")
        res = extras.reclaim()
        self.assertIn(bid, res["stopped"])
        self.assertIn(bid, res["dropped"])
        self.assertFalse(extras._job_path(bid).exists())
        self.assertFalse(extras._load_job(bid))

    def test_a_record_pointing_at_a_missing_log_is_dropped(self):
        self.session()
        out = self.start("echo x", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        Path(extras._load_job(bid)["output"]).unlink()
        res = extras.reclaim()
        self.assertIn(bid, res["dropped"])
        self.assertFalse(extras._job_path(bid).exists())

    def test_a_live_job_with_its_session_is_left_alone(self):
        self.session()
        out = self.start("sleep 5", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.addCleanup(lambda: extras.bg_stop(bid))
        res = extras.reclaim()
        self.assertEqual(res["dropped"], [])
        self.assertEqual(res["stopped"], [])
        self.assertTrue(extras._load_job(bid))


class TestListing(Isolated):
    def test_the_list_reports_state_notify_and_orphans(self):
        self.session("s-1")
        out = self.start("echo x", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        rows = extras.jobs_list()
        row = next(r for r in rows if r["id"] == bid)
        self.assertNotEqual(row["state"], "running")
        self.assertTrue(row["notify"])
        self.assertFalse(row["orphan"])
        self.assertEqual(extras.jobs_list(session="nope"), [])

    def test_an_orphan_shows_as_orphan(self):
        self.session("gone-soon")
        out = self.start("sleep 5", session="gone-soon")
        bid = out.split("[")[1].split("]")[0]
        self.addCleanup(lambda: extras.bg_stop(bid))
        store.remove("gone-soon")
        row = next(r for r in extras.jobs_list() if r["id"] == bid)
        self.assertTrue(row["orphan"])


class TestRediscovery(Isolated):
    """After a restart the agent has one question: what is running here that I
    did not start? An empty id asks it."""

    def test_an_empty_id_lists_what_the_machine_knows(self):
        self.session()
        out = self.start("sleep 5", session="s-1", notify=True)
        bid = out.split("[")[1].split("]")[0]
        self.restart()
        text = extras.bg_output("")
        self.assertIn(f"[{bid}]", text)
        self.assertIn("running", text)
        self.assertIn("will report back", text)

    def test_an_adopted_job_says_it_was_adopted(self):
        self.session()
        out = self.start("sleep 5", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.restart()
        extras.reattach()
        text = extras.bg_output("")
        self.assertIn("adopted after a restart", text)

    def test_a_job_whose_session_is_gone_says_so(self):
        self.session("doomed")
        out = self.start("sleep 5", session="doomed")
        bid = out.split("[")[1].split("]")[0]
        store.remove("doomed")
        self.assertIn("its session is gone", extras.bg_output(""))

    def test_no_jobs_is_said_plainly(self):
        self.assertEqual(extras.bg_output(""), "no background jobs known to this server")

    def test_the_tool_carries_the_same_answer(self):
        self.session()
        out = self.start("echo x", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        from backend import agent
        res = {}
        list(agent.call_tool("bg_output", {"id": ""},
                             {"session": "s-1", "project": ""}, res, {"id": "c1"}))
        self.assertIn(bid, res["result"])


class TestReaperThread(Isolated):
    def test_start_reattaches_and_is_safe_to_call_twice(self):
        self.session()
        out = self.start("echo x", session="s-1")
        bid = out.split("[")[1].split("]")[0]
        self.assertTrue(self.wait_done(bid))
        self.restart()
        first = extras.start_job_reaper(loop=object())
        self.assertIn(bid, first["finished_now"])
        second = extras.start_job_reaper(loop=object())
        self.assertEqual(second["finished_now"], [])
        st = extras.stop_job_reaper()
        self.assertTrue(st["ok"])


if __name__ == "__main__":
    unittest.main()
