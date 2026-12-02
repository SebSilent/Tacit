"""P4.2: a nominated delegate model outranks the parent's model.

The setting is documented as the rule for fetch-and-grep delegation work, but
both callers read the parent's ref first and let the setting act only as a
fallback — so a person who configured a cheap summarising model ran sub-agents
on their thinking=max session model anyway, at that model's cost. Pinned at the
one helper each caller now shares.
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config, research  # noqa: E402


class DelegatePrecedence(unittest.TestCase):
    def setUp(self):
        self._orig = config.delegate_model
        self.addCleanup(self._restore)

    def _restore(self):
        config.delegate_model = self._orig

    def test_the_setting_outranks_the_callers_ref(self):
        config.delegate_model = lambda: "pool/small-fast"
        self.assertEqual(agent.delegate_ref("session/max-model"), "pool/small-fast")
        self.assertEqual(research._delegate_ref("session/max-model"), "pool/small-fast")

    def test_without_a_setting_delegated_work_still_runs(self):
        config.delegate_model = lambda: ""
        self.assertEqual(agent.delegate_ref("session/max-model"), "session/max-model")
        self.assertEqual(research._delegate_ref("session/max-model"), "session/max-model")

    def test_neither_present_is_none_not_an_empty_string(self):
        config.delegate_model = lambda: ""
        self.assertIsNone(agent.delegate_ref(""))
        self.assertIsNone(research._delegate_ref(""))


if __name__ == "__main__":
    unittest.main()