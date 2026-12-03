"""P4.4: what has to still be knowable after a compaction.

The claim Tacit makes about folding is not "the note is short" but "the work is
still recoverable": the constraint the person stated, the files in play, the
approach that failed, the work still open, and the check that has to run before
anything is called done. Each of those is checked here as a fact about the code
that produces it, not as a hope about a model's prose.

The deterministic fallback is the part a test can pin without a model: it extracts
paths, failed calls and the most recent activity out of the region being folded,
because those are exactly the categories a note has to carry and the summariser
being unavailable is the moment they matter most. The template is the other half:
it names every category, so a working summariser is asked for all of them.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config  # noqa: E402
from backend.ai import prompts  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class TheTemplateAsksForEverything(unittest.TestCase):
    """The five recall categories are requirements, not suggestions."""

    HEADINGS = {
        "constraint": "## Task and constraints",
        "files": "## Changed",
        "failed approach": "## Dead ends",
        "unfinished work": "## Pending",
    }

    def test_each_category_has_its_own_heading(self):
        for what, heading in self.HEADINGS.items():
            self.assertIn(heading, prompts.COMPACT, what)

    def test_the_required_check_survives_as_a_heading(self):
        # "run the tests before you say it works" is a pending item, and the
        # note is where the next turn learns it was owed.
        self.assertIn("## Pending", prompts.COMPACT)
        self.assertIn("what was tried that did not settle them", prompts.COMPACT)

    def test_paths_are_demanded_verbatim(self):
        self.assertIn("keep every file path verbatim", prompts.COMPACT)

    def test_past_tense_record_not_instructions(self):
        flat = " ".join(prompts.COMPACT.split())
        self.assertIn("Write plainly and factually, in the past tense", flat)


class TheFallbackCarriesTheFacts(unittest.TestCase):
    """No model, no note, still no amnesia: the digest is built from the region."""

    DIGEST = "\n".join([
        "user: keep the session table keyed by token, do not move it",
        "assistant: reading it now",
        "  tool read_file {\"path\": \"src/auth/session.py\"}",
        "  tool run_shell FAILED {\"command\": \"pytest tests/test_auth.py\"}",
        "assistant: the migration is not finished",
        "  tool edit_file {\"path\": \"src/auth/session.py\"}",
    ])

    def note(self):
        return agent._fallback_summary(self.DIGEST, error="provider offline")

    def test_current_files_are_listed(self):
        n = self.note()
        self.assertIn("Files and paths touched:", n)
        self.assertIn("src/auth/session.py", n)

    def test_the_failed_approach_is_recorded(self):
        n = self.note()
        self.assertIn("Calls that failed:", n)
        self.assertIn("pytest tests/test_auth.py", n)

    def test_the_recent_state_is_kept(self):
        self.assertIn("Most recent activity:", self.note())

    def test_the_unavailability_is_said_out_loud(self):
        # A silent fallback reads like the model's own summary; the person has
        # to be able to tell the two apart.
        self.assertIn("provider offline", self.note())

    def test_a_note_without_a_model_never_invents_an_answer(self):
        # It carries facts, and it does not claim the constraint was satisfied.
        n = self.note().lower()
        self.assertNotIn("resolved", n)
        self.assertNotIn("verified", n)

    def test_the_digest_counts_tool_calls(self):
        self.assertIn("Tool calls:", self.note())


class FoldedRowsReachTheNextTurn(unittest.TestCase):
    """The stored note replays on the wire as the system row the loop expects.

    Isolated because the fold archives the rows it drops, and that write belongs
    under a temp home rather than the operator's.
    """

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

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def test_a_summary_row_becomes_a_pinned_system_row(self):
        rows = [{"role": "user", "content": "keep the table keyed by token"},
                {"role": "summary", "content": "Files and paths touched: src/a.py"}]
        wire = agent.transcript_messages(rows, reasoning=False)
        note = next(m for m in wire if "src/a.py" in str(m.get("content")))
        self.assertEqual(note["role"], "system")
        self.assertTrue(str(note["content"]).startswith(prompts.SUMMARISED))

    def test_the_fold_keeps_the_constraint_row_verbatim(self):
        # The mid-turn fold writes into a record, and the task row stays pinned
        # at the front of it: "do not move it" is still in force after the
        # window moves, not only what the note happened to mention.
        rec = {"id": "x", "messages": [
            {"role": "user", "content": "keep the table keyed by token"},
            *[{"role": "assistant", "content": f"step {i} " + "z" * 300}
              for i in range(30)]]}
        saved = agent.apply_stored_summary(
            rec, "## Changed\nsrc/auth/session.py", kept_tokens=2000)
        self.assertGreater(saved, 0)
        self.assertEqual(rec["messages"][0]["role"], "user")
        self.assertEqual(rec["messages"][0]["content"],
                         "keep the table keyed by token")
        self.assertEqual(rec["messages"][1]["role"], "summary")
        self.assertIn("src/auth/session.py", rec["messages"][1]["content"])


if __name__ == "__main__":
    unittest.main()