"""P4.4: oversized tool output is spooled whole and retrieved on demand.

The measured failure: a run_shell dump hit the wire limit, the model saw
"(truncated, N chars total)" and no way back, and spent the turn re-deriving the
same facts with narrower commands. With the spool note, that tail is one
read_file away, bounded by the normal read ceiling, and the spool itself is
bounded so a long session cannot quietly grow an unbounded dump.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self.project = home / "proj"
        self.project.mkdir()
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


def _ctx(session="s1", project=None):
    return {"session": session, "project": project}


class SpooledShellOutput(Isolated):
    def setUp(self):
        super().setUp()
        self.project.mkdir(parents=True, exist_ok=True)
    def test_a_oversized_shell_result_names_its_spool_file(self):
        from backend import agent

        ctx = _ctx("spool-a", str(self.project))
        # sys.executable, not `python`: the WSL runner has no bare `python` on PATH.
        out = agent.t_run_shell(f'"{sys.executable}" -c "print(\'x\' * 20000)"',
                                project=str(self.project),
                                session="spool-a", meta={})
        self.assertIn("spooled to", out)
        path = out.split("spooled to ")[1].split(";")[0].strip().strip("'")
        # The read-back retrieves the tail the wire dropped.
        back = agent.t_read_file(path, project=str(self.project), session="spool-a")
        self.assertIn("x" * 500, back)

    def test_a_small_result_is_not_spooled(self):
        from backend import agent
        out = agent.t_run_shell("echo small", project=str(self.project),
                                session="spool-a", meta={})
        self.assertNotIn("spooled to", out)

    def test_the_spool_is_bounded_per_session(self):
        from backend import agent

        ctx = _ctx("spool-b")
        for i in range(25):
            big = "y" * (config.TOOL_OUTPUT_LIMIT + 500)
            agent._clip(big, ctx={"session": "spool-b"}, label="t")
        d = agent._spool_dir({"session": "spool-b"})
        self.assertLessEqual(len(list(d.glob("*.txt"))), 20)


if __name__ == "__main__":
    unittest.main()