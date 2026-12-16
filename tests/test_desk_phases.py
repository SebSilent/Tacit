"""The adaptive phase machine (H-011): chosen by risk, persisted, resumable.

The P3.6 acceptance rules: a trivial turn runs ONE phase and records the
others as skipped with why; VERIFY/COMMIT are never wrongly bypassed when
their debts exist; the state survives a process death (fresh store open).
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, desk_phases, mind_store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class PhaseMachineTest(unittest.TestCase):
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

    # ── the trivial-turn rule (P6: fewer phases, no bypassed safety) ─────
    def test_trivial_turn_runs_one_phase_and_records_skips(self):
        st = desk_phases.advance(self.mind, "task-1", evidence_in_hand=True,
                                 new_percept=False, verify_owed=False,
                                 deltas_proposed=False, risk=desk_phases.LOW_RISK)
        self.assertEqual(st["phase"], "DELIBERATE")
        skipped = {s["phase"] for s in st["skips"]}
        self.assertEqual(skipped, {"PERCEIVE", "RECALL", "VERIFY", "COMMIT"})
        self.assertTrue(all(s["why"] for s in st["skips"]),
                        "every skip carries a why")

    def test_verify_is_owed_when_a_write_is_unverified(self):
        # the SAME deterministic rule the turn loop implements: the check
        # must be relevant, after the write, and passing
        self.assertTrue(desk_phases.verify_owed(
            {"last_write": 1, "last_write_seq": 3,
             "checks": [{"seq": 2, "relevant": True, "is_error": False}]}))
        # a relevant passing run AFTER the write clears the debt
        self.assertFalse(desk_phases.verify_owed(
            {"last_write": 1, "last_write_seq": 3,
             "checks": [{"seq": 4, "relevant": True, "is_error": False}]}))
        # a failing run never clears it
        self.assertTrue(desk_phases.verify_owed(
            {"last_write": 1, "last_write_seq": 3,
             "checks": [{"seq": 4, "relevant": True, "is_error": True}]}))
        # and a turn with no writes owes nothing
        self.assertFalse(desk_phases.verify_owed({"last_write": 0,
                                                  "last_write_seq": 0,
                                                  "checks": []}))

    def test_verify_and_commit_never_bypassed_when_owed(self):
        st = desk_phases.advance(self.mind, "task-2", verify_owed=True,
                                 deltas_proposed=False,
                                 risk=desk_phases.LOW_RISK)
        self.assertEqual(st["phase"], "VERIFY",
                         "a low-risk unverified write still goes to VERIFY: "
                         "the debt is cleared by a deterministic recheck or a "
                         "VERIFY round, never skipped silently")
        self.assertIn("recheck runs-after-write", st["pending"]["next"])
        # and when verification is genuinely clear, VERIFY is skipped with
        # the deterministic-checks reason (recorded, with why)
        st_clear = desk_phases.advance(self.mind, "task-8",
                                       evidence_in_hand=True)
        self.assertEqual(st_clear["phase"], "DELIBERATE")
        self.assertTrue(any(s["phase"] == "VERIFY" and
                            "deterministic checks" in s["why"]
                            for s in st_clear["skips"]),
                        st_clear["skips"])
        st2 = desk_phases.advance(self.mind, "task-3", deltas_proposed=True,
                                  verify_owed=False, evidence_in_hand=True,
                                  risk=desk_phases.HIGH_RISK)
        self.assertEqual(st2["phase"], "COMMIT")

    # ── the full ladder ──────────────────────────────────────────────────
    def test_new_percept_rises_to_recall_then_deliberate(self):
        a = desk_phases.advance(self.mind, "task-4", new_percept=True,
                                open_searches=True, evidence_in_hand=False)
        self.assertEqual(a["phase"], "PERCEIVE")
        b = desk_phases.advance(self.mind, "task-4", new_percept=False,
                                open_searches=True, evidence_in_hand=False)
        self.assertEqual(b["phase"], "RECALL")
        c = desk_phases.advance(self.mind, "task-4", new_percept=False,
                                open_searches=False, evidence_in_hand=True)
        self.assertEqual(c["phase"], "DELIBERATE")
        # the machine's history is a trail, persisted
        hist = desk_phases.state(self.mind, "task-4")["transitions"]
        self.assertEqual([t["phase"] for t in hist],
                         ["PERCEIVE", "RECALL", "DELIBERATE"])

    def test_state_survives_a_fresh_store_open(self):
        desk_phases.advance(self.mind, "task-9", new_percept=True,
                            evidence_in_hand=False)
        # fresh open: nothing in memory, only the DB row
        st = desk_phases.state(self.mind, "task-9")
        self.assertEqual(st["phase"], "PERCEIVE")
        self.assertEqual(st["checkpoint"], "phase-persisted")
        self.assertIn("next", st["pending"],
                      "the frontier the machine owes next time")

    def test_high_risk_strengthened_verify(self):
        a = desk_phases.advance(self.mind, "task-5", verify_owed=True,
                                deltas_proposed=True,
                                risk=desk_phases.HIGH_RISK)
        self.assertEqual(a["phase"], "COMMIT",
                         "COMMIT outranks VERIFY: the pending deltas come "
                         "first, VERIFY clears the debt next advance")
        b = desk_phases.advance(self.mind, "task-5", verify_owed=True,
                                deltas_proposed=False,
                                risk=desk_phases.HIGH_RISK)
        self.assertEqual(b["phase"], "VERIFY")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
