"""P3.2, the half the transcript cannot see: compaction must not launder roles.

Harness directives travel as system rows on the wire, and the wire transcript is
rebuilt every step, so the old impersonation bug cannot come back there. The
route it can still come back through is compaction: the summariser reads the
region and writes a note, and a note that phrased a harness instruction as a
user preference would be replayed on every later turn as though the person had
said it. Two properties pinned here: the rows the harness appends mid-turn are
never stored as user rows, and the note template is a record of work already
done, never an instruction the next turn can mistake for one.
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

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)


class HarnessRowsNeverBecomeUserRows(Isolated):
    def test_a_turn_with_mid_turn_directives_stores_no_synthetic_rows(self):
        # The turn is driven with a planning step (which appends the "Do it
        # now" system directive) and a cut short by the step cap (which appends
        # the closing directive). The parent writes the transcript from the
        # trace, so whatever the wire carried, the stored rows are only what
        # the model said and what the tools answered.
        half = "I'll start by exploring the repo"
        rounds = [
            [{"type": "text", "delta": half}, {"type": "done", "model": None}],
            [{"type": "text", "delta": "still planning"}, {"type": "done", "model": None}],
            [{"type": "text", "delta": "narrating on"}, {"type": "done", "model": None}],
        ]

        def fake(msgs, **k):
            return iter(rounds.pop(0) if rounds else
                        [{"type": "text", "delta": "done"},
                         {"type": "done", "model": None}])
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        agent.engine.stream_chat = fake
        agent.call_tool = lambda *a, **k: iter([])
        self.addCleanup(self._restore_loop, orig_stream, orig_tool)
        trace = []
        list(agent.run_turn([{"role": "system", "content": "standing"},
                             {"role": "user", "content": "write attack.py"}],
                            project=None, max_steps=3, trace=trace))
        # The trace is what the parent writes the transcript from: it carries the
        # model's words and the tool results, and the harness voice it received
        # mid-turn is in none of it, so no directive can be stored as a user row.
        self.assertTrue(trace)
        dumped = str(trace)
        for sentence in ("Do it now", "Out of steps", "Nothing has been written"):
            self.assertNotIn(sentence, dumped)

    def _restore_loop(self, orig_stream, orig_tool):
        agent.engine.stream_chat = orig_stream
        agent.call_tool = orig_tool


class TheNoteIsARecord(unittest.TestCase):
    def test_the_template_forbids_instruction_phrasing(self):
        # The framing is load-bearing, not style: a summary that reads as a
        # to-do list gets acted on, and a compacted session restarts finished
        # work. The template says so in its own words. Newlines are compared
        # flat, because the wording is the contract and the wrapping is not.
        flat = " ".join(prompts.COMPACT.split())
        self.assertIn("record of work already done", flat)
        self.assertIn("never phrase anything in it as a next step", flat)

    def test_the_replayed_marker_says_the_same_thing(self):
        self.assertIn("not a new instruction", prompts.SUMMARISED)
        self.assertIn("The task in force is the user's most recent message",
                      prompts.SUMMARISED)

    def test_a_folded_note_replays_as_a_system_row_never_as_a_user(self):
        rows = [{"role": "user", "content": "the task"},
                {"role": "summary", "content": "earlier work"}]
        wire = agent.transcript_messages(rows, reasoning=False)
        note = next(m for m in wire if prompts.SUMMARISED in str(m.get("content")))
        self.assertEqual(note["role"], "system")


if __name__ == "__main__":
    unittest.main()