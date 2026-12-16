"""Parliament mode (H-015): read-only workers, adversarial verifier,
evidence-keyed synthesis — with the P6 honesty rules pinned.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, mind_parliament, mind_store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class ParliamentTest(unittest.TestCase):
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

    def _seed_contention(self):
        """Facts an adversarial verifier can catch."""
        mind_store.record_event(self.mind, ext_id="chain/0", role="user",
                                text="The pool starts at 8.")
        a = mind_store.record_assertion(self.mind, subject_path="pool.size",
                                        predicate="value", object_value="8",
                                        origin="user")
        mind_store.supersede_assertion(self.mind, a["assertion"]["assertion_id"],
                                       subject_path="pool.size",
                                       predicate="value", object_value="16",
                                       origin="tool")
        b = mind_store.record_assertion(self.mind, subject_path="pool.depth",
                                        predicate="value", object_value="4",
                                        origin="user")
        c = mind_store.record_assertion(self.mind, subject_path="pool.depth",
                                        predicate="value", object_value="9",
                                        origin="user")
        mind_store.memory_add(self.mind, tier="L1", kind="fact",
                              text="pool.size is now 16", salience=2.5,
                              source_event="chain/0")

    # ── read-only discipline by construction ─────────────────────────────
    def test_workers_cannot_mutate_the_parent_ledger(self):
        before = mind_store.ledger_all(self.mind)
        before_rev = mind_store.revision(self.mind)
        report = mind_parliament.convene(self.mind, "what is the pool size?",
                                         beam=2, max_steps=2)
        # workers ran searches (which write searches rows) on a SNAPSHOT:
        self.assertEqual(mind_store.ledger_all(self.mind), before)
        self.assertEqual(mind_store.revision(self.mind), before_rev)
        # the snapshot mind is dropped; the parent's own dirs are intact
        self.assertTrue(mind_store._dir(self.mind).exists())
        self.assertEqual(report["parent_id"], self.mind)

    # ── the adversarial requirement ──────────────────────────────────────
    def test_adversarial_verifier_finds_superseded_and_conflicts(self):
        self._seed_contention()
        mind_daemons_pass = __import__("backend.mind_daemons",
                                       fromlist=[""]).contradiction_pass(
            self.mind)  # hunter first: pool.depth 4 vs 9 → open conflict
        report = mind_parliament.convene(self.mind, "what is the pool size?",
                                         beam=4, max_steps=6)
        kinds = {f.get("kind") for f in report["findings"]}
        self.assertIn("conflict", kinds, f"kinds: {kinds}")
        self.assertIn("superseded", kinds)
        self.assertEqual(report["disagreement_count"],
                         len(report["disagreements"]))
        self.assertGreater(len(report["citations"]), 0)

    # ── synthesis honesty ────────────────────────────────────────────────
    def test_synthesis_reports_coverage_costs_and_preserves_conflicts(self):
        self._seed_contention()
        report = mind_parliament.convene(self.mind, "what is the pool size?")
        self.assertEqual(sorted(report["roles"]),
                         ["adversarial", "comptroller", "historian",
                          "primary"])
        self.assertGreater(report["steps"], 0, "K inspections cost something "
                                                "and the report says what")
        self.assertLessEqual(report["coverage"], 1.0)
        self.assertIn("disagreement", report["summary"].lower())
        # no claim of K-fold coherence: the counters ARE the report, not prose
        for field in ("coverage", "steps", "citations", "disagreements"):
            self.assertIn(field, report)
        for f in report["findings"]:
            self.assertTrue(f["found_by"], "every finding names its worker")

    def test_empty_mind_reports_unanswerable_rather_than_guessing(self):
        report = mind_parliament.convene(self.mind, "what is the pool size?")
        self.assertIn("unanswerable", report["summary"])
        self.assertEqual(report["citations"], [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
