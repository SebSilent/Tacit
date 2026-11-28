"""The scrub: a seeded run home's .env must not outlive its run.

`scripts.eval_matrix._scrub_secrets` zeroes key-shaped lines in a finished
run's seeded home: the operator's real provider keys ride the run only for
its duration, and an artifacts folder that is inspectable-as-is must never
mean "the operator's .env". Non-key lines survive (a reviewer can still see
WHICH secrets the run saw without seeing any secret).
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.eval_matrix import _scrub_secrets  # noqa: E402


class Scrub(unittest.TestCase):
    def test_key_shaped_lines_are_zeroed_and_the_rest_survives(self):
        home = Path(tempfile.mkdtemp())
        target = home / ".env"
        target.write_text(
            "# fake keys for the scrub test\n"
            "ALPHA_API_KEY=real-secret-one\n"
            "\n"
            "BETA_API_KEY=real-secret-two\n"
            "TACIT_PERMISSION_MODE=accept-all\n", encoding="utf-8")
        _scrub_secrets(home)
        body = target.read_text(encoding="utf-8")
        self.assertNotIn("real-secret", body)
        self.assertIn("ALPHA_API_KEY=SCRUBBED", body)
        self.assertIn("BETA_API_KEY=SCRUBBED", body)
        self.assertIn("TACIT_PERMISSION_MODE=accept-all", body)

    def test_a_home_without_an_env_is_left_alone(self):
        home = Path(tempfile.mkdtemp())
        _scrub_secrets(home)   # must not raise
        self.assertFalse((home / ".env").exists())

    def test_a_home_on_a_machine_without_a_real_tacit_home_still_copies(self):
        from scripts import eval_matrix
        home = Path(tempfile.mkdtemp())
        env_was = os.environ.get("TACIT_HOME")
        os.environ["TACIT_HOME"] = str(home)
        try:
            eval_matrix._copy_live_credentials(home)
            self.assertFalse((home / ".env").exists())  # nothing real to copy
        finally:
            if env_was is None:
                os.environ.pop("TACIT_HOME", None)
            else:
                os.environ["TACIT_HOME"] = env_was


if __name__ == "__main__":
    unittest.main()
