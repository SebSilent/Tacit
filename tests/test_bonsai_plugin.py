"""The Bonsai plugin is inert with respect to the main Tacit agent.

Enabling it must do exactly two things and nothing else: mount the /bonsai
harness, and surface an "Open" button (the parent reads collect_mounts()). It
contributes NO tools to the main agent, NO profile, and NO prompt change - so
main Tacit behaves as if the plugin did not exist. These tests pin that contract;
the old file-generation tool and the main-agent "bonsai" profile were removed
when Bonsai became a standalone harness.
"""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, plugin_manager, profiles  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        "tacit_test_bonsai_iso", ROOT / "backend" / "plugins" / "bonsai.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BonsaiIsolationTest(unittest.TestCase):
    def setUp(self):
        self.bonsai = load_plugin()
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
        # start from a clean, disabled state
        plugin_manager.disable("bonsai")

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def test_plugin_is_bundled_and_discoverable(self):
        row = plugin_manager.get("bonsai")
        self.assertIsNotNone(row)
        self.assertEqual(row["source"], "bundled")
        self.assertFalse(row["enabled"])

    def test_contributes_no_tools_to_main_agent(self):
        # The plugin exposes no tools()/call(), so the main agent's registry is
        # identical whether or not Bonsai is enabled.
        self.assertFalse(hasattr(self.bonsai, "tools"))
        self.assertFalse(hasattr(self.bonsai, "call"))
        before = sorted(t["function"]["name"] for t in plugin_manager.collect_tools())
        plugin_manager.enable("bonsai")
        after = sorted(t["function"]["name"] for t in plugin_manager.collect_tools())
        self.assertEqual(before, after, "enabling Bonsai must not add tools to the main agent")
        self.assertNotIn("bonsai", after)
        self.assertNotIn("memory", after)

    def test_enabling_does_not_change_main_profile_or_prompt(self):
        before_variant = profiles.active_variant()
        before_active = profiles.load().get("active")
        plugin_manager.enable("bonsai")
        # no bonsai profile is offered, and enabling does not switch the profile
        self.assertNotIn("bonsai", {p["name"] for p in profiles.list_profiles()})
        self.assertEqual(profiles.active_variant(), before_variant)
        self.assertEqual(profiles.load().get("active"), before_active)

    def test_enabling_mounts_the_harness(self):
        self.assertNotIn("/bonsai", [p for p, _ in plugin_manager.collect_mounts()])
        plugin_manager.enable("bonsai")
        self.assertIn("/bonsai", [p for p, _ in plugin_manager.collect_mounts()])
        plugin_manager.disable("bonsai")
        self.assertNotIn("/bonsai", [p for p, _ in plugin_manager.collect_mounts()])

    def test_mount_serves_the_harness_ui(self):
        from fastapi.testclient import TestClient
        prefix, sub = self.bonsai.mount()
        self.assertEqual(prefix, "/bonsai")
        client = TestClient(sub)
        r = client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/bonsai/static/bonsai.js", r.text)
        # it is the dedicated harness, not the main Tacit SPA
        self.assertNotIn("/static/app.js", r.text)


if __name__ == "__main__":
    unittest.main()
