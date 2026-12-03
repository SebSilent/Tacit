"""Brain Surgeon: the wire transcript, shown as the session and edited as itself.

`view` describes the rows a call is built from. A panel showing a reconstruction
would be worse than no panel, so the view is assembled the way a turn assembles it,
and the test drives a real turn and compares the two.

An edit is a write to the session. The panel's premise is that the transcript is the
source of truth: if the edit died with the request, the next turn would rebuild the
old text and the person would be gaslit. So `write_transcript` puts it in the record
and hands the running turn the same list, in that order.

Rows are addressed by identity, never position. A stored row carries its `mid`, a
generated block carries its kind, and an identity that matches nothing is refused
rather than applied to whatever row happens to sit in that place now.

An edit of a generated block is a pin, not a message. The standing prompt and the
guidance block are rebuilt from settings, so pinning is the only honest way to make
"I changed that sentence" outlive the step that showed it.

A refused edit changes nothing and says why. A stored row that owns tool calls cannot
change role or vanish from here without orphaning results the provider rejects, and
an interface that applied half an edit quietly would be a second bug wearing the
fix's clothes.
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


class TheLoopTakesTheTranscript(IsolatedTurn):
    """The turn does not stop for the panel, and does not report to it either.

    An edit is a write to the record that also lands in the running loop, so what
    these tests hold is the direction of that: the loop accepts a list, applies it at
    the top of its next step, and emits nothing about it. A gate, a snapshot or an
    event on this path would mean the loop had its own idea of the transcript.
    """

    def setUp(self):
        super().setUp()

    @staticmethod
    def _msgs(second="go"):
        return [{"role": "system", "content": "standing"},
                {"role": "user", "content": second}]

    def _drive(self, inbox=None, state=None, second="go", steps=3, tool=None):
        sent = []

        def fake(msgs, **k):
            sent.append([m["content"] for m in msgs])
            if tool and len(sent) == 1:
                return iter([{"type": "tool_calls", "calls": tool},
                             {"type": "done", "model": None, "finish": "stop"}])
            return iter([{"type": "text", "delta": "the answer"},
                         {"type": "done", "model": None, "finish": "stop"}])
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        agent.engine.stream_chat = fake
        agent.call_tool = lambda *a, **kw: iter([])
        inbox = inbox if inbox is not None else []
        state = state if state is not None else {"pins": {}, "muted": set(), "record": RECORD}
        try:
            events = list(agent.run_turn(self._msgs(second), project=None, ref="p/m",
                                         max_steps=steps, brain=inbox, brain_state=state))
        finally:
            agent.engine.stream_chat = orig_stream
            agent.call_tool = orig_tool
        return events, sent

    def test_an_idle_panel_costs_the_loop_nothing(self):
        # No mode to arm, so there is no path where the transcript is walked for a
        # view: an empty inbox must run exactly like Brain Surgeon does not exist.
        events, sent = self._drive()
        self.assertEqual(len(sent), 1)
        self.assertEqual([], [e for e in events if "brain" in str(e.get("type", ""))])
        self.assertTrue(any(e.get("type") == "done" for e in events))

    def test_an_edit_lands_on_the_next_step(self):
        # The parent wrote the record and handed the list down. Step two is built
        # from it, which is the entire feature measured at the loop.
        calls = [{"id": "z", "name": "read_file", "arguments": "{\"path\":\"a\"}"}]
        inbox = [{"kind": "brain", "live": [
            {"role": "system", "content": "EDITED STANDING"},
            {"role": "user", "content": "go"}]}]
        events, sent = self._drive(inbox=inbox, steps=3, tool=calls)
        self.assertEqual(len(sent), 2, [e.get("type") for e in events])
        self.assertEqual(sent[1][0], "EDITED STANDING")

    def test_a_pin_replaces_the_block_the_loop_builds(self):
        # `guidance` is composed per step inside the loop, so this is the block a pin
        # has to reach. (The standing prompt is composed by the parent, which applies
        # its own pin before the turn ever starts - see session_runtime.)
        state = {"pins": {"guidance": "PINNED GUIDANCE"}, "muted": set(), "record": []}
        _events, sent = self._drive(state=state)
        self.assertEqual(sent[0][2], "PINNED GUIDANCE")

    def test_a_muted_block_is_not_injected(self):
        state = {"pins": {}, "muted": {"guidance"}, "record": []}
        _events, sent = self._drive(state=state)
        self.assertEqual(sent[0], ["standing", "go"])

    def test_an_edit_that_arrives_mid_turn_carries_its_pins(self):
        # The panel writes once; the record and this turn's later steps both follow,
        # including a block the person overrode while the turn was running.
        calls = [{"id": "z", "name": "read_file", "arguments": "{\"path\":\"a\"}"}]
        inbox = [{"kind": "brain",
                  "live": [{"role": "system", "content": "standing"},
                           {"role": "user", "content": "go"}],
                  "pins": {"guidance": "PINNED MIDTURN"}}]
        _events, sent = self._drive(inbox=inbox, steps=3, tool=calls)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1][-1], "PINNED MIDTURN")

    def test_the_loop_reports_no_transcript(self):
        events, _sent = self._drive(second="whatever")
        kinds = [e.get("type") for e in events]
        for dead in ("brain_review", "brain_store", "brain_state"):
            self.assertNotIn(dead, kinds, f"{dead} would mean the loop owns a copy")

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
        self.assertNotIn("brain_held", fresh,
                         "a view is not a thing to store")

    def test_the_view_carries_no_switch(self):
        # There is nothing to arm: the transcript is the session, and an interface
        # field offering "off" would be an offer to stop being the session.
        body = self.client.get(f"/api/brain/{self.sid}").json()
        self.assertNotIn("mode", body)
        self.assertIn("running", body, "the panel needs to know a turn is streaming")
        self.assertFalse(body["running"])

    def test_the_view_identifies_its_rows_and_fingerprints_them(self):
        from backend import store
        rec = store.get(self.sid)
        rec["messages"] = [{"mid": "q1", "role": "user", "content": "one"},
                           {"mid": "q2", "role": "assistant", "content": "two"}]
        store.save(rec)
        view = self.client.get(f"/api/brain/{self.sid}").json()["view"]
        self.assertTrue(view["stamp"], "a save without a stamp could delete unseen rows")
        keys = [r["key"] for r in view["rows"]]
        self.assertEqual(keys[0], "#standing", "the prompt the harness writes names itself")
        self.assertEqual(keys[-2:], ["q1", "q2"], "record rows name the row behind them")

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


class ThePanelWritesTheSession(TheRoutes):
    """The claim the feature is built on: this panel edits the session itself.

    Not a copy that gets adopted, not a rewrite event the main window has to
    interpret: the record changes, and everything reading the record sees it.
    """

    def _seed(self):
        from backend import store
        rec = store.get(self.sid)
        rec["messages"] = [
            {"mid": "m-a", "role": "user", "content": "the first question"},
            {"mid": "m-b", "role": "assistant", "content": "the first answer",
             "tools": [{"id": "c1", "name": "read_file", "result": "body"}]},
            {"mid": "m-c", "role": "user", "content": "and then?"},
        ]
        store.save(rec)
        view = self.client.get(f"/api/brain/{self.sid}").json()["view"]
        self.stamp = view["stamp"]
        return view["rows"]

    def _write(self, rows, stamp=None):
        # What the panel actually sends: the rows as it shows them, plus the stamp
        # of the view they came from.
        return self.client.put(f"/api/brain/{self.sid}",
                               json={"messages": rows,
                                     "stamp": self.stamp if stamp is None else stamp}).json()

    def test_saving_the_document_rewrites_the_record(self):
        from backend import store
        rows = [dict(r) for r in self._seed()]
        next(r for r in rows if r["src"] == "m-a")["content"] = "a better question"
        out = self._write(rows)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["writes"], 1)
        rec = store.get(self.sid)
        self.assertEqual(rec["messages"][0]["content"], "a better question")
        self.assertEqual(rec["messages"][0]["mid"], "m-a",
                         "an edit must not cost a row its identity")

    def test_the_record_rows_the_panel_never_touched_survive_intact(self):
        # Tool results and their ids are the spine of a transcript: a panel that
        # rewrote the whole list from text alone would orphan them.
        from backend import store
        rows = [dict(r) for r in self._seed()]
        next(r for r in rows if r["src"] == "m-a")["content"] = "changed"
        self._write(rows)
        kept = store.get(self.sid)["messages"][1]
        self.assertEqual(kept["content"], "the first answer")
        self.assertEqual(kept["tools"][0]["id"], "c1")
        self.assertEqual(kept["tools"][0]["result"], "body")

    def test_a_deleted_row_is_deleted_from_the_session(self):
        from backend import store
        rows = [dict(r) for r in self._seed() if r["src"] != "m-c"]
        out = self._write(rows)
        self.assertTrue(out["ok"], out)
        self.assertEqual([m["mid"] for m in store.get(self.sid)["messages"]],
                         ["m-a", "m-b"])

    def test_an_unknown_identity_refuses_the_whole_write(self):
        # A stale panel (the session moved on underneath it) must not write text
        # onto a row that happens to sit where the old one did.
        from backend import store
        rows = [dict(r) for r in self._seed()]
        rows[0]["key"] = rows[0]["src"] = "m-gone"
        out = self._write(rows)
        self.assertFalse(out["ok"])
        self.assertIn("m-gone", out["error"])
        self.assertEqual(store.get(self.sid)["messages"][0]["content"],
                         "the first question")

    def test_a_role_change_is_refused(self):
        rows = [dict(r) for r in self._seed()]
        next(r for r in rows if r["src"] == "m-a")["role"] = "assistant"
        out = self._write(rows)
        self.assertFalse(out["ok"])

    def test_a_generated_block_can_be_named_by_kind(self):
        # Plain text marks a block `[[system #standing]]`. That name is the only
        # handle it has, and an unknown one must be refused, not pinned into a block
        # that does not exist.
        rows = [dict(r) for r in self._seed()]
        head = next(r for r in rows if r["kind"] == "standing")
        self.assertEqual(head["key"], "#standing")
        head["key"] = "#nonsense"
        head["content"] = "x"
        out = self._write(rows)
        self.assertFalse(out["ok"])

    def test_saving_against_a_moved_transcript_is_refused(self):
        # Two panels open, one saves, the other saves too: the second must not
        # silently delete the row the first one added.
        from backend import store
        rows = [dict(r) for r in self._seed()]
        rec = store.get(self.sid)
        rec["messages"].append({"mid": "m-d", "role": "user", "content": "someone else's turn"})
        store.save(rec)
        out = self._write(rows)
        self.assertFalse(out["ok"])
        self.assertIn("reload", out["error"])
        self.assertEqual(len(store.get(self.sid)["messages"]), 4)

    def test_editing_a_generated_block_pins_it_instead_of_storing_it(self):
        # The standing prompt is not in the record, so "write it back" has no row to
        # land on. Pinning is the honest answer, and the record must not gain a
        # fake message to make the UI's life easier.
        from backend import store
        rows = [dict(r) for r in self._seed()]
        head = next(r for r in rows if r["kind"] == "standing")
        head["content"] = "MY standing prompt"
        out = self._write(rows)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["pins"], ["standing"])
        rec = store.get(self.sid)
        self.assertEqual(rec["brain_pins"]["standing"], "MY standing prompt")
        self.assertNotIn("MY standing prompt",
                         " ".join(m.get("content", "") for m in rec["messages"]))

    def test_the_write_says_whether_a_running_call_took_it(self):
        # `live` distinguishes "saved" from "saved and this turn is now using it",
        # which is the difference the panel has to be honest about.
        out = self._write([dict(r) for r in self._seed()])
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["live"], "no turn is running to take it")

    def test_the_written_view_is_what_the_next_turn_is_built_from(self):
        # The end of the chain: the panel writes, and the transcript the following
        # turn would send carries the new text rather than the old.
        from backend import session_runtime
        rows = [dict(r) for r in self._seed()]
        next(r for r in rows if r["src"] == "m-a")["content"] = "rewritten question"
        self._write(rows)
        view = session_runtime._live_view(self.store.get(self.sid))
        self.assertIn("rewritten question", [r["content"] for r in view["rows"]])


class ThereIsNoSwitch(unittest.TestCase):
    """The panel has no on/off, and nothing may quietly re-add one.

    This is the design decision the feature rests on: the transcript is the session,
    so a switch in front of it would mean the session is not the session unless
    someone remembered to turn it on. Every one of these assertions is that sentence
    written as a test.
    """

    def test_the_backend_offers_no_mode(self):
        from backend import brain, session_runtime
        for name in ("normalize", "mode_of", "brain_set_mode", "brain_pass"):
            self.assertFalse(hasattr(brain, name), f"brain.{name} is a switch")
            self.assertFalse(hasattr(session_runtime, name),
                             f"session_runtime.{name} is a switch")
        self.assertFalse(hasattr(brain, "MODES"))
        self.assertFalse(hasattr(config, "brain_wait_s"),
                         "a wait is only needed by a gate that blocks")

    def test_no_route_or_command_takes_a_mode(self):
        import inspect
        from backend.routers import api, chat
        self.assertNotIn("mode", inspect.getsource(api.brain_write))
        self.assertNotIn("brain_set_mode", inspect.getsource(chat))
        self.assertIn("write_transcript", inspect.getsource(api.brain_write))

    def test_the_interface_has_no_mode_control(self):
        html = Path(__file__).resolve().parent.parent / "static" / "index.html"
        page = html.read_text(encoding="utf-8")
        self.assertNotIn('id="brainMode"', page)
        self.assertNotIn('id="brainPass"', page)
        js = (html.parent / "brain.js").read_text(encoding="utf-8")
        self.assertNotIn("brainMode", js)
        self.assertIn('id="brainView"', page)

    def test_a_write_reaches_every_window_on_the_session(self):
        # The panel saves over REST and the redraw arrives on the socket: one write,
        # every window following the same record.
        from fastapi.testclient import TestClient
        from backend import store, turn_bus
        from backend.main import app
        seen = []
        orig = turn_bus.publish

        def spy(sid, msg):
            seen.append(msg)
            return orig(sid, msg)
        turn_bus.publish = spy
        self.addCleanup(setattr, turn_bus, "publish", orig)
        client = TestClient(app)
        rec = store.create("brain bus", "p/m", None)
        rec["messages"] = [{"mid": "b1", "role": "user", "content": "before"}]
        store.save(rec)
        view = client.get(f"/api/brain/{rec['id']}").json()["view"]
        rows = [dict(r) for r in view["rows"]]
        next(r for r in rows if r["key"] == "b1")["content"] = "after"
        out = client.put(f"/api/brain/{rec['id']}",
                         json={"messages": rows, "stamp": view["stamp"]}).json()
        self.assertTrue(out["ok"], out)
        written = [m for m in seen if m.get("type") == "brain_written"]
        self.assertEqual(len(written), 1, seen)
        self.assertEqual(store.get(rec["id"])["messages"][0]["content"], "after")
        self.assertEqual(written[0]["messages"][0]["content"], "after")


class ThePanelShowsOneBodyPerRow(unittest.TestCase):
    """The styling is part of the claim, not decoration.

    A block that renders its text and also shows an input holding the same text is
    the duplication this panel exists to remove, and it happened: the rules that hide
    the field were never written, so both faces showed at once. These assertions are
    the ones that would have caught it.
    """

    def setUp(self):
        root = Path(__file__).resolve().parent.parent
        self.css = (root / "static" / "style.css").read_text(encoding="utf-8")
        self.js = (root / "static" / "brain.js").read_text(encoding="utf-8")
        self.html = (root / "static" / "index.html").read_text(encoding="utf-8")

    def test_the_field_is_hidden_until_the_row_is_being_edited(self):
        self.assertRegex(self.css, r"\.br-edit \{ display: none;")
        self.assertRegex(self.css, r"\.br-row\.editing \.br-edit \{ display: block; \}")
        self.assertRegex(self.css, r"\.br-row\.editing \.br-view \{ display: none; \}")

    def test_saving_and_resetting_are_always_available(self):
        # The footer used to hide its buttons outside a held call. There is no held
        # call any more, and a session can always be written, so the buttons stay.
        self.assertNotIn(".brain-foot button { display: none; }", self.css)
        self.assertIn('id="brainSave"', self.html)
        self.assertIn('id="brainRevert"', self.html)
        self.assertIn(">reset</button>", self.html)

    def test_a_block_is_edited_where_it_stands(self):
        # Clicking the rendered body opens the field in the same row, and leaving it
        # renders the edit back: no second pane, no separate editor per block.
        self.assertIn("row.classList.add('editing')", self.js)
        self.assertIn("row.classList.remove('editing')", self.js)
        self.assertIn("view.innerHTML = renderBody(ta.value)", self.js)

    def test_a_repaint_does_not_steal_the_caret(self):
        # Ticks arrive many times a second while a turn streams; rebuilding the list
        # under a focused field would make the panel impossible to type into.
        self.assertIn("function typing()", self.js)
        self.assertIn("if (typing() && list.children.length)", self.js)

    def test_the_plain_document_is_one_field(self):
        self.assertIn('class="br-doc"', self.js)
        self.assertNotIn("br-pass", self.js)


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
