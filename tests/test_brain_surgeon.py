"""Brain Surgeon: the wire transcript, shown whole and edited for real.

Four claims this suite has to hold, because each one is a way the feature could
silently lie:

`describe()` reports the list that is actually sent. A panel that showed a
reconstruction would be worse than no panel: a person would edit text the model
never saw. So the test drives a real turn and compares the snapshot against the
transcript the fake engine was handed.

An edit of a record row is written back to the record. The panel's whole premise
is that the transcript is the source of truth; if the edit died with the request,
the next turn would rebuild the old text and the person would be gaslit.

An edit of a harness block is pinned, not stored. The standing prompt and the
guidance blocks are regenerated every turn from settings, so a pin is the only
honest way to make "I changed that sentence" survive past the step that showed it.

A refused edit is named. A stored row that owns tool calls cannot change role or
vanish from here without orphaning those results, and an interface that applied a
partial edit quietly would be a second bug wearing the fix's clothes.
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, brain, config  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


WIRE = [
    {"role": "system", "content": "You are Tacit, a coding agent."},
    {"role": "system", "content": "Working project: /tmp/x"},
    {"role": "user", "content": "write the report"},
    {"role": "assistant", "content": "on it",
     "tool_calls": [{"id": "c1", "type": "function",
                     "function": {"name": "read_file", "arguments": '{"path":"a.md"}'}}]},
    {"role": "tool", "tool_call_id": "c1",
     "content": '{"rows": [1, 2, 3]}'},
    {"role": "system", "content": "Nothing has been written or edited yet."},
]
KINDS = ["standing", "instructions", "stored", "stored", "stored", "guidance"]
SRC = [None, None, "m-a", "m-b", "m-b#c1", None]
RECORD = [
    {"mid": "m-a", "role": "user", "content": "write the report"},
    {"mid": "m-b", "role": "assistant", "content": "on it",
     "tools": [{"id": "c1", "name": "read_file", "result": '{"rows": [1, 2, 3]}'}]},
]


class DescribingTheWire(unittest.TestCase):
    def test_every_row_is_reported_with_provenance(self):
        snap = brain.view(wire=WIRE, kinds=KINDS, src=SRC,
                              tools=[{"type": "function", "function": {"name": "read_file"}}],
                              ref="p/m", step=2, call=3, budget=12000)
        self.assertEqual(snap["count"], len(WIRE))
        self.assertEqual([r["kind"] for r in snap["rows"]], KINDS)
        self.assertEqual([r["src"] for r in snap["rows"]], SRC)
        self.assertEqual(snap["rows"][4]["role"], "tool")
        self.assertEqual(snap["rows"][4]["content"], '{"rows": [1, 2, 3]}')
        self.assertEqual(snap["tools"][0]["name"], "read_file")
        self.assertGreater(snap["messages_tokens"], 0)
        self.assertGreater(snap["tools_tokens"], 0)

    def test_the_record_row_behind_a_wire_row_is_identified(self):
        snap = brain.view(wire=WIRE, kinds=KINDS, src=SRC, tools=[],
                              ref="p/m", step=0, call=1)
        by_i = {r["i"]: r for r in snap["rows"]}
        self.assertEqual(by_i[2]["src"], "m-a")
        self.assertEqual(by_i[4]["src"], "m-b#c1")
        self.assertIsNone(by_i[0]["src"])   # the standing prompt is not history

    def test_a_tool_call_survives_the_description(self):
        snap = brain.view(wire=WIRE, kinds=KINDS, src=SRC, tools=[],
                              ref="p/m", step=0, call=1)
        calls = snap["rows"][3]["tool_calls"]
        self.assertEqual(calls[0]["name"], "read_file")
        self.assertEqual(json.loads(calls[0]["arguments"]), {"path": "a.md"})


class PatchingAnEdit(unittest.TestCase):
    def snapshot(self):
        return brain.view(wire=WIRE, kinds=KINDS, src=SRC, tools=[],
                              ref="p/m", step=0, call=1)

    def test_a_record_row_edit_becomes_a_stored_write(self):
        snap = self.snapshot()
        edited = [dict(r, i=r["i"]) for r in snap["rows"]]
        edited[2]["content"] = "write the report, in past tense"
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertEqual(res["writes"], [{"mid": "m-a", "content": "write the report, in past tense"}])
        self.assertEqual(res["pins"], {})
        self.assertFalse(res["errors"])

    def test_editing_a_tool_result_writes_that_call_only(self):
        # The common case this whole feature exists for: the command ran, one
        # result was wrong, and re-running the turn would cost the conversation.
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"]]
        edited[4]["content"] = "{\"rows\": [1, 2, 3, 4]}"
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertEqual(res["writes"],
                         [{"mid": "m-b", "tool": "c1",
                           "content": "{\"rows\": [1, 2, 3, 4]}"}])
        self.assertFalse(res["errors"], res["errors"])

    def test_a_tool_result_cannot_be_dropped_alone(self):
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"] if r["i"] != 4]
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertTrue(any("belongs to its turn" in e for e in res["errors"]), res["errors"])

    def test_an_unknown_call_is_reported_not_applied(self):
        snap = self.snapshot()
        for r in snap["rows"]:
            if r["i"] == 4:
                r["src"] = "m-b#nope"
        res = brain.patch(snapshot=snap, edited=[dict(r) for r in snap["rows"]],
                          record=RECORD)
        self.assertTrue(any("not in that record row" in e for e in res["errors"]),
                        res["errors"])
        self.assertEqual(res["writes"], [])

    def test_the_client_cannot_reassign_a_rows_identity(self):
        # Identity comes from what the harness composed, not from the reply:
        # otherwise an edit could be pointed at a message the reviewer never saw.
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"]]
        edited[2]["src"] = "m-b"
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertTrue(all(w["mid"] == "m-a" for w in res["writes"] if "content" in w),
                        res["writes"])

    def test_an_unchanged_row_writes_nothing(self):
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"]]
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertEqual(res["writes"], [])
        self.assertEqual(res["pins"], {})

    def test_editing_a_harness_block_pins_it(self):
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"]]
        edited[0]["content"] = "You are Tacit. Be brief."
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertEqual(res["pins"], {"standing": "You are Tacit. Be brief."})
        self.assertEqual(res["writes"], [], "the standing prompt is not a record row")

    def test_dropping_a_harness_block_mutes_it(self):
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"] if r["i"] != 5]
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertEqual(res["muted"], ["guidance"])

    def test_a_stored_row_that_owns_tool_calls_is_not_deleted(self):
        # Row 3 is the assistant turn that made c1; dropping it would orphan the
        # answer the provider still expects to be paired with.
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"] if r["i"] != 3]
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertTrue(res["errors"], "deleting it would orphan the tool result")
        self.assertIn("record", res["errors"][0])

    def test_an_edit_cannot_change_a_stored_rows_role(self):
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"]]
        edited[2]["role"] = "system"
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertTrue(any("cannot become" in e for e in res["errors"]), res["errors"])

    def test_an_unknown_role_is_refused(self):
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"]] + [{"role": "wizard", "content": "hi"}]
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertTrue(any("unsupported role" in e for e in res["errors"]))

    def test_the_live_list_is_the_edited_order(self):
        snap = self.snapshot()
        edited = [dict(r) for r in snap["rows"]]
        edited.reverse()
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertEqual([r["content"] for r in res["live"]],
                         [r["content"] for r in snap["rows"]][::-1])
        self.assertEqual(len(res["live"]), len(WIRE))


class DeletingANormalRow(unittest.TestCase):
    def test_a_row_without_tool_calls_is_deleted_from_the_record(self):
        snap = brain.view(wire=WIRE, kinds=KINDS, src=SRC, tools=[],
                              ref="p/m", step=0, call=1)
        edited = [dict(r) for r in snap["rows"] if r["i"] != 2]
        res = brain.patch(snapshot=snap, edited=edited, record=RECORD)
        self.assertIn({"mid": "m-a", "delete": True}, res["writes"])
        self.assertEqual([r["content"] for r in res["live"]],
                         [r["content"] for r in WIRE if r is not WIRE[2]])

    def test_the_parent_applies_a_part_write(self):
        from backend import session_runtime
        rec = {"id": "s", "messages": [
            {"mid": "b", "role": "assistant", "content": "ran it",
             "tools": [{"id": "c1", "name": "read_file", "result": "old"}]}]}
        session_runtime._apply_brain_edits(
            rec, [{"mid": "b", "tool": "c1", "content": "corrected output"}], {}, [])
        self.assertEqual(rec["messages"][0]["tools"][0]["result"], "corrected output")
        self.assertEqual(rec["messages"][0]["content"], "ran it")


class BlocksHonourPins(unittest.TestCase):
    def test_a_pinned_block_replaces_the_generated_text(self):
        state = {"pins": {"guidance": "my own words"}, "muted": set()}
        self.assertEqual(brain.block("guidance", "generated", state), "my own words")

    def test_a_muted_block_is_omitted(self):
        state = {"pins": {}, "muted": {"guidance"}}
        self.assertIsNone(brain.block("guidance", "generated", state))

    def test_no_state_means_todays_behaviour(self):
        self.assertEqual(brain.block("guidance", "generated", None), "generated")


class ModesAreHonest(unittest.TestCase):
    def test_an_unarmed_session_reports_off(self):
        self.assertEqual(brain.mode_of({}), "off")
        self.assertEqual(brain.mode_of({"brain": "nonsense"}), "off")

    def test_there_are_two_modes(self):
        # "hold" stops a call, "off" does not. A third state would have to mean
        # keeping a copy of the transcript, and no copy exists.
        self.assertEqual(brain.MODES, ("off", "hold"))

    def test_the_old_names_resolve_instead_of_disabling_the_feature(self):
        for legacy in ("review", "log", "on"):
            self.assertEqual(brain.mode_of({"brain": legacy}), "hold", legacy)


class IsolatedTurn(unittest.TestCase):
    """A real turn, driven with a fake engine, so the snapshot is the real list."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        config.HOME = home
        for k in self._keys:
            target = home / Path(self._orig[k]).name
            setattr(config, k, target)
            if k.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        config.ensure_home()

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)


class TheLoopPausesAndApplies(IsolatedTurn):
    def setUp(self):
        super().setUp()
        # A review that is never answered must not hang the suite: the product
        # bounds it, and these tests bound it shorter.
        self._orig_wait = config.brain_wait_s
        config.brain_wait_s = lambda: 5
        self.addCleanup(setattr, config, "brain_wait_s", self._orig_wait)

    @staticmethod
    def _turn(first="standing", second="go"):
        """A fresh transcript plus the identity map the parent would hand it.

        The map is built against the caller's own objects, exactly as the worker
        rebuilds it after transport: identity, never position.
        """
        # Every row is named, including the generated head: a row the map does not
        # mention at all is treated as injected this step, not as the standing prompt.
        msgs = [{"role": "system", "content": first},
                {"role": "user", "content": second}]
        return msgs, {id(msgs[0]): None, id(msgs[1]): "m-a"}

    def _drive(self, mode, answer):
        sent = []

        def fake(msgs, **k):
            sent.append([dict(m) for m in msgs])
            return iter([{"type": "text", "delta": "the answer"},
                         {"type": "done", "model": None, "finish": "stop"}])
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        agent.engine.stream_chat = fake
        agent.call_tool = lambda *a, **kw: iter([])
        inbox = []
        state = {"mode": mode, "pins": {}, "muted": set(), "record": RECORD}
        messages = [{"role": "system", "content": "standing"},
                    {"role": "user", "content": "write the report"}]
        src = {id(messages[0]): None, id(messages[1]): "m-a"}
        try:
            if answer is not None:
                inbox.append({"kind": "brain", **answer})
            events = list(agent.run_turn(
                messages, project=None, ref="p/m", max_steps=2,
                brain=inbox, brain_state=state, brain_src=src))
        finally:
            agent.engine.stream_chat = orig_stream
            agent.call_tool = orig_tool
        return events, sent, state, messages

    def test_off_mode_never_holds(self):
        events, sent, _state, _m = self._drive("off", None)
        self.assertEqual([e for e in events if e.get("type") == "brain_review"], [])
        self.assertEqual(len(sent), 1)

    def test_a_held_list_is_the_list_that_gets_sent(self):
        # The proof that this is the transcript and not a rendering of it: what
        # the panel is handed and what the engine receives are the same rows.
        events, sent, _state, _m = self._drive("hold", {"messages": None})
        reviews = [e for e in events if e.get("type") == "brain_review"]
        self.assertEqual(len(reviews), 1)
        snap = reviews[0]["snapshot"]
        self.assertIn("standing", [r["kind"] for r in snap["rows"]])
        self.assertEqual([r["content"] for r in snap["rows"]],
                         [m["content"] for m in sent[0]])



    def test_hold_hands_over_the_real_list_and_waits(self):
        snap_holder = []

        def fake(msgs, **k):
            snap_holder.append([m["content"] for m in msgs])
            return iter([{"type": "text", "delta": "ok"},
                         {"type": "done", "model": None, "finish": "stop"}])
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)

        inbox = []
        state = {"mode": "hold", "pins": {}, "muted": set(), "record": RECORD}
        msgs_in, src = self._turn()
        gen = agent.run_turn(msgs_in,
                             project=None, ref="p/m", max_steps=2,
                             brain=inbox, brain_state=state, brain_src=src)
        first = next(gen)
        self.assertEqual(first["type"], "brain_review")
        self.assertEqual(snap_holder, [], "nothing was sent while the review was open")
        # Answer it, and the model receives exactly what the reviewer approved.
        rows = first["snapshot"]["rows"]
        inbox.append({"kind": "brain", "messages": [dict(r) for r in rows]})
        rest = list(gen)
        self.assertTrue(any(e.get("type") == "done" for e in rest))
        self.assertEqual(snap_holder[0], [r["content"] for r in rows])

    def test_an_edited_record_row_is_reported_for_writeback(self):
        rows = None
        answer = None

        def fake(msgs, **k):
            return iter([{"type": "text", "delta": "ok"},
                         {"type": "done", "model": None, "finish": "stop"}])
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        agent.engine.stream_chat = fake
        agent.call_tool = lambda *a, **kw: iter([])
        inbox = []
        state = {"mode": "hold", "pins": {}, "muted": set(), "record": RECORD}
        try:
            msgs_in, src = self._turn(second="original text")
            gen = agent.run_turn(msgs_in,
                                 project=None, ref="p/m", max_steps=2,
                                 brain=inbox, brain_state=state, brain_src=src)
            for ev in gen:
                if ev.get("type") == "brain_review":
                    rows = [dict(r) for r in ev["snapshot"]["rows"]]
                    user = next(r for r in rows if r["role"] == "user")
                    user["content"] = "edited text"
                    inbox.append({"kind": "brain", "messages": rows})
                    break
            rest = list(gen)
        finally:
            agent.engine.stream_chat = orig_stream
            agent.call_tool = orig_tool
        store = [e for e in rest if e.get("type") == "brain_store"]
        self.assertTrue(store, "a record edit must be reported so the parent can save it")
        self.assertEqual(store[0]["writes"], [{"mid": "m-a", "content": "edited text"}])

    def test_an_unanswered_review_times_out_and_sends_unchanged(self):
        # A panel that went away cannot leave a session busy forever: the wait is
        # bounded, and the transcript goes out exactly as the harness made it.
        sent = []

        def fake(msgs, **k):
            sent.append(len(msgs))
            return iter([{"type": "text", "delta": "answer"},
                         {"type": "done", "model": None, "finish": "stop"}])
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)
        msgs_in, src = self._turn()
        events = list(agent.run_turn(msgs_in, project=None, ref="p/m", max_steps=2,
                                     brain=[],
                                     brain_state={"mode": "hold", "pins": {},
                                                  "muted": set(), "record": []},
                                     brain_src=src))
        self.assertTrue(any("sending the transcript unchanged" in str(e.get("message", ""))
                            for e in events),
                        [e.get("message") for e in events])
        self.assertEqual(len(sent), 1, "the turn finished after the timeout")

    def test_the_pinned_block_is_reused_on_the_next_step(self):
        # The measurable consequence of a pin: step two sends what the person
        # wrote, not what the harness would have generated.
        seen = []

        def fake(msgs, **k):
            seen.append([m["content"] for m in msgs])
            n = len(seen)
            if n == 1:
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "z", "name": "read_file", "arguments": "{\"path\":\"a\"}"}]},
                    {"type": "done", "model": None, "finish": "stop"}])
            return iter([{"type": "text", "delta": "done"},
                         {"type": "done", "model": None, "finish": "stop"}])
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        agent.engine.stream_chat = fake
        agent.call_tool = lambda *a, **kw: iter([])
        self.addCleanup(self._restore_loop, orig_stream, orig_tool)
        inbox = []
        msgs_in, src = self._turn()
        state = {"mode": "hold", "pins": {}, "muted": set(), "record": []}
        gen = agent.run_turn(msgs_in, project=None, ref="p/m", max_steps=3,
                             brain=inbox, brain_state=state, brain_src=src)
        first = next(gen)
        rows = [dict(r) for r in first["snapshot"]["rows"]]
        head = next(r for r in rows if r["kind"] == "standing")
        head["content"] = "PINNED STANDING"
        inbox.append({"kind": "brain", "messages": rows})
        # Step two asks again: answer every gate the same way, since the pin is
        # what should make step two differ, not a missed answer.
        rest = list(gen)
        for ev in rest:
            if ev.get("type") == "brain_review":
                inbox.append({"kind": "brain",
                              "messages": [dict(r) for r in ev["snapshot"]["rows"]]})
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1][0], "PINNED STANDING")

    def _restore_loop(self, orig_stream, orig_tool):
        agent.engine.stream_chat = orig_stream
        agent.call_tool = orig_tool

    def test_a_cancel_during_a_review_ends_the_turn_without_sending(self):
        sent = []

        def fake(msgs, **k):
            sent.append(msgs)
            return iter([{"type": "text", "delta": "no"}, {"type": "done", "model": None}])
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        stop = threading.Event()
        inbox = []
        state = {"mode": "hold", "pins": {}, "muted": set(), "record": RECORD}
        try:
            msgs_in, src = self._turn()
            gen = agent.run_turn(msgs_in,
                                 project=None, ref="p/m", max_steps=2, stop=stop,
                                 brain=inbox, brain_state=state, brain_src=src)
            first = next(gen)
            self.assertEqual(first["type"], "brain_review")
            stop.set()
            rest = list(gen)
        finally:
            agent.engine.stream_chat = orig_stream
        self.assertEqual(sent, [], "a cancelled review must not send anything")
        self.assertTrue(any(e.get("status") == "cancelled" or e.get("type") == "done"
                            for e in rest), rest)


class TheRoutes(IsolatedTurn):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from backend.main import app
        from backend import store
        self.store = store
        self.client = TestClient(app)
        rec = store.create("brain route", "p/m", None)
        self.sid = rec["id"]

    def test_mode_round_trips_and_is_validated(self):
        r = self.client.post(f"/api/brain/{self.sid}", json={"mode": "hold"})
        self.assertTrue(r.json()["ok"], r.text)
        self.assertEqual(self.client.get(f"/api/brain/{self.sid}").json()["mode"], "hold")
        r = self.client.post(f"/api/brain/{self.sid}", json={"mode": "yes please"})
        self.assertFalse(r.json()["ok"])

    def test_the_view_is_the_live_transcript_not_a_stored_copy(self):
        # Nothing is written for the panel to read back: the rows come from the
        # record as it stands, so they cannot drift from it.
        from backend import store
        rec = store.get(self.sid)
        rec["messages"] = [{"mid": "q1", "role": "user", "content": "the live question"}]
        store.save(rec)
        body = self.client.get(f"/api/brain/{self.sid}").json()
        rows = body["view"]["rows"]
        self.assertIn("the live question", [r["content"] for r in rows])
        self.assertIn("q1", [r["src"] for r in rows])
        fresh = store.get(self.sid)
        self.assertNotIn("brain_log", fresh,
                         "a panel view must not leave a copy behind in the record")

    def test_a_held_call_is_reported_as_held(self):
        body = self.client.get(f"/api/brain/{self.sid}").json()
        self.assertFalse(body["held"], "no turn is running, so nothing is held")

    def test_disarming_drops_the_pins(self):
        store = self.store
        rec = store.get(self.sid)
        rec["brain"] = "hold"
        rec["brain_pins"] = {"standing": "mine"}
        rec["brain_muted"] = ["guidance"]
        store.save(rec)
        r = self.client.post(f"/api/brain/{self.sid}", json={"mode": "off"})
        self.assertTrue(r.json()["ok"])
        fresh = store.get(self.sid)
        self.assertNotIn("brain_pins", fresh)
        self.assertNotIn("brain_muted", fresh)

    def test_an_unknown_session_is_refused(self):
        r = self.client.get("/api/brain/does-not-exist")
        self.assertFalse(r.json().get("ok"), r.text[:200])


class TheWritesReachTheRecord(IsolatedTurn):
    def test_a_write_and_a_pin_are_saved_together(self):
        from backend import session_runtime

        rec = {"id": "s", "messages": [
            {"mid": "x1", "role": "user", "content": "first"},
            {"mid": "x2", "role": "assistant", "content": "second"},
        ]}
        session_runtime._apply_brain_edits(
            rec, [{"mid": "x2", "content": "corrected"}],
            {"standing": "You are Tacit. Be brief."}, ["guidance"])
        self.assertEqual(rec["messages"][1]["content"], "corrected")
        self.assertEqual(rec["brain_pins"]["standing"], "You are Tacit. Be brief.")
        self.assertEqual(rec["brain_muted"], ["guidance"])

    def test_an_unknown_identity_changes_nothing(self):
        # The row the reviewer saw is gone (compacted, deleted). Writing by
        # position instead would land the edit on an unrelated message.
        from backend import session_runtime
        rec = {"id": "s", "messages": [{"mid": "a", "role": "user", "content": "only"}]}
        session_runtime._apply_brain_edits(rec, [{"mid": "zz", "content": "x"}], {}, [])
        self.assertEqual(rec["messages"][0]["content"], "only")

    def test_a_delete_by_identity_removes_that_row_only(self):
        from backend import session_runtime
        rec = {"id": "s", "messages": [
            {"mid": "a", "role": "user", "content": "keep"},
            {"mid": "b", "role": "user", "content": "drop"}]}
        session_runtime._apply_brain_edits(rec, [{"mid": "b", "delete": True}], {}, [])
        self.assertEqual([m["mid"] for m in rec["messages"]], ["a"])

    def test_a_legacy_row_without_an_id_falls_back_to_position(self):
        from backend import session_runtime
        rec = {"id": "s", "messages": [{"role": "user", "content": "old"}]}
        session_runtime._apply_brain_edits(rec, [{"index": 0, "content": "fixed"}], {}, [])
        self.assertEqual(rec["messages"][0]["content"], "fixed")

    def test_a_pin_survives_into_the_next_turns_prompt(self):
        # The pin is applied where the prompt is built, so the edit is not
        # overwritten by the block the harness generates next turn.
        from backend import session_runtime
        rec = {"id": "s", "messages": [{"role": "user", "content": "go"}],
               "brain": "review", "brain_pins": {"standing": "PINNED PROMPT"}}
        store_stub = rec
        pins = session_runtime._brain_pins(store_stub)
        self.assertEqual(pins["standing"], "PINNED PROMPT")


class LiveViewLabels(unittest.TestCase):
    """The panel must say what a row IS, from the transcript's own structure."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        config.HOME = home
        for k in self._keys:
            target = home / Path(self._orig[k]).name
            setattr(config, k, target)
            if k.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        config.ensure_home()
        config.save_registry({"default": "p/m", "providers": {
            "p": {"baseUrl": "http://x", "apiKey": "k",
                  "models": [{"id": "m", "contextWindow": 100000}]}}})

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def test_a_user_message_in_the_second_position_is_not_project_instructions(self):
        # The exact failure the live panel showed: "Hello, test" sat at index 1
        # behind the standing prompt and was labelled as the project block.
        wire = [{"role": "system", "content": "You are Tacit..."},
                {"role": "user", "content": "Hello, test"},
                {"role": "assistant", "content": "Hi!"}]
        src = {id(wire[0]): None, id(wire[1]): "m-a", id(wire[2]): "m-b"}
        kinds, out = brain.labels(wire, src, {})
        self.assertEqual(kinds, ["standing", "stored", "stored"])
        self.assertEqual(out, [None, "m-a", "m-b"])

    def test_a_real_project_block_is_still_named_as_one(self):
        wire = [{"role": "system", "content": "You are Tacit..."},
                {"role": "system", "content": "Working project: C:/x"},
                {"role": "user", "content": "hello"}]
        src = {id(r): None for r in wire[:2]}
        src[id(wire[2])] = "m-a"
        kinds, _ = brain.labels(wire, src, {})
        self.assertEqual(kinds, ["standing", "instructions", "stored"])

    def test_a_row_written_before_record_ids_is_still_a_record_row(self):
        # Legacy sessions have no `mid`. They must read as transcript rows, with a
        # positional handle, and not as blocks the harness generated.
        rows = [{"role": "user", "content": "hi, test"},
                {"role": "assistant", "content": "hello", "tools": [
                    {"id": "c1", "name": "run_shell", "result": "ok"}]}]
        hist, hist_src = [], []
        out = agent.transcript_messages(rows, src_out=hist_src)
        self.assertEqual(hist_src, ["i:0", "i:1", "i:1#c1"])
        kinds, srcs = brain.labels(out, {id(r): s for r, s in zip(out, hist_src)}, {})
        self.assertEqual(kinds, ["stored", "stored", "stored"])
        self.assertNotIn("injected", kinds)

    def test_an_edit_to_a_legacy_row_finds_the_right_one(self):
        snap = brain.view(
            wire=[{"role": "user", "content": "hi, test"},
                  {"role": "assistant", "content": "old answer"}],
            kinds=["stored", "stored"], src=["i:0", "i:1"], tools=[], ref="p/m")
        edited = [dict(r) for r in snap["rows"]]
        edited[1]["content"] = "corrected answer"
        res = brain.patch(snapshot=snap, edited=edited,
                          record=[{"role": "user", "content": "hi, test"},
                                  {"role": "assistant", "content": "old answer"}])
        self.assertEqual(res["writes"], [{"mid": "i:1", "content": "corrected answer"}])
        self.assertFalse(res["errors"], res["errors"])

    def test_the_parent_applies_a_legacy_positional_write(self):
        from backend import session_runtime
        rec = {"id": "s", "messages": [{"role": "user", "content": "a"},
                                       {"role": "assistant", "content": "b"}]}
        session_runtime._apply_brain_edits(rec, [{"mid": "i:1", "content": "fixed"}], {}, [])
        self.assertEqual(rec["messages"][1]["content"], "fixed")
        self.assertEqual(rec["messages"][0]["content"], "a")


if __name__ == "__main__":
    unittest.main()
