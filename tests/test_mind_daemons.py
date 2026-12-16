"""Memory daemons (H-013): restartable, idempotent, bounded, state-safe.

The plan's P5 acceptance drives these: killing a daemon mid-job is
recoverable (checkpoints); duplicate processing never duplicates records;
prefetch never alters authoritative state; consolidation never deletes L0
evidence or pins; doctrine drafts are diffable and never auto-approved.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, mind_daemons, mind_store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class DaemonsTest(unittest.TestCase):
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
        # seed events + memories deterministically
        for i in range(6):
            mind_store.record_event(self.mind, ext_id=f"req/{i}",
                                    role="user" if i % 2 == 0 else "assistant",
                                    text=f"AuthService pool grew; item {i}")
            mind_store.memory_add(self.mind, tier="L2", kind="fact",
                                  text=f"mem {i}: AuthService uses SQLite",
                                  salience=1.0 + i * 0.1, source_event=f"req/{i}")

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    # ── indexer ──────────────────────────────────────────────────────────
    def test_indexer_is_idempotent_and_checkpoints(self):
        a = mind_daemons.indexer_pass(self.mind, batch=100)
        self.assertTrue(a["ok"])
        self.assertEqual(a["scanned"], 6)
        self.assertGreater(a["relations"], 0)
        again = mind_daemons.indexer_pass(self.mind, batch=100)
        self.assertEqual(again["scanned"], 0, "checkpoint consumed the batch")
        self.assertEqual(again["relations"], 0)
        # the checkpoint lives in meta
        with mind_store._Conn(self.mind) as con:
            row = con.execute("SELECT value FROM meta WHERE key="
                              "'daemon.indexer.through_id'").fetchone()
        self.assertEqual(row["value"], str(a["through_id"]))

    def test_indexer_killed_mid_job_recovers_next_run(self):
        # batch=2 twice, then the rest: every stop point is a checkpoint
        n_rel = 0
        n_rel += mind_daemons.indexer_pass(self.mind, batch=2)["relations"]
        n_rel += mind_daemons.indexer_pass(self.mind, batch=2)["relations"]
        n_rel += mind_daemons.indexer_pass(self.mind, batch=2)["relations"]
        # identical total to one unbounded pass over the same events
        fresh = mind_store.create()["mind_id"]
        for i in range(6):
            mind_store.record_event(fresh, ext_id=f"req/{i}", role="user",
                                    text=f"AuthService pool grew; item {i}")
        one = mind_daemons.indexer_pass(fresh, batch=100)["relations"]
        self.assertEqual(n_rel, one, "restarts must not lose or duplicate "
                                     "entity relations")

    def test_indexer_traces_relations_to_immutable_events(self):
        mind_daemons.indexer_pass(self.mind)
        with mind_store._Conn(self.mind) as con:
            rels = con.execute("SELECT subject, object, evidence FROM"
                               " relations LIMIT 1").fetchone()
            ev = con.execute("SELECT ext_id FROM events WHERE ext_id=?",
                             (rels["object"],)).fetchone()
        self.assertIsNotNone(ev, "every relation cites a real event")

    # ── contradiction hunter ─────────────────────────────────────────────
    def test_contradiction_hunter_opens_folds_and_resolves(self):
        a = mind_store.record_assertion(self.mind, subject_path="db.pool",
                                        predicate="size", object_value="8",
                                        origin="user")
        b = mind_store.record_assertion(self.mind, subject_path="db.pool",
                                        predicate="size", object_value="16",
                                        origin="tool")
        opened = mind_daemons.contradiction_pass(self.mind)["opened"]
        self.assertGreaterEqual(opened, 1)
        cf = mind_daemons.open_conflicts(self.mind)
        self.assertTrue(cf)
        opened2 = mind_daemons.contradiction_pass(self.mind)["opened"]
        self.assertEqual(opened2, 0, "the same pair must fold, not re-open")
        self.assertEqual(len(mind_daemons.open_conflicts(self.mind)),
                         len(cf))
        self.assertTrue(mind_daemons.resolve_conflict(self.mind, cf[0]["conflict_id"],
                                                      "c-resolve"))
        self.assertEqual(mind_daemons.open_conflicts(self.mind), [])
        _c = mind_store.supersede_assertion(
            self.mind, a["assertion"]["assertion_id"],
            subject_path="db.pool", predicate="size", object_value="16")
        self.assertTrue(_c["ok"])
        # superseded pairs no longer contradict
        self.assertEqual(mind_daemons.contradiction_pass(self.mind)["opened"], 0)

    # ── prefetcher ───────────────────────────────────────────────────────
    def test_prefetch_never_alters_authoritative_state_and_tracks_hits(self):
        item = mind_store.memory_add(self.mind, tier="L1", kind="fact",
                                     text="the migration plan for tomorrow",
                                     salience=3.0)
        ref = f"mem:{item['item_id']}"
        with mind_store._Conn(self.mind) as con:
            con.execute("INSERT INTO memory_access (ts, op, query, refs) VALUES"
                        " (?,?,?,?)", (mind_store.now(), "read", "manual",
                                       repr([ref])))
        before = mind_store.ledger_all(self.mind)
        pins_before = mind_store.get_pins(self.mind)
        r = mind_daemons.prefetch_pass(self.mind)
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(r["predicted"], 1)
        self.assertEqual(mind_store.ledger_all(self.mind), before,
                         "prefetch must not mutate the ledger")
        self.assertEqual(mind_store.get_pins(self.mind), pins_before)
        # the prediction is in the log with its source
        with mind_store._Conn(self.mind) as con:
            row = con.execute("SELECT op, query, refs FROM memory_access"
                              " WHERE op='prefetch' ORDER BY access_id"
                              " DESC LIMIT 1").fetchone()
        self.assertEqual(row["op"], "prefetch")
        self.assertIn(ref, mind_daemons._parse_refs(row["refs"]))
        # a later real access that matches → hit, not waste
        with mind_store._Conn(self.mind) as con:
            con.execute("INSERT INTO memory_access (ts, op, query, refs) VALUES"
                        " (?,?,?,?)", (mind_store.now(), "read", "after",
                                       repr([ref])))
        stats = mind_daemons.prefetch_stats(self.mind)
        self.assertGreaterEqual(stats["hits"], 1)
        self.assertGreaterEqual(stats["prefetches"], 1)

    # ── consolidator ─────────────────────────────────────────────────────
    def test_consolidator_merges_duplicates_without_deleting_l0_or_pins(self):
        blob = mind_store.put_blob(self.mind, b"raw evidence bytes")
        with mind_store._Conn(self.mind) as con:
            con.execute("INSERT INTO memory_items (item_id, ts, tier, kind,"
                        " text, salience, blob_hash) VALUES (?,?,?,?,?,?,?)",
                        ("mem-l0-1", mind_store.now(), "L0", "raw",
                         "dup text", 1.0, blob))
            con.execute("INSERT INTO memory_items (item_id, ts, tier, kind,"
                        " text, salience, blob_hash) VALUES (?,?,?,?,?,?,?)",
                        ("mem-l0-2", mind_store.now(), "L0", "raw",
                         "dup text", 1.0, blob))
        mind_store.memory_add(self.mind, tier="L2", kind="fact",
                              text="the deploy failed at 4 am", salience=2.0)
        mind_store.memory_add(self.mind, tier="L1", kind="fact",
                              text="the deploy failed at 4 am", salience=1.0)
        r = mind_daemons.consolidator_pass(self.mind)
        self.assertGreaterEqual(r["merged"], 1)
        # archived duplicate exists as a row (never deleted), keeper strongest
        with mind_store._Conn(self.mind) as con:
            kept = con.execute("SELECT salience, archived FROM memory_items"
                               " WHERE tier='L2' AND text='the deploy failed"
                               " at 4 am'").fetchone()
            l0 = con.execute("SELECT item_id FROM memory_items WHERE tier='L0'"
                             " AND archived=0").fetchall()
        self.assertIsNotNone(kept)
        self.assertEqual(kept["archived"], 0)  # the strongest survived
        self.assertEqual(len(l0), 2, "L0 rows are never archived by daemons")
        self.assertEqual(mind_store.get_blob(self.mind, blob),
                         b"raw evidence bytes")

    def test_consolidator_tiers_by_statistics_not_clock(self):
        hot = mind_store.memory_add(self.mind, tier="L2", kind="fact",
                                    text="hot item worth promoting",
                                    salience=3.5, source_event="src")
        with mind_store._Conn(self.mind) as con:
            con.execute("UPDATE memory_items SET hits=2 WHERE item_id=?",
                        (hot["item_id"],))
        cold = mind_store.memory_add(self.mind, tier="L1", kind="fact",
                                     text="cold item never touched",
                                     salience=0.1)
        r = mind_daemons.consolidator_pass(self.mind)
        self.assertGreaterEqual(r["promoted"], 1)
        self.assertGreaterEqual(r["demoted"], 1)
        with mind_store._Conn(self.mind) as con:
            t_hot = con.execute("SELECT tier FROM memory_items WHERE item_id=?",
                                (hot["item_id"],)).fetchone()[0]
            t_cold = con.execute("SELECT tier FROM memory_items WHERE item_id=?",
                                 (cold["item_id"],)).fetchone()[0]
        self.assertEqual(t_hot, "L1")
        self.assertEqual(t_cold, "L2")

    def test_consolidator_drafts_doctrine_never_approves(self):
        for i in range(3):
            mind_store.apply_commit(self.mind, commit_id=f"c-{i}",
                                    delta={"ops": [{"op": "save",
                                                    "key": "deploy.run",
                                                    "tier": "L2",
                                                    "body": f"step {i}: run the checker first"}]},
                                    base_revision=i)
        r = mind_daemons.consolidator_pass(self.mind)
        self.assertGreaterEqual(r["doctrine_drafted"], 1)
        with mind_store._Conn(self.mind) as con:
            doc = con.execute("SELECT status, version, title FROM doctrine"
                              " LIMIT 1").fetchone()
        self.assertEqual(doc["status"], "draft",
                         "no unreviewed semantic doctrine merge")
        self.assertEqual(doc["version"], 1)  # one draft per key content: v1
        self.assertIn("procedure:deploy.run", doc["title"])
        # re-run folds (same body hash → same doctrine id), drafts diffable
        self.assertEqual(mind_daemons.consolidator_pass(
            self.mind)["doctrine_drafted"], 0)

    # ── the whole family ────────────────────────────────────────────────
    def test_run_all_is_safe_with_daemons_stopped_and_minds_empty(self):
        mind = mind_store.create()["mind_id"]  # empty: nothing to do anywhere
        res = mind_daemons.run_all(mind)
        self.assertTrue(all(v["ok"] for v in res.values()))
        check = mind_store.check(mind)
        self.assertEqual(check["quick_check"], "ok")
        # and the main correctness path (ledger/pins/commits) is untouched
        self.assertEqual(mind_store.revision(mind), 0)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
