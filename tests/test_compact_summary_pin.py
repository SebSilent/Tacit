"""P4.3: a fold note survives later windowing, and startup folds can cancel.

Two measured failures this pins.

A compaction writes ``[standing rows, first user row, summary, tail]``, but the
elision pin stopped at the first user row. The next windowing treated the
summary as an ordinary tail member and elided it — the only surviving record of
the work that had been folded, dropped by the very mechanism that exists to
keep prefixes. And a turn cancelled at its start still waited out a whole
summariser call before the fold was skipped.
"""

import json
import os
import sys
import threading
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent as agent_mod, config  # noqa: E402
from backend.ai import prompts  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


def _msg(role, text):
    return {"role": role, "content": text}


class TheProductionLayout(unittest.TestCase):
    def _transcript(self):
        return [
            _msg("system", "standing"),
            _msg("system", "instructions"),
            _msg("user", "the task"),
            _msg("system", f"{prompts.SUMMARISED}\nwhat happened before"),
            _msg("user", "later instruction"),
            _msg("assistant", "did part of it"),
        ]

    def test_the_pin_reaches_past_the_first_user_row(self):
        pin = agent_mod._pinned(self._transcript())
        self.assertEqual(len(pin), 4)
        self.assertEqual(pin[-1]["content"], f"{prompts.SUMMARISED}\nwhat happened before")

    def test_two_fold_notes_are_both_pinned(self):
        msgs = self._transcript()
        msgs.insert(4, _msg("system", f"{prompts.SUMMARISED}\nsecond fold"))
        pin = agent_mod._pinned(msgs)
        self.assertEqual(len(pin), 5)

    def test_an_ordinary_system_row_after_the_task_is_not_pinned(self):
        msgs = self._transcript()
        msgs.insert(4, _msg("system", "an advisory injected last turn"))
        pin = agent_mod._pinned(msgs)
        # standing + instructions + task + fold note; the advisory stays a tail
        self.assertEqual(len(pin), 4)
        self.assertNotIn("advisory", json.dumps(pin))

    def test_windowing_keeps_the_summary_and_the_task(self):
        windowed = agent_mod.windowed(self._transcript(), budget=140)
        pinned = agent_mod._pinned(self._transcript())
        self.assertEqual(windowed[:len(pinned)], pinned)
        joined = json.dumps(windowed)
        self.assertIn("the task", joined)
        self.assertIn("what happened before", joined)


class MidTurnFoldRefinesItsOwnPin(unittest.TestCase):
    def _big(self):
        return [_msg("system", "standing"),
                _msg("user", "build the game"),
                *[{"role": "assistant", "content": f"step {i} " + "x" * 700}
                  for i in range(12)]]

    def test_a_second_fold_stacks_its_note_below_the_first(self):
        # The wire path: the first note records work the second fold never saw
        # a byte of, so stacking is the way both survive. Real turns append new
        # rows after a fold; the second fold runs on the newer region and the
        # pin must hold BOTH notes afterwards.
        messages = self._big()
        info1 = agent_mod.compact_messages(messages, budget_chars=600, ref=None)
        self.assertTrue(info1 and info1.get("compacted"))
        first = sum(1 for m in messages
                    if str(m.get("content") or "").startswith(prompts.SUMMARISED))
        messages.extend({"role": "assistant", "content": f"more {i} " + "y" * 700}
                        for i in range(15))
        info2 = agent_mod.compact_messages(messages, budget_chars=600, ref=None)
        second = sum(1 for m in messages
                     if str(m.get("content") or "").startswith(prompts.SUMMARISED))
        self.assertEqual(second, first + 1, str(info2))
        pin = agent_mod._pinned(messages)
        self.assertGreaterEqual(sum(1 for m in pin
                                    if str(m.get("content") or "").startswith(
                                        prompts.SUMMARISED)), 2)


class StartupCompactionCancels(unittest.TestCase):
    """Compact_now with a cancelled stop: no model call, record untouched."""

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

    def _record(self):
        rec = {"id": "s1", "model": "",
               "messages": [{"role": "user", "content": "task"} ] +
                           [{"role": "assistant", "content": f"step {i} " + "x" * 300}
                            for i in range(30)]}
        return rec

    def test_a_cancelled_turn_skips_the_fold_entirely(self):
        from backend import session_runtime

        rec = self._record()
        stop = threading.Event()
        stop.set()
        info = session_runtime.compact_now(rec, force=True, stop=stop)
        self.assertIsNone(info)
        self.assertEqual(len(rec["messages"]), 31)
        self.assertFalse((rec.get("usage") or {}).get("compacting"))

    def test_an_uncancelled_turn_still_folds(self):
        from backend import session_runtime
        from backend import agent

        rec = self._record()
        orig = agent._summarise_call

        def fake(text, ref, effort):
            return {"content": "the work so far\n- made steps", "usage": {}}

        agent._summarise_call = fake
        self.addCleanup(self._restore_call, orig)
        info = session_runtime.compact_now(rec, force=True)
        self.assertTrue(info and info.get("compacted"))
        self.assertIn("the work so far",
                      " ".join(m.get("content") or "" for m in rec["messages"]))
        self.assertLess(len(rec["messages"]), 31)

    def _restore_call(self, orig):
        agent_mod._summarise_call = orig


if __name__ == "__main__":
    unittest.main()