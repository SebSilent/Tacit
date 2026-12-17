"""The desk runtime (the last seam): desk-composed requests, directive
execution, and the paging loop.

Pinned behaviour: an overflow raises rather than falling back silently; the
model's FOCUS pages INTO the next desk (and the queue is consumed); ASK
answers land in SCRATCH as ASK-ANSWER lines; SAVE/PIN directives ride the
same pipeline as delta ops (verdicts are one surface); an omitted DELTA is a
legal no-op with no rejection row.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, desk_compiler, desk_runtime, mind_store, tokens  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class DeskRuntimeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        home = Path(self._tmp.name) / "home"
        home.mkdir(parents=True, exist_ok=True)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self.mind = mind_store.create()["mind_id"]
        self.mind_store_events = mind_store.event_count(self.mind)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    # ── request assembly ─────────────────────────────────────────────────
    def test_build_request_shapes_variant_messages_with_paging(self):
        mind_store.memory_add(self.mind, tier="L1", kind="fact",
                              text="the pool grew to sixteen", salience=2.0,
                              source_event="src/t1")
        desk_runtime.add_pending_expansion(self.mind, "mem:does-not-exist")
        r = desk_runtime.build_request(self.mind, "task-1", "run the check",
                                       window=24000)
        self.assertEqual(r["messages"][0]["role"], "system")
        # variant B default for the 27b profile: percept as the user row
        self.assertIn("run the check",
                      [m["content"] for m in r["messages"] if m["role"] == "user"])
        # the queued page is honoured: unavailable paged refs get the note
        self.assertIn("STUBS-UNAVAILABLE mem:does-not-exist (paged; not found)",
                      r["desk"]["sections"]["EXPANDED_MEMORY"])
        # consumed after compile
        self.assertEqual(desk_runtime.pending_expansions(self.mind), [])
        # a real ref pages into the next desk
        item = mind_store.memory_add(self.mind, tier="L1", kind="fact",
                                     text="pin follow-up content", salience=3.0,
                                     source_event="src/t2")
        desk_runtime.add_pending_expansion(self.mind, f"mem:{item['item_id']}")
        r2 = desk_runtime.build_request(self.mind, "task-1", "run the check",
                                        window=24000)
        self.assertIn("pin follow-up content",
                      r2["desk"]["sections"]["EXPANDED_MEMORY"])
        self.assertEqual(desk_runtime.pending_expansions(self.mind), [])

    def test_overflow_raises_for_the_caller_to_fall_back(self):
        with self.assertRaises(desk_compiler.DeskOverflow):
            desk_runtime.build_request(self.mind, "t", "go", window=200)

    # ── directive execution ──────────────────────────────────────────────
    def test_focus_pages_and_consumes_the_queue(self):
        item = mind_store.memory_add(self.mind, tier="L2", kind="fact",
                                     text="the secret handshake is 'blue'",
                                     salience=1.0, source_event="src/x")
        ref = f"mem:{item['item_id']}"
        r = desk_runtime.process_reply(
            self.mind, "[DIRECTIVES]\nFOCUS " + ref + " DEPTH full\n[/DIRECTIVES]")
        row = r["directives"][0]
        self.assertEqual(row["verb"], "FOCUS")
        self.assertTrue(row["ok"])
        self.assertEqual(row["block"].count("blue"), 1)
        # the page rode into the next desk's queue and gets honoured there
        self.assertEqual(r["expansions"], [{"ref": ref, "depth": "full"}])
        self.assertEqual(desk_runtime.pending_expansions(self.mind),
                         [[ref, "full"]])

    def test_ask_lands_in_scratch_as_ask_answer_lines(self):
        mind_store.memory_add(self.mind, tier="L1", kind="fact",
                              text="the migration finished at dawn",
                              salience=3.0, source_event="src/dawn")
        r = desk_runtime.process_reply(
            self.mind, "[DIRECTIVES]\nASK what time did the migration finish?\n"
                       "[/DIRECTIVES]")
        row = r["directives"][0]
        self.assertEqual(row["verb"], "ASK")
        self.assertTrue(row["ok"])
        self.assertIn("migration", row["answer"])
        with mind_store._Conn(self.mind) as con:
            stored = con.execute("SELECT value FROM scratch WHERE key=?",
                                 ("ask." + row["answer_id"],)).fetchone()[0]
        self.assertIn("migration", stored, "ASK-ANSWER lines persist in scratch")

    def test_wake_is_denied_without_execution(self):
        r = desk_runtime.process_reply(
            self.mind, "[DIRECTIVES]\nWAKE engram-1\n[/DIRECTIVES]")
        row = r["directives"][0]
        self.assertTrue(row["denied"])
        self.assertEqual(row["reason"], "WAKE-DENIED neural-memory-unavailable-v1")

    def test_save_directive_rides_the_commit_pipeline(self):
        r = desk_runtime.process_reply(
            self.mind, "[DIRECTIVES]\nSAVE pool.notes TIER L2 BODY the pool is 16 and held\n"
                       "[/DIRECTIVES]" + "\n")
        row = r["directives"][0]
        self.assertTrue(row["ok"], f"verdict: {row}")
        self.assertEqual(row["verdict"], "accepted")
        self.assertIsNotNone(mind_store.ledger_get(self.mind, "save.pool.notes"))
        # the rejected surface stays empty for an accepted write
        verdicts = mind_store.recent_commit_verdicts(self.mind)
        self.assertTrue(all(v["kind"] == "commit" for v in verdicts))

    def test_omitted_delta_is_a_legal_noop_with_no_rejection(self):
        before_rejections = len(mind_store.recent_commit_verdicts(
            self.mind, limit=50))
        # a reply with directives but NO delta block and no violations
        r = desk_runtime.process_reply(
            self.mind, "[DIRECTIVES]\nASK anything else?\n[/DIRECTIVES]",
            state_revision=0)
        self.assertEqual(r["delta"]["verdict"], "none")
        after = mind_store.recent_commit_verdicts(self.mind, limit=50)
        self.assertEqual(len(after), before_rejections,
                         "an omitted block must not file a rejection")

    def test_broken_delta_still_files_an_inspectable_rejection(self):
        r = desk_runtime.process_reply(
            self.mind, '[DELTA]\n{"base_revision":"9","ops":[{"op":"save",'
                       '"key":"x.x","tier":"L1","body":"v"}]}\n[/DELTA]')
        self.assertFalse(r["delta"]["ok"])
        # the store files the same duty the parse counted: a base that does
        # not match the desk's revision is stale at commit time
        self.assertEqual(r["delta"]["reason"], "stale_revision")
        self.assertTrue(any(v["kind"] == "rejection" for v in
                            mind_store.recent_commit_verdicts(self.mind)))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
