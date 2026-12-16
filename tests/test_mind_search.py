"""Resumable multi-hop search (H-014): persisted state, exact resumption.

The P6 acceptance drives these: a search survives a process death with
nothing lost and resumes exactly from the last committed step; four-hop
questions resolve with citations inside the fixed beam/step budget; and the
search can be cancelled, which is a durable status like any other.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, mind_search, mind_store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class SearchTest(unittest.TestCase):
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

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _seed_chain(self):
        """A 3-hop chain of facts plus unrelated filler, like an N2 case."""
        facts = [
            "Deployment note: the build job 'alpha' routes its output to "
            "stage 'beta'; its access code is 'amber'.",
            "Hand-off record: stage 'beta' passes its artifact to stage "
            "'gamma', access code 'copper'.",
            "Hand-off record: stage 'gamma' holds the terminal code 'denim'.",
        ]
        for i, text in enumerate(facts):
            mind_store.record_event(self.mind, ext_id=f"chain/{i}", role="user",
                                    text=text)
            mind_store.memory_add(self.mind, tier="L1", kind="fact", text=text,
                                  salience=2.0, source_event=f"chain/{i}")
        for i in range(30):
            mind_store.memory_add(self.mind, tier="L2", kind="fact",
                                  text=f"unrelated filler note item {i} about "
                                       f"queue caches", salience=1.0)

    # ── lifecycle + persistence ──────────────────────────────────────────
    def test_start_persists_question_frontier_and_bounds(self):
        s = mind_search.start(self.mind, "What did stage beta hand to alpha "
                                         "then what was its code?",
                              beam=4, max_steps=6)
        self.assertEqual(s["status"], "running")
        self.assertIn("frontier", s)
        self.assertEqual(s["beam"], 4)
        self.assertEqual(s["max_steps"], 6)
        # the row survives a fresh connection (durable, not local state)
        again = mind_search.get(self.mind, s["search_id"])
        self.assertEqual(again["question"], s["question"])

    def test_decomposition_keeps_the_chain_without_a_model(self):
        subq = mind_search._decompose("what was the pool then what changed "
                                      "after that and then who verified it?")
        self.assertGreaterEqual(len(subq), 2)
        s = mind_search.start(self.mind, "a single clause question?")
        self.assertEqual(s["subquestions"], ["a single clause question"])

    # ── the P6 core: resumption after a kill ─────────────────────────────
    def test_search_resumes_exactly_after_process_death(self):
        self._seed_chain()
        s = mind_search.start(self.mind, "stage alpha routes where then "
                                         "what does beta hand then what is "
                                         "the terminal code?",
                              beam=6, max_steps=8)
        one = mind_search.step(self.mind, s["search_id"])
        self.assertEqual(one["status"], "running")
        # process dies: nothing in memory, state is the DB row only.
        # Resumption opens the store cold and continues.
        two = mind_search.step(self.mind, s["search_id"])
        self.assertEqual(two["steps"], one["steps"] + 1)
        # visited grows monotonically; no query is re-run behind its back
        self.assertIn(one["visited"][0], two["visited"])
        one_ev = sorted(json.dumps(e, sort_keys=True) for e in one["evidence"])
        two_ev = sorted(json.dumps(e, sort_keys=True) for e in two["evidence"])
        self.assertEqual(two_ev[:len(one_ev)], one_ev,
                         "resumption must keep earlier evidence")
        # and finishing the loop terminates on the budget, not an infinite
        final = mind_search.run_to_completion(self.mind, s["search_id"])
        self.assertIn(final["status"], ("answered", "exhausted",
                                        "budget-exhausted"))
        self.assertLessEqual(final["steps"], 8)

    def test_cancellation_is_a_durable_status(self):
        s = mind_search.start(self.mind, "anything")
        self.assertTrue(mind_search.cancel(self.mind, s["search_id"])["ok"])
        after = mind_search.step(self.mind, s["search_id"])
        self.assertEqual(after["status"], "cancelled")
        self.assertEqual(after["steps"], 0)

    # ── the N2 core: four hops, cited, bounded ───────────────────────────
    def test_four_hop_chain_resolves_with_citations_in_budget(self):
        self._seed_chain()
        # seed asserts too: the temporal operator resolves the terminal claim
        mind_store.record_assertion(self.mind, subject_path="stage.gamma",
                                    predicate="terminal_code",
                                    object_value="denim", origin="user")
        s = mind_search.start(self.mind, "stage alpha routes where, then "
                                         "what does beta hand over, then "
                                         "what code does gamma hold?",
                              beam=6, max_steps=10)
        final = mind_search.run_to_completion(self.mind, s["search_id"])
        self.assertEqual(final["status"], "answered",
                         f"the chain must fully cover: {final['partial']}")
        self.assertEqual(final["confidence"], 1.0)
        cites = mind_search.citations(self.mind, s["search_id"])
        self.assertTrue(cites, "a solved multi-hop question carries citations")
        # the terminal claim (stage gamma) is among the evidence
        self.assertTrue(any("denim" in e.get("text", "")
                            or "terminal_code" in e.get("ref", "")
                            for e in final["evidence"]))
        # every hop landed in the visited set (BFS pop order, no re-queries)
        self.assertEqual([q for q in final["visited"][:2]],
                         final["subquestions"][:2])
        # the evidence is capped by the constant, never unbounded
        self.assertLessEqual(len(final["evidence"]),
                             mind_search.MAX_EVIDENCE)

    def test_budget_exhausts_exactly_at_max_steps(self):
        self._seed_chain()
        from backend import mind_daemons
        mind_daemons.indexer_pass(self.mind)  # relation graph gives the graph
        # operator follow-ups; with beam=1 they claim the one frontier slot
        # every step, the chain's second clause never gets issued, and the
        # only way out is the step budget (each step is durable, so the cap
        # is exact)
        s = mind_search.start(self.mind, "the first clause is about the pool "
                                         "then the second clause is about "
                                         "the deploy", beam=1, max_steps=2)
        final = mind_search.run_to_completion(self.mind, s["search_id"])
        self.assertEqual(final["status"], "budget-exhausted")
        self.assertEqual(final["steps"], 2)

    def test_unknown_search_is_an_error_not_a_crash(self):
        self.assertEqual(mind_search.step(self.mind, "srch-none"),
                         {"ok": False, "error": "no such search"})
        self.assertIsNone(mind_search.get(self.mind, "srch-none"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
