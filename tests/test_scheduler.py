"""Scheduled tasks: the rule subset, the clock, and what a delivery may do.

Every timing test drives `tick(now)` with a datetime it supplies. A scheduler
tested with sleeps is a scheduler whose timing was never tested, and a test that
waits four seconds to prove a four-second tick is only proving the machine was
not busy.

Delivery is exercised with the session layer stubbed, because what matters here
is the scheduler's contract with it: one fire per occurrence, nothing consumed by
a delivery that could not happen, and a busy session answered by the prompt queue
rather than by a second turn.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, scheduler, session_queue, session_runtime, store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

T0 = datetime(2026, 1, 5, 8, 0)          # a Monday morning, fixed for every case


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
        self._sched_env = os.environ.get("TACIT_SCHEDULE")
        os.environ["TACIT_SCHEDULE"] = "1"
        self.addCleanup(self._reset_env)
        # The scheduler thread is never started here; deliveries are made with the
        # loop the tests hand it, and the session layer is stubbed per test.
        self._orig_loop = scheduler._LOOP
        scheduler._LOOP = object()
        self.addCleanup(setattr, scheduler, "_LOOP", self._orig_loop)
        self._orig_stop = scheduler._STOP.is_set()
        scheduler._STOP.clear()      # a stopped scheduler from an earlier test

    def _reset_env(self):
        if self._sched_env is None:
            os.environ.pop("TACIT_SCHEDULE", None)
        else:
            os.environ["TACIT_SCHEDULE"] = self._sched_env
        if self._orig_stop:
            scheduler._STOP.set()
        else:
            scheduler._STOP.clear()

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def stub_sessions(self, busy=False, running=False, gone=()):
        """Replace the session layer with a recorder."""
        self.delivered = []
        self.queued = []
        orig = (store.get, store.create, session_runtime.start_turn,
                session_runtime.turn_running, scheduler.session_state_busy,
                session_queue.enqueue)

        def restore():
            (store.get, store.create, session_runtime.start_turn,
             session_runtime.turn_running, scheduler.session_state_busy,
             session_queue.enqueue) = orig
        self.addCleanup(restore)

        store.get = lambda sid: None if sid in gone else {"id": sid, "project": ""}
        store.create = lambda **kw: {"id": "made-1", "project": ""}
        session_runtime.start_turn = (
            lambda sid, rec, text, images=None, **kw:
            self.delivered.append({"sid": sid, "text": text, "origin": kw.get("origin")})
            or {"ok": True})
        session_runtime.turn_running = lambda sid: running
        scheduler.session_state_busy = lambda sid: busy
        session_queue.enqueue = (
            lambda sid, text, images=None, origin="you":
            self.queued.append({"sid": sid, "text": text, "origin": origin})
            or {"ok": True, "item": {"id": "q1", "text": text}})
        return self


class TestRuleSubset(Isolated):
    def test_only_the_supported_shape_is_accepted(self):
        for bad in ("", "FREQ=DAILY", "RRULE:FREQ=YEARLY", "RRULE:FREQ=WEEKLY",
                    "RRULE:FREQ=DAILY;BYE=3", "RRULE:FREQ=DAILY;INTERVAL=x",
                    "RRULE:FREQ=DAILY;UNTIL=nonsense", "RRULE:INTERVAL=2"):
            rule, err = scheduler.parse_rrule(bad)
            self.assertIsNone(rule, bad)
            self.assertTrue(err, bad)

    def test_weekly_without_a_weekday_is_refused_at_create(self):
        # A weekly rule with no day is a guess about which day, and a guess the
        # person only discovers on the day the message did not arrive.
        r = scheduler.create("w", "do it", "2026-01-05T09:00", "RRULE:FREQ=WEEKLY", now=T0)
        self.assertFalse(r["ok"])
        self.assertIn("BYDAY", r["error"])

    def test_a_bad_start_is_refused_at_create(self):
        r = scheduler.create("t", "do it", "next tuesday", "RRULE:FREQ=DAILY", now=T0)
        self.assertFalse(r["ok"])
        self.assertIn("dtstart", r["error"])

    def test_a_rule_with_no_occurrence_left_is_refused(self):
        r = scheduler.create("t", "do it", "2020-01-01T09:00",
                             "RRULE:FREQ=DAILY;UNTIL=2020-12-31T09:00", now=T0)
        self.assertFalse(r["ok"])
        self.assertIn("no occurrence", r["error"])


class TestOccurrences(Isolated):
    def test_daily_with_count_fires_then_finishes(self):
        self.stub_sessions()
        r = scheduler.create("Standup", "note", "2026-01-05T09:00",
                             "RRULE:FREQ=DAILY;COUNT=3", now=T0)
        tid = r["ok"] and r["task"]["id"]
        self.assertEqual(r["task"]["next"], "2026-01-05T09:00:00")
        seen = []
        for day in ("2026-01-05T09:30", "2026-01-06T09:30",
                    "2026-01-07T09:30", "2026-01-08T09:30"):
            fired = scheduler.tick(datetime.fromisoformat(day))
            seen.append(len(fired))
        self.assertEqual(seen, [1, 1, 1, 0], "exactly three occurrences")
        task = scheduler.get(tid)
        self.assertEqual(task["runs"], 3)
        self.assertFalse(task["active"], "a finished rule stops claiming to be scheduled")
        self.assertEqual(task["next"], "")

    def test_a_paused_task_fires_nothing(self):
        self.stub_sessions()
        r = scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        scheduler.edit(r["task"]["id"], {"active": False})
        self.assertEqual(scheduler.tick(datetime(2026, 1, 6, 9, 30)), [])
        scheduler.edit(r["task"]["id"], {"active": True})
        fired = scheduler.tick(datetime(2026, 1, 6, 9, 30))
        self.assertEqual(len(fired), 1, "resume delivers the next occurrence, not none")

    def test_weekly_byday_lands_on_the_named_days(self):
        self.stub_sessions()
        r = scheduler.create("w", "note", "2026-01-05T10:00",
                             "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,FR", now=T0)
        tid = r["task"]["id"]
        self.assertEqual(r["task"]["next"], "2026-01-05T10:00:00")
        scheduler.tick(datetime(2026, 1, 6, 0, 0))
        self.assertEqual(scheduler.get(tid)["next"], "2026-01-09T10:00:00")   # Friday
        scheduler.tick(datetime(2026, 1, 10, 0, 0))
        self.assertEqual(scheduler.get(tid)["next"], "2026-01-19T10:00:00")   # two weeks on

    def test_monthly_on_the_31st_clamps_instead_of_skipping(self):
        self.stub_sessions()
        r = scheduler.create("m", "invoice", "2026-01-31T09:00", "RRULE:FREQ=MONTHLY", now=T0)
        tid = r["task"]["id"]
        seen = []
        when = datetime(2026, 1, 31, 9, 30)
        for _ in range(4):
            scheduler.tick(when)
            nxt = scheduler.get(tid)["next"]
            seen.append(nxt)
            when = datetime.fromisoformat(nxt)
        self.assertEqual([s[:7] for s in seen],
                         ["2026-02", "2026-03", "2026-04", "2026-05"])
        self.assertEqual(seen[0], "2026-02-28T09:00:00", "February takes the last day it has")
        self.assertEqual(seen[1], "2026-03-31T09:00:00", "and it comes back for March")

    def test_hourly_and_minutely_step_by_interval(self):
        self.stub_sessions()
        r = scheduler.create("h", "check", "2026-01-05T09:15",
                             "RRULE:FREQ=HOURLY;INTERVAL=6", now=T0)
        self.assertEqual(r["task"]["next"], "2026-01-05T09:15:00")
        scheduler.tick(datetime(2026, 1, 5, 15, 0))
        self.assertEqual(scheduler.get(r["task"]["id"])["next"], "2026-01-05T15:15:00")

    def test_no_rule_is_a_single_occurrence(self):
        self.stub_sessions()
        r = scheduler.create("once", "ping", "2026-01-05T09:00", "", now=T0)
        tid = r["task"]["id"]
        scheduler.tick(datetime(2026, 1, 5, 9, 1))
        self.assertEqual(scheduler.get(tid)["runs"], 1)
        scheduler.tick(datetime(2026, 1, 6, 9, 1))
        self.assertEqual(scheduler.get(tid)["runs"], 1, "one-shot tasks do not repeat")


class TestDelivery(Isolated):
    def test_a_fired_task_starts_one_turn_with_its_prompt(self):
        h = self.stub_sessions()
        r = scheduler.create("Standup", "write the standup note", "2026-01-05T09:00",
                             "RRULE:FREQ=DAILY", now=T0)
        fired = scheduler.tick(datetime(2026, 1, 5, 9, 30))
        self.assertEqual(len(fired), 1)
        self.assertEqual(h.delivered[0]["text"], "write the standup note")
        self.assertEqual(h.delivered[0]["origin"], "autonomous")
        self.assertEqual(h.delivered[0]["sid"], "made-1", "target new creates its session")

    def test_a_busy_session_is_queued_rather_than_double_started(self):
        h = self.stub_sessions(busy=True)
        scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        fired = scheduler.tick(datetime(2026, 1, 5, 9, 30))
        self.assertEqual(fired[0]["how"], "queued")
        self.assertEqual(len(h.queued), 1)
        self.assertEqual(h.delivered, [])
        self.assertEqual(h.queued[0]["origin"], "schedule")

    def test_this_target_delivers_into_the_session_that_created_it(self):
        h = self.stub_sessions()
        r = scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY",
                             target="this", session="sess-7", now=T0)
        scheduler.tick(datetime(2026, 1, 5, 9, 30))
        self.assertEqual(h.delivered[0]["sid"], "sess-7")

    def test_a_named_session_that_is_gone_is_reported_not_replaced(self):
        h = self.stub_sessions(gone=("sess-9",))
        scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY",
                         target="sess-9", now=T0)
        fired = scheduler.tick(datetime(2026, 1, 5, 9, 30))
        self.assertFalse(fired[0]["ok"])
        self.assertEqual(fired[0]["reason"], "gone")
        self.assertEqual(h.delivered, [])

    def test_run_now_delivers_without_moving_the_schedule(self):
        h = self.stub_sessions()
        r = scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        before = r["task"]["next"]
        out = scheduler.run_now(r["task"]["id"])
        self.assertTrue(out["ok"])
        self.assertEqual(len(h.delivered), 1)
        self.assertEqual(scheduler.get(r["task"]["id"])["next"], before,
                         "a manual run is not an occurrence")

    def test_catchup_after_downtime_delivers_once_not_retroactively(self):
        h = self.stub_sessions()
        scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        # Five days pass with the server off. One delivery is owed, and the
        # schedule resumes from now rather than working through the week.
        fired = scheduler.catch_up(datetime(2026, 1, 10, 14, 0))
        self.assertEqual(len(fired), 1)
        self.assertEqual(len(h.delivered), 1)
        self.assertEqual(scheduler.tasks()[0]["next"], "2026-01-11T09:00:00")

    def test_no_loop_consumes_no_occurrence(self):
        scheduler._LOOP = None
        r = scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        fired = scheduler.tick(datetime(2026, 1, 5, 9, 30))
        self.assertEqual(fired, [], "a delivery that could not happen is not a delivery")
        task = scheduler.get(r["task"]["id"])
        self.assertEqual(task["runs"], 0)
        self.assertEqual(task["next"], "2026-01-05T09:00:00")


class TestStore(Isolated):
    def test_an_empty_schedule_is_no_file(self):
        self.assertFalse(config.SCHEDULE_FILE.exists())
        r = scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        self.assertTrue(config.SCHEDULE_FILE.is_file())
        scheduler.remove(r["task"]["id"])
        self.assertFalse(config.SCHEDULE_FILE.exists())

    def test_the_file_is_plain_json_a_person_can_edit(self):
        scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        doc = json.loads(config.SCHEDULE_FILE.read_text(encoding="utf-8"))
        self.assertEqual(list(doc), ["tasks"])
        self.assertEqual(doc["tasks"][0]["title"], "t")

    def test_a_torn_file_is_no_tasks_and_still_writable(self):
        config.SCHEDULE_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.SCHEDULE_FILE.write_text("{oops", encoding="utf-8")
        self.assertEqual(scheduler.tasks(), [])
        self.assertTrue(scheduler.create("t", "note", "2026-01-05T09:00",
                                         "RRULE:FREQ=DAILY", now=T0)["ok"])

    def test_removing_an_unknown_task_says_so(self):
        self.assertFalse(scheduler.remove("t_nope"))

    def test_edit_changes_fields_and_revalidates_the_rule(self):
        r = scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        out = scheduler.edit(r["task"]["id"], {"title": "renamed", "prompt": "new text"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["task"]["title"], "renamed")
        self.assertEqual(out["task"]["prompt"], "new text")
        bad = scheduler.edit(r["task"]["id"], {"rrule": "RRULE:FREQ=DECADELY"})
        self.assertFalse(bad["ok"])
        self.assertEqual(scheduler.get(r["task"]["id"])["rule"]["FREQ"], "DAILY")


class TestSwitch(Isolated):
    def test_off_means_no_fires_and_no_thread(self):
        os.environ["TACIT_SCHEDULE"] = "0"
        scheduler.create("t", "note", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)
        self.assertEqual(scheduler.tick(datetime(2026, 1, 5, 9, 30)), [])
        self.assertEqual(scheduler.start(loop=None)["running"], False)

    def test_status_reports_the_switch_and_the_consent(self):
        st = scheduler.status()
        self.assertTrue(st["enabled"])
        self.assertFalse(st["consent"])
        self.assertEqual(st["tasks"], 0)


class TestRoutes(Isolated):
    """The Automation panel edits the same file a text editor writes."""

    def setUp(self):
        super().setUp()
        import asyncio
        from backend.routers import api
        self.asyncio = asyncio
        self.api = api
        self.stub_sessions()
        self.addCleanup(scheduler.stop)

    class Req:
        def __init__(self, body):
            self._body = body

        async def json(self):
            return self._body

    def _req(self, body):
        return self.Req(body)

    def _p(self, r):
        return r if isinstance(r, dict) else json.loads(r.body)

    def test_get_reports_the_switch_consent_and_the_tasks(self):
        d = self.api.get_schedule()
        self.assertTrue(d["ok"])
        self.assertTrue(d["enabled"])
        self.assertFalse(d["consent"])
        self.assertEqual(d["path"], str(config.SCHEDULE_FILE))
        self.assertEqual(d["tasks"], [])

    def test_create_from_the_panel_needs_no_consent(self):
        # The consent question exists because an agent may not decide this alone.
        # A click in the panel IS the decision.
        r = self._p(self.asyncio.run(self.api.schedule_create(self._req({
            "title": "Standup", "prompt": "note", "dtstart": "2026-01-05T09:00",
            "rrule": "RRULE:FREQ=DAILY"}))))
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(scheduler.tasks()), 1)

    def test_a_bad_rule_is_refused_with_its_reason(self):
        r = self._p(self.asyncio.run(self.api.schedule_create(self._req({
            "title": "t", "prompt": "p", "dtstart": "2026-01-05T09:00",
            "rrule": "RRULE:FREQ=FORTNIGHTLY"}))))
        self.assertFalse(r["ok"])
        self.assertIn("outside what Tacit computes", r["error"])

    def test_pause_resume_and_delete(self):
        made = scheduler.create("t", "p", "2026-01-05T09:00", "RRULE:FREQ=DAILY", now=T0)["task"]
        r = self._p(self.asyncio.run(self.api.schedule_edit(
            self._req({"id": made["id"], "active": False}))))
        self.assertTrue(r["ok"])
        self.assertFalse(scheduler.get(made["id"])["active"])
        r = self._p(self.asyncio.run(self.api.schedule_remove(
            self._req({"id": made["id"]}))))
        self.assertTrue(r["ok"])
        self.assertEqual(scheduler.tasks(), [])
        r = self._p(self.asyncio.run(self.api.schedule_remove(self._req({"id": "t_nope"}))))
        self.assertFalse(r["ok"])

    def test_run_now_delivers_without_moving_the_schedule(self):
        made = scheduler.create("t", "note now", "2026-01-05T09:00",
                                "RRULE:FREQ=DAILY", now=T0)["task"]
        r = self._p(self.asyncio.run(self.api.schedule_run(self._req({"id": made["id"]}))))
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(scheduler.get(made["id"])["next"], made["next"])

    def test_the_switch_refuses_when_the_environment_pins_it(self):
        r = self._p(self.asyncio.run(self.api.schedule_enabled_set(
            self._req({"enabled": False}))))
        self.assertFalse(r["ok"])
        self.assertIn("TACIT_SCHEDULE", r["error"])

    def test_the_switch_writes_the_pref_when_it_is_free(self):
        os.environ.pop("TACIT_SCHEDULE", None)
        r = self._p(self.asyncio.run(self.api.schedule_enabled_set(
            self._req({"enabled": True}))))
        self.assertTrue(r["ok"])
        self.assertTrue(config.schedule_enabled())
        self.assertTrue(scheduler.status()["running"], "the panel turns the thread on")

    def test_consent_is_granted_and_revoked(self):
        r = self._p(self.asyncio.run(self.api.schedule_consent(self._req({"granted": True}))))
        self.assertTrue(r["consent"])
        r = self._p(self.asyncio.run(self.api.schedule_consent(self._req({"granted": False}))))
        self.assertFalse(r["consent"])


class TestAgentSurface(Isolated):
    """The tools as the model meets them: gated schemas, consent before a write."""

    def setUp(self):
        super().setUp()
        from backend import agent, schedule_tools
        self.agent = agent
        self.tools = schedule_tools
        self.stub_sessions()

    def test_the_schemas_appear_only_when_the_switch_is_on(self):
        names = [t["function"]["name"] for t in self.agent.tools_for()]
        self.assertIn("schedule_create", names)
        os.environ["TACIT_SCHEDULE"] = "0"
        off = [t["function"]["name"] for t in self.agent.tools_for()]
        self.assertNotIn("schedule_list", off)
        # The registry never grows: the published figures stay true.
        self.assertEqual(len(self.agent.TOOLS), 24)

    def test_a_read_only_caller_gets_no_scheduling_tools(self):
        # A sub-agent that may not write must not be able to make the harness run
        # work later either, so the whole set is withheld rather than trimmed.
        self.assertEqual(self.tools.extra_schemas(readonly=True), [])
        self.assertEqual(len(self.tools.extra_schemas(False)), 4)

    def test_creating_without_consent_refuses_and_saves_nothing(self):
        out = self.tools.run("schedule_create", {
            "title": "Standup", "prompt": "note", "dtstart": "2026-01-05T09:00",
            "rrule": "RRULE:FREQ=DAILY"}, {"session": "s-1"})
        self.assertTrue(out.startswith("ERROR: CONSENT NEEDED"), out)
        self.assertEqual(scheduler.tasks(), [])
        self.assertIn("ask()", out)

    def test_consent_granted_once_lets_the_first_task_through(self):
        config.save_prefs({"scheduleConsent": True})
        out = self.tools.run("schedule_create", {
            "title": "Standup", "prompt": "note", "dtstart": "2026-01-05T09:00",
            "rrule": "RRULE:FREQ=DAILY;COUNT=2"}, {"session": "s-1"})
        self.assertIn("scheduled t_", out)
        rows = scheduler.tasks()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["origin"], "s-1")

    def test_list_and_view_are_honest_when_empty(self):
        self.assertEqual(self.tools.run("schedule_list", {}, {}), "no scheduled tasks")
        self.assertIn("ERROR", self.tools.run("schedule_view", {"id": "t_x"}, {}))

    def test_edit_and_delete_through_the_tool(self):
        config.save_prefs({"scheduleConsent": True})
        created = scheduler.create("t", "note", "2026-01-05T09:00",
                                   "RRULE:FREQ=DAILY", now=T0)
        tid = created["task"]["id"]
        out = self.tools.run("schedule_edit", {"id": tid, "active": False}, {})
        self.assertIn("paused", out)
        self.assertFalse(scheduler.get(tid)["active"])
        out = self.tools.run("schedule_edit", {"id": tid, "delete": True}, {})
        self.assertIn("removed", out)
        self.assertEqual(scheduler.tasks(), [])

    def test_a_bad_rule_is_refused_through_the_tool_too(self):
        config.save_prefs({"scheduleConsent": True})
        out = self.tools.run("schedule_create", {
            "title": "t", "prompt": "p", "dtstart": "2026-01-05T09:00",
            "rrule": "RRULE:FREQ=FORTNIGHTLY"}, {})
        self.assertIn("outside what Tacit computes", out)

    def test_the_switch_off_makes_the_tools_refuse(self):
        os.environ["TACIT_SCHEDULE"] = "0"
        self.assertIn("scheduled tasks are off",
                      self.tools.run("schedule_list", {}, {}))

    def test_reading_the_schedule_may_overlap_and_writing_may_not(self):
        self.assertEqual(self.agent.tool_policy("schedule_list"), self.agent.POLICY_READONLY)
        self.assertEqual(self.agent.tool_policy("schedule_view"), self.agent.POLICY_READONLY)
        for name in ("schedule_create", "schedule_edit"):
            self.assertEqual(self.agent.tool_policy(name), self.agent.POLICY_EXCLUSIVE)

    def test_call_tool_routes_the_names_it_was_shown(self):
        out = {}
        ctx = {"session": "s-9", "project": ""}
        list(self.agent.call_tool("schedule_list", {}, ctx, out, {"id": "c1"}))
        self.assertEqual(out["result"], "no scheduled tasks")
        out = {}
        list(self.agent.call_tool("schedule_create",
                                 {"title": "t", "prompt": "p", "dtstart": "2026-01-05T09:00"},
                                 ctx, out, {"id": "c2"}))
        self.assertIn("CONSENT", out["result"])


if __name__ == "__main__":
    unittest.main()
