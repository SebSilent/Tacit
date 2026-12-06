"""Snapshots are undo points, and undo points are not worth the whole disk.

One is taken before the first edit of a turn, each is a copy of the workspace, and
nothing ever removed them: a week of unattended turns put gigabytes in the home
directory and the first sign was a full disk. So the allocation is a setting, the
usage is visible, and the collector enforces it where the growth happens.

The claims that matter, because each is a way this could lose work or lie:

  * the default allocation is 5 GB, and a pref a person set beats an env var left
    over from a benchmark run;
  * usage says WHERE the snapshots are and what they cost, and reads a sidecar
    rather than re-walking every tree in the home;
  * the collector takes oldest first and NEVER the newest: an undo point taken a
    second ago is the one a person is about to reach for;
  * a budget of 0 is unlimited by explicit choice and collects nothing;
  * a name from a request body cannot turn a delete into an arbitrary rmtree.

No test here reaches a network or a real model.
"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, extras  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

GB = 1024 ** 3


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        config.HOME = home
        for k in self._keys:
            target = home / Path(self._orig[k]).name
            setattr(config, k, target)
            if k.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._restore)
        # Fixtures are built with the collector off, so a test can pile up snapshots
        # and then decide what the budget should do about them.
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        os.environ.pop("TACIT_SNAPSHOT_BUDGET", None)
        config.set_snapshot_budget(0)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _take(self, nbytes, age=0, label=""):
        """Take a real snapshot of a real workspace, then age it deterministically."""
        proj = Path(self._tmp.name) / f"proj-{nbytes}-{age}-{label}"
        proj.mkdir(parents=True, exist_ok=True)
        (proj / "f.bin").write_bytes(b"x" * nbytes)
        out = extras.snapshot(str(proj), label=label)
        self.assertFalse(out.startswith("ERROR"), out)
        name = out.split("snapshot ", 1)[1].split(":", 1)[0]
        d = config.CHECKPOINT_DIR / name
        self.assertTrue(d.is_dir(), out)
        if age:
            t = time.time() - age
            os.utime(d, (t, t))
        return name


class TheAllocation(IsolatedHome):
    def test_the_default_is_five_gigabytes(self):
        config.save_prefs({"snapshotBudget": None})
        self.assertEqual(config.snapshot_budget(), 5 * GB)
        self.assertEqual(config.SNAPSHOT_BUDGET_DEFAULT, 5 * GB)

    def test_a_pref_beats_the_environment(self):
        os.environ["TACIT_SNAPSHOT_BUDGET"] = str(1 * GB)
        config.set_snapshot_budget(2 * GB)
        self.assertEqual(config.snapshot_budget(), 2 * GB)

    def test_the_environment_applies_when_no_pref_is_set(self):
        config.save_prefs({"snapshotBudget": None})
        os.environ["TACIT_SNAPSHOT_BUDGET"] = str(3 * GB)
        self.assertEqual(config.snapshot_budget(), 3 * GB)

    def test_a_junk_environment_falls_back_to_the_default(self):
        config.save_prefs({"snapshotBudget": None})
        os.environ["TACIT_SNAPSHOT_BUDGET"] = "lots"
        self.assertEqual(config.snapshot_budget(), 5 * GB)

    def test_zero_is_unlimited_and_survives_a_round_trip(self):
        config.set_snapshot_budget(0)
        self.assertEqual(config.snapshot_budget(), 0)
        self.assertEqual(config.prefs()["snapshotBudget"], 0)

    def test_a_negative_allocation_clamps_to_zero(self):
        self.assertEqual(config.set_snapshot_budget(-5), 0)

    def test_a_non_numeric_allocation_falls_back_to_the_default(self):
        self.assertEqual(config.set_snapshot_budget("nonsense"), 5 * GB)


class Usage(IsolatedHome):
    def test_it_says_where_they_are_and_what_they_cost(self):
        self._take(2048, age=30)
        self._take(4096, age=10)
        config.set_snapshot_budget(1 * GB)
        u = extras.snapshot_usage()
        self.assertEqual(u["dir"], str(config.CHECKPOINT_DIR))
        self.assertEqual(u["count"], 2)
        self.assertEqual(u["bytes"], 2048 + 4096)
        self.assertEqual(u["budget"], 1 * GB)
        self.assertEqual(u["over"], 0)
        self.assertTrue(u["newest"] and u["oldest"])

    def test_the_sidecar_is_written_and_is_what_usage_reads(self):
        name = self._take(4096)
        d = config.CHECKPOINT_DIR / name
        self.assertTrue((d / ".bytes").is_file())
        self.assertEqual(int((d / ".bytes").read_text()), 4096)
        # Remove the payload: a usage that re-walked the tree would now report 0.
        (d / "f.bin").unlink()
        self.assertEqual(extras.snapshot_usage()["bytes"], 4096)

    def test_a_legacy_snapshot_is_measured_once_and_then_carries_it(self):
        name = self._take(8192)
        d = config.CHECKPOINT_DIR / name
        (d / ".bytes").unlink()
        self.assertEqual(extras.snapshot_usage()["bytes"], 8192)
        self.assertEqual(int((d / ".bytes").read_text()), 8192)

    def test_over_reports_the_excess(self):
        self._take(4096, age=20)
        self._take(4096, age=10)
        config.set_snapshot_budget(5000)
        u = extras.snapshot_usage()
        self.assertEqual(u["bytes"], 8192)
        self.assertEqual(u["over"], 8192 - 5000)

    def test_an_empty_home_reports_zero_and_no_names(self):
        u = extras.snapshot_usage()
        self.assertEqual((u["bytes"], u["count"], u["newest"]), (0, 0, ""))


class TheCollector(IsolatedHome):
    def test_oldest_go_first(self):
        old = self._take(4096, age=300)
        mid = self._take(4096, age=200)
        new = self._take(4096, age=100)
        config.set_snapshot_budget(8192)
        res = extras.gc_snapshots()
        self.assertEqual(res["removed"], [old])
        self.assertEqual(res["freed"], 4096)
        self.assertEqual(res["bytes"], 8192)
        self.assertTrue((config.CHECKPOINT_DIR / mid).is_dir())
        self.assertTrue((config.CHECKPOINT_DIR / new).is_dir())
        self.assertFalse((config.CHECKPOINT_DIR / old).exists())

    def test_the_newest_survives_even_when_it_alone_exceeds_the_budget(self):
        self._take(4096, age=300)
        newest = self._take(9000, age=10)
        config.set_snapshot_budget(1000)
        res = extras.gc_snapshots()
        self.assertTrue((config.CHECKPOINT_DIR / newest).is_dir(),
                        "the undo point a person is about to need must survive")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["over"], 9000 - 1000)

    def test_unlimited_collects_nothing(self):
        self._take(4096, age=300)
        self._take(4096, age=100)
        config.set_snapshot_budget(0)
        res = extras.gc_snapshots()
        self.assertEqual(res["removed"], [])
        self.assertEqual(res["count"], 2)

    def test_under_budget_collects_nothing(self):
        self._take(1024, age=300)
        self._take(1024, age=100)
        config.set_snapshot_budget(1 * GB)
        self.assertEqual(extras.gc_snapshots()["removed"], [])

    def test_taking_a_snapshot_enforces_the_budget_itself(self):
        config.set_snapshot_budget(6000)
        self._take(4096, age=300)
        # The new one pushes the total past the ceiling; the oldest must go without
        # anyone opening a panel.
        name = self._take(4096, age=0)
        u = extras.snapshot_usage()
        self.assertEqual(u["count"], 1)
        self.assertEqual(u["bytes"], 4096)
        self.assertTrue((config.CHECKPOINT_DIR / name).is_dir())

    def test_two_snapshots_in_the_same_second_are_ordered_by_age(self):
        # The name stamp has second resolution and a random suffix, so ordering by
        # name could call the newer one older and collect the wrong undo point.
        a = self._take(2048, age=0)
        b = self._take(2048, age=0)
        t = time.time()
        os.utime(config.CHECKPOINT_DIR / a, (t - 50, t - 50))
        os.utime(config.CHECKPOINT_DIR / b, (t, t))
        config.set_snapshot_budget(2048)
        res = extras.gc_snapshots()
        self.assertEqual(res["removed"], [a])
        self.assertTrue((config.CHECKPOINT_DIR / b).is_dir())

    def test_a_single_snapshot_is_never_collected(self):
        only = self._take(9000, age=10)
        config.set_snapshot_budget(100)
        res = extras.gc_snapshots()
        self.assertEqual(res["removed"], [])
        self.assertTrue((config.CHECKPOINT_DIR / only).is_dir())


class Deletion(IsolatedHome):
    def test_delete_frees_and_reports(self):
        name = self._take(4096)
        res = extras.delete_snapshot(name)
        self.assertTrue(res["ok"])
        self.assertEqual(res["freed"], 4096)
        self.assertFalse((config.CHECKPOINT_DIR / name).exists())

    def test_a_name_cannot_escape_the_checkpoint_directory(self):
        outside = Path(self._tmp.name) / "precious"
        outside.mkdir()
        (outside / "keep.txt").write_text("do not delete")
        for bad in ("../precious", "..", ".", "", "a/b", str(outside),
                    "..\\precious", "  "):
            res = extras.delete_snapshot(bad)
            self.assertFalse(res.get("ok"), f"{bad!r} was accepted")
        self.assertTrue((outside / "keep.txt").is_file())

    def test_an_unknown_name_is_refused(self):
        self.assertFalse(extras.delete_snapshot("20200101-000000-nope")["ok"])


class MetadataIsNotProjectContent(IsolatedHome):
    """Tacit's bookkeeping about a snapshot is not a file of the project.

    Restore and compare used to skip only `.label`, so `.session` and `.message`
    were copied into the person's workspace and showed up as differences. The size
    sidecar joined them, which is how the leak was noticed.
    """

    def test_restore_leaves_no_tacit_metadata_in_the_workspace(self):
        proj = Path(self._tmp.name) / "ws"
        proj.mkdir()
        (proj / "a.txt").write_text("before")
        out = extras.snapshot(str(proj), label="mine", session="s1", message=3)
        name = out.split("snapshot ", 1)[1].split(":", 1)[0]
        (proj / "a.txt").write_text("after")
        res = extras.restore(name, str(proj))
        self.assertFalse(res.startswith("ERROR"), res)
        self.assertEqual((proj / "a.txt").read_text(), "before")
        self.assertEqual(sorted(p.name for p in proj.iterdir()), ["a.txt"])

    def test_compare_does_not_report_tacit_metadata_as_a_difference(self):
        proj = Path(self._tmp.name) / "ws2"
        proj.mkdir()
        (proj / "a.txt").write_text("same")
        out = extras.snapshot(str(proj), label="mine", session="s1", message=1)
        name = out.split("snapshot ", 1)[1].split(":", 1)[0]
        res = extras.snapshot_compare(name, str(proj))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["count"], 0, res)

    def test_the_index_counts_project_files_only(self):
        proj = Path(self._tmp.name) / "ws3"
        proj.mkdir()
        (proj / "a.txt").write_text("x")
        (proj / "b.txt").write_text("y")
        out = extras.snapshot(str(proj), label="mine", session="s1", message=1)
        name = out.split("snapshot ", 1)[1].split(":", 1)[0]
        row = extras.snapshot_detail(name)
        self.assertEqual(row["file_count"], 2)
        self.assertEqual(sorted(row["files"]), ["a.txt", "b.txt"])
        self.assertEqual(row["bytes"], 2)


class TheRoutes(IsolatedHome):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from backend.main import app
        self.client = TestClient(app)

    def test_usage_is_served(self):
        self._take(2048, age=10)
        r = self.client.get("/api/snapshots/usage")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["bytes"], 2048)
        self.assertEqual(body["dir"], str(config.CHECKPOINT_DIR))
        self.assertEqual(body["default_budget"], 5 * GB)

    def test_setting_a_budget_also_collects_down_to_it(self):
        old = self._take(4096, age=300)
        self._take(4096, age=100)
        r = self.client.put("/api/snapshots/budget", json={"bytes": 4096})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["budget"], 4096)
        self.assertEqual(body["collected"]["removed"], [old])
        self.assertEqual(body["bytes"], 4096)
        self.assertEqual(config.snapshot_budget(), 4096)

    def test_a_junk_budget_body_is_not_a_500(self):
        for junk in (None, {}, {"bytes": "lots"}, {"bytes": -1}):
            r = self.client.put("/api/snapshots/budget", json=junk)
            self.assertEqual(r.status_code, 200, r.text[:120])
            self.assertGreaterEqual(r.json()["budget"], 0)

    def test_collect_now_is_served(self):
        self._take(4096, age=300)
        self._take(4096, age=100)
        config.set_snapshot_budget(4096)
        r = self.client.post("/api/snapshots/gc")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["removed"]), 1)
        self.assertEqual(r.json()["usage"]["bytes"], 4096)

    def test_delete_is_served_and_a_traversal_is_refused(self):
        name = self._take(1024)
        r = self.client.delete(f"/api/snapshots/{name}")
        self.assertTrue(r.json()["ok"], r.text[:120])
        r2 = self.client.delete("/api/snapshots/..")
        self.assertFalse(r2.json().get("ok"))


class ThePanelShowsTheCost(unittest.TestCase):
    """A budget nobody can see is a budget nobody sets."""

    def setUp(self):
        root = Path(__file__).resolve().parent.parent
        self.js = (root / "static" / "platform.js").read_text(encoding="utf-8")
        self.css = (root / "static" / "style.css").read_text(encoding="utf-8")
        self.html = (root / "static" / "index.html").read_text(encoding="utf-8")

    def test_it_reads_the_global_usage(self):
        self.assertIn("'/api/snapshots/usage'", self.js)

    def test_the_limit_is_settable_and_zero_is_offered_as_unlimited(self):
        self.assertIn("'/api/snapshots/budget'", self.js)
        self.assertIn('title="GB, 0 = unlimited"', self.js)
        self.assertIn('id="snapBudget"', self.js)

    def test_collecting_now_is_one_click(self):
        self.assertIn("'/api/snapshots/gc'", self.js)
        self.assertIn('id="snapClean"', self.js)

    def test_a_single_snapshot_can_be_deleted(self):
        self.assertIn("data-act=\"delete\"", self.js)
        self.assertIn("method: 'DELETE'", self.js)
        self.assertIn("This undo point is gone for good", self.js)

    def test_the_block_shows_both_scopes_side_by_side(self):
        # Two labelled rows, no prose: the global pile with its ceiling, and this
        # session's own share underneath.
        self.assertIn('<span class="scope-tag">global</span>', self.js)
        self.assertIn('<span class="scope-tag local">this session</span>', self.js)
        self.assertIn("snapLocal = { bytes: d.bytes || 0, count: rows.length };", self.js)
        self.assertIn(".scope-tag",
                      (Path(__file__).resolve().parent.parent / "static" / "style.css")
                      .read_text(encoding="utf-8"))

    def test_the_collector_is_not_scoped_to_a_session(self):
        from backend import extras
        import inspect
        src = inspect.getsource(extras._snapshot_dirs)
        self.assertNotIn("session", src)
        self.assertIn("config.CHECKPOINT_DIR", src)

    def test_the_excess_is_visible(self):
        self.assertIn("over</span>", self.js)
        self.assertIn(".badge.warn", self.css)
        self.assertIn(".snap-store", self.css)

    def test_the_assets_are_cache_busted(self):
        import re
        v = dict(re.findall(r"(platform\.js|style\.css)\?v=(\d+)", self.html))
        self.assertGreaterEqual(int(v["platform.js"]), 23)
        self.assertGreaterEqual(int(v["style.css"]), 46)


if __name__ == "__main__":
    unittest.main()
