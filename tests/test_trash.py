"""The trash: recoverable deletes with an age limit and a size ceiling.

Two independent bounds, because either alone fails:
  * age alone grows without limit if you delete a lot of big sessions in a week;
  * size alone means a session you deleted a month ago might still be there, or might
    have been pushed out by ten bigger ones.

The newest deletion is the one that survives eviction: the thing you just removed is
the thing you are most likely to want back. Snapshots are NOT kept - a delete drops
them - and the store tombstone is cleared on restore, or the revived session would be
refused by create() and read as a silent failure.

No test here reaches a network or a real model.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config, extras, store, trash  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        config.HOME = home
        for k in self._keys:
            t = home / Path(self._orig[k]).name
            setattr(config, k, t)
            if k.endswith("_DIR"):
                t.mkdir(parents=True, exist_ok=True)
        self.addCleanup(self._restore)
        self._env = mock.patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)
        config.MODELS_FILE.write_text(json.dumps({"default": "", "providers": {}}),
                                      encoding="utf-8")

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _session(self, sid, blob=0):
        rec = store.create(title=f"s-{sid}", sid=sid, project=None)
        rec["messages"] = [{"role": "user", "content": "hi"},
                           {"role": "assistant", "content": "x" * blob}]
        store.save(rec)
        return rec

    def _backdate(self, sid, days):
        path = config.TRASH_DIR / f"{sid}.json"
        entry = json.loads(path.read_text(encoding="utf-8"))
        entry["deleted_at"] = time.time() - days * 86400
        path.write_text(json.dumps(entry), encoding="utf-8")


class MovingToTheTrash(Isolated):
    def test_a_deleted_record_is_listed(self):
        rec = self._session("a")
        store.remove("a")
        trash.put(rec)
        items = trash.list()
        self.assertEqual([i["sid"] for i in items], ["a"])
        self.assertEqual(items[0]["messages"], 2)

    def test_newest_deletion_sorts_first(self):
        for sid in ("old", "new"):
            rec = self._session(sid)
            store.remove(sid)
            trash.put(rec)
        self._backdate("old", 5)
        self.assertEqual([i["sid"] for i in trash.list()], ["new", "old"])


class TheSizeCeiling(Isolated):
    def test_oldest_are_evicted_until_under(self):
        config.set_trash(max_bytes=1)   # force eviction of everything but the new
        for sid in ("a", "b", "c"):
            rec = self._session(sid, blob=200)
            store.remove(sid)
            trash.put(rec)
        left = [i["sid"] for i in trash.list()]
        self.assertIn("c", left, "the newest delete must survive")
        self.assertNotIn("a", left, "the oldest goes first")

    def test_zero_max_means_no_size_limit(self):
        config.set_trash(max_bytes=0)
        for sid in ("a", "b"):
            rec = self._session(sid, blob=500)
            store.remove(sid)
            trash.put(rec)
        self.assertEqual(len(trash.list()), 2)


class TheAgeLimit(Isolated):
    def test_old_entries_are_reaped(self):
        rec = self._session("a")
        store.remove("a")
        trash.put(rec)
        self._backdate("a", 40)
        config.set_trash(days=30)
        cleaned = trash.auto_clean()
        self.assertEqual(cleaned, 1)
        self.assertEqual(trash.list(), [])

    def test_zero_days_never_reaps(self):
        rec = self._session("a")
        store.remove("a")
        trash.put(rec)
        self._backdate("a", 999)
        config.set_trash(days=0)
        self.assertEqual(trash.auto_clean(), 0)
        self.assertEqual(len(trash.list()), 1)


class Restoring(Isolated):
    def test_restore_makes_it_live_again(self):
        rec = self._session("a")
        store.remove("a")
        trash.put(rec)
        r = trash.restore("a")
        self.assertTrue(r["ok"])
        self.assertIsNotNone(store.get("a"))
        self.assertNotIn("a", store.deleted())
        self.assertEqual(trash.list(), [])

    def test_a_tombstone_would_otherly_block_recreation(self):
        # The regression this guards: after a delete, create(sid=...) returns None.
        # Restore must clear that, or the revived session silently vanishes.
        rec = self._session("a")
        store.remove("a")
        self.assertIsNone(store.create(sid="a"))
        trash.put(rec)
        trash.restore("a")
        self.assertIsNotNone(store.get("a"))

    def test_restore_conflict_is_refused(self):
        rec = self._session("a")
        store.remove("a")
        trash.put(rec)
        store.adopt(rec)   # the id is live again by some other route
        self.assertFalse(trash.restore("a")["ok"])

    def test_purge_and_empty(self):
        for sid in ("a", "b"):
            rec = self._session(sid)
            store.remove(sid)
            trash.put(rec)
        self.assertTrue(trash.purge("a")["ok"])
        self.assertEqual([i["sid"] for i in trash.list()], ["b"])
        self.assertTrue(trash.empty()["ok"])
        self.assertEqual(trash.list(), [])


class SnapshotsDie(Isolated):
    def test_a_delete_drops_the_session_snapshots(self):
        proj = Path(self._tmp.name) / "proj"
        proj.mkdir()
        (proj / "f.txt").write_text("hello", encoding="utf-8")
        self._session("a")
        out = extras.snapshot(str(proj), session="a")
        self.assertFalse(out.startswith("ERROR"), out)
        name = out.split("snapshot ", 1)[1].split(":", 1)[0]
        self.assertTrue((config.CHECKPOINT_DIR / name).is_dir())
        self.assertEqual(extras.drop_session_snapshots("a"), 1)
        self.assertFalse((config.CHECKPOINT_DIR / name).exists())
        # a snapshot from another session survives
        out2 = extras.snapshot(str(proj), session="b")
        name2 = out2.split("snapshot ", 1)[1].split(":", 1)[0]
        extras.drop_session_snapshots("a")
        self.assertTrue((config.CHECKPOINT_DIR / name2).is_dir())


class TheRoutes(Isolated):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient
        from backend.main import app
        self.client = TestClient(app)

    def test_delete_trashes_and_reports(self):
        self._session("a")
        r = self.client.delete("/api/sessions/a")
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["trashed"])
        self.assertIsNone(store.get("a"))
        listed = self.client.get("/api/trash").json()
        self.assertEqual([i["sid"] for i in listed["items"]], ["a"])
        self.assertEqual(listed["max"], config.TRASH_MAX_BYTES_DEFAULT)
        self.assertEqual(listed["days"], config.TRASH_DAYS_DEFAULT)

    def test_restore_via_api(self):
        self._session("a")
        self.client.delete("/api/sessions/a")
        r = self.client.post("/api/trash/restore", json={"sid": "a"})
        self.assertTrue(r.json()["ok"], r.text[:200])
        self.assertIsNotNone(store.get("a"))

    def test_settings_round_trip_and_reap(self):
        self._session("a")
        self.client.delete("/api/sessions/a")
        (config.TRASH_DIR / "a.json").write_text(json.dumps({
            "record": {"id": "a", "messages": []}, "deleted_at": time.time() - 10 * 86400,
            "title": "s-a", "bytes": 1}), encoding="utf-8")
        r = self.client.post("/api/trash/settings", json={"max_bytes": 5000, "days": 3})
        self.assertEqual(r.json()["days"], 3)
        self.assertGreaterEqual(r.json()["cleaned"], 1)


if __name__ == "__main__":
    unittest.main()
