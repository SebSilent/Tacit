"""The `.mind` store: versioned SQLite + content-addressed blobs (H-004).

The plan's P1 acceptance drives these tests: migrations run on empty and
re-opened files without harm, event ingestion is idempotent under retries
(no text-equality involved), blobs dedupe by hash and report corruption, a
commit's revision is monotonic, and a fork never mutates its parent mind.
"""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, desk_directives, mind_store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class MindStoreTest(unittest.TestCase):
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

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    # ── schema + migrations ──────────────────────────────────────────────
    def test_create_migrates_and_reopens_idempotently(self):
        info = mind_store.create()
        self.assertTrue(info["mind_id"])
        with mind_store._Conn(info["mind_id"]) as con:
            tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(mind_store._user_version(con),
                             mind_store.SCHEMA_VERSION)
        for t in ("events", "episodes", "entities", "relations", "assertions",
                  "pins", "ledger", "tasks", "scratch", "memory_items",
                  "embeddings", "doctrine", "engrams", "triggers", "commits",
                  "rejected_deltas", "memory_access", "branches", "blobs",
                  "meta"):
            self.assertIn(t, tables, f"missing table {t}")
        # re-open: user_version stays where it is, no statement re-runs harm
        self.assertEqual(mind_store.migrate(info["mind_id"]),
                         mind_store.SCHEMA_VERSION)

    def test_migration_crash_leaves_old_version(self):
        # a failing statement inside a version rolls the whole version back:
        # user_version must still read the old value afterwards
        info = mind_store.create()
        mind = info["mind_id"]
        with mind_store._Conn(mind) as con:
            con.execute("PRAGMA user_version=0")
        # "THIS IS NOT SQL" is genuinely invalid SQLite (a column-named "no"
        # with a type of "such type" would have parsed); the version must
        # roll back whole, leaving user_version at 0.
        broken = dict(mind_store._MIGRATIONS)
        broken[1] = mind_store._V1[:3] + ["THIS IS NOT SQL"]
        with mock.patch.object(mind_store, "_MIGRATIONS", broken):
            with self.assertRaises(sqlite3.OperationalError):
                mind_store.migrate(mind)
        with mind_store._Conn(mind) as con:
            self.assertEqual(mind_store._user_version(con), 0)

    # ── event ingestion (H-005 groundwork) ───────────────────────────────
    def test_event_ingestion_is_idempotent_by_stable_id(self):
        mind = mind_store.create()["mind_id"]
        first = mind_store.record_event(mind, ext_id="req1-step2-call9",
                                        role="tool", text="ls output")
        self.assertTrue(first["inserted"])
        again = mind_store.record_event(mind, ext_id="req1-step2-call9",
                                        role="tool", text="ls output")
        self.assertFalse(again["inserted"])
        self.assertEqual(again["event_id"], first["event_id"])
        # the retry after a different-looking but same-id event is still a no-op
        third = mind_store.record_event(mind, ext_id="req1-step2-call9",
                                        role="tool", text="CHANGED TEXT")
        self.assertFalse(third["inserted"])
        self.assertEqual(third["text"], "ls output")
        # a genuinely new event lands
        new = mind_store.record_event(mind, ext_id="req1-step3-call1",
                                      role="assistant", text="done")
        self.assertTrue(new["inserted"])
        self.assertEqual(mind_store.get_event_by_ext(mind, "req1-step2-call9")
                         ["tokens"], first["tokens"])

    # ── blobs ────────────────────────────────────────────────────────────
    def test_blobs_dedupe_by_hash_and_roundtrip(self):
        mind = mind_store.create()["mind_id"]
        data = b"payload alpha beta \x00\xff"
        h1 = mind_store.put_blob(mind, data, meta={"kind": "kv"})
        h2 = mind_store.put_blob(mind, data)  # same bytes: same hash
        self.assertEqual(h1, h2)
        self.assertEqual(mind_store.get_blob(mind, h1), data)
        with mind_store._Conn(mind) as con:
            rows = con.execute("SELECT count(*) FROM blobs").fetchone()[0]
        self.assertEqual(rows, 1)
        rep = mind_store.check(mind)
        self.assertEqual(rep["missing"], [])
        self.assertEqual(rep["size_mismatch"], [])

    def test_blob_corruption_is_detected_not_silent(self):
        mind = mind_store.create()["mind_id"]
        h = mind_store.put_blob(mind, b"the evidence bytes")
        p = mind_store._blobs_dir(mind) / h[:2] / h
        p.unlink()
        rep = mind_store.verify_blobs(mind)
        self.assertIn(h, rep["missing"])
        # truncate = size mismatch
        mind_store.put_blob(mind, b"another blob")
        h2 = mind_store.put_blob(mind, b"x" * 100)
        (mind_store._blobs_dir(mind) / h2[:2] / h2).write_bytes(b"x" * 50)
        rep = mind_store.verify_blobs(mind)
        self.assertEqual(rep["size_mismatch"], [h2])

    # ── commits: monotonic revisions ─────────────────────────────────────
    def test_commit_revisions_monotonic_and_duplicate_safe(self):
        mind = mind_store.create()["mind_id"]
        r1 = mind_store.commit_delta(mind, commit_id="c-a", delta={"ops": [1]},
                                     base_revision=0)
        self.assertEqual(r1["revision"], 1)
        r2 = mind_store.commit_delta(mind, commit_id="c-b", delta={"ops": []},
                                     base_revision=1)
        self.assertEqual(r2["revision"], 2)
        self.assertEqual(mind_store.revision(mind), 2)
        dup = mind_store.commit_delta(mind, commit_id="c-a", delta={"ops": []},
                                      base_revision=0)
        self.assertFalse(dup["inserted"])
        self.assertEqual(dup["revision"], 1)  # the original's seq, not a new one
        self.assertEqual(mind_store.revision(mind), 2)

    # ── fork / snapshot never mutate the parent ──────────────────────────
    def test_fork_copies_state_and_leaves_parent_untouched(self):
        parent = mind_store.create()["mind_id"]
        mind_store.record_event(parent, ext_id="e1", role="user", text="hello")
        h = mind_store.put_blob(parent, b"attachment")
        child_info = mind_store.fork(parent, title="experiment")
        child = child_info["child"]
        # the child holds the parent's state
        self.assertEqual(mind_store.get_event_by_ext(child, "e1")["text"],
                         "hello")
        self.assertEqual(mind_store.get_blob(child, h), b"attachment")
        # and the lineage row
        with mind_store._Conn(child) as con:
            row = con.execute("SELECT forked_from_mind FROM branches"
                              ).fetchone()
        self.assertEqual(row["forked_from_mind"], parent)
        # new writes to the child never reach the parent
        mind_store.record_event(child, ext_id="e2", role="user", text="child")
        self.assertIsNone(mind_store.get_event_by_ext(parent, "e2"))
        with mind_store._Conn(parent) as con:
            n = con.execute("SELECT count(*) FROM events").fetchone()[0]
        self.assertEqual(n, 1)

    def test_snapshot_is_a_readable_copy(self):
        mind = mind_store.create()["mind_id"]
        mind_store.record_event(mind, ext_id="s1", role="user",
                                text="snapshot me",
                                tokens=3)
        snap = mind_store.snapshot(mind)
        con = sqlite3.connect(snap["snapshot"])
        try:
            con.row_factory = sqlite3.Row
            rows = [dict(r) for r in con.execute(
                "SELECT ext_id, text, tokens FROM events")]
        finally:
            con.close()
        self.assertEqual(rows, [{"ext_id": "s1", "text": "snapshot me",
                                 "tokens": 3}])

    # ── row ingestion (H-005) ────────────────────────────────────────────
    def test_record_rows_uses_stable_prefix_ids_and_folds_replay(self):
        mind = mind_store.create()["mind_id"]
        rows = [{"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "type": "function",
                     "function": {"name": "run_shell",
                                  "arguments": '{"command": "ls"}'}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "ok"},
                {"role": "user", "content": "go again, please"}]
        first = mind_store.record_rows(mind, prefix="s1/turn-ab12",
                                       rows=rows, start_index=3)
        self.assertEqual(first["added"], 3)
        self.assertEqual(mind_store.get_event_by_ext(mind, "s1/turn-ab12/3")
                         ["text"], '[tool call] run_shell({"command": "ls"})')
        self.assertEqual(mind_store.get_event_by_ext(mind, "s1/turn-ab12/4")
                         ["text"], "ok")
        again = mind_store.record_rows(mind, prefix="s1/turn-ab12",
                                       rows=rows, start_index=3)
        self.assertEqual(again["added"], 0)  # replay writes the same ids: a fold
        # empty-content, no-call rows index nothing but still consume their index
        res = mind_store.record_rows(mind, prefix="s1/turn-ab12",
                                     rows=[{"role": "assistant", "content": ""}],
                                     start_index=6)
        self.assertEqual(res["added"], 0)

    # ── pins (H-006) ─────────────────────────────────────────────────────
    def test_pins_are_immutable_observations_latest_per_key(self):
        mind = mind_store.create()["mind_id"]
        r1 = mind_store.put_pin(mind, key="pool.size", kind="value", value="8",
                                evidence=["ev:1"], source_event="s1/turn-a/0")
        self.assertTrue(r1["ok"])
        r2 = mind_store.put_pin(mind, key="pool.size", kind="value", value="16")
        self.assertTrue(r2["ok"])
        self.assertNotEqual(r1["pin_id"], r2["pin_id"])
        pins = mind_store.get_pins(mind)
        self.assertEqual([p["value"] for p in pins], ["16"])  # latest per key
        # history survives in the table
        with mind_store._Conn(mind) as con:
            n = con.execute("SELECT count(*) FROM pins").fetchone()[0]
        self.assertEqual(n, 2)
        # rejection: unknown kind, empty value
        self.assertFalse(mind_store.put_pin(mind, key="x", kind="banana",
                                            value="v")["ok"])
        self.assertFalse(mind_store.put_pin(mind, key="x", kind="value",
                                            value="  ")["ok"])

    # ── assertions (H-006) ───────────────────────────────────────────────
    def test_assertion_supersession_keeps_history_with_links(self):
        mind = mind_store.create()["mind_id"]
        a = mind_store.record_assertion(mind, subject_path="project.database",
                                        predicate="pool_size", object_value="8",
                                        origin="user", confidence=1.0)
        aid = a["assertion"]["assertion_id"]
        sup = mind_store.supersede_assertion(mind, aid,
                                             subject_path="project.database",
                                             predicate="pool_size",
                                             object_value="16", origin="tool")
        self.assertTrue(sup["ok"])
        self.assertEqual(sup["assertion"]["supersedes_id"], aid)
        self.assertEqual(sup["assertion"]["status"], "active")
        active = mind_store.active_assertions(mind, "project.database")
        self.assertEqual([r["object_value"] for r in active], ["16"])
        with mind_store._Conn(mind) as con:
            rows = con.execute("SELECT status FROM assertions ORDER BY"
                               " assertion_id").fetchall()
        self.assertEqual([r["status"] for r in rows], ["superseded", "active"])
        self.assertFalse(mind_store.supersede_assertion(
            mind, 99999, subject_path="p", predicate="q", object_value="v")["ok"])

    # ── ledger/tasks/scratch (H-007) ─────────────────────────────────────
    def test_ledger_projection_records_current_with_revision(self):
        mind = mind_store.create()["mind_id"]
        mind_store.commit_delta(mind, commit_id="c-1", delta={"ops": []},
                                base_revision=0)
        r = mind_store.ledger_upsert(mind, path="project.database.pool_size",
                                     value="16", evidence=["ev:44"],
                                     commit_id="c-1")
        self.assertEqual(r["revision"], 1)
        mind_store.commit_delta(mind, commit_id="c-2", delta={"ops": []},
                                base_revision=1)
        r2 = mind_store.ledger_upsert(mind, path="project.database.pool_size",
                                      value="24", commit_id="c-2")
        self.assertEqual(r2["revision"], 2)
        rows = mind_store.ledger_all(mind)
        self.assertEqual(rows, [{"path": "project.database.pool_size",
                                 "value": "24", "status": "active",
                                 "revision": 2, "commit_id": "c-2",
                                 "updated": rows[0]["updated"],
                                 "evidence": "[]"}])
        self.assertIsNotNone(mind_store.ledger_get(mind,
                                                   "project.database.pool_size"))
        self.assertIsNone(mind_store.ledger_get(mind, "no.such.path"))

    def test_tasks_stack_and_status_validation(self):
        mind = mind_store.create()["mind_id"]
        parent = mind_store.task_add(mind, title="ship the thing", goal="v1")
        child = mind_store.task_add(mind, title="write tests",
                                    parent_id=parent["task_id"])
        self.assertEqual(child["status"], "open")
        rows = mind_store.task_list(mind)
        self.assertEqual(len(rows), 2)
        # order by (created, task_id) is nondeterministic when both were born
        # in the same clock tick: assert the STACK by linkage, not position
        by_id = {r["task_id"]: r for r in rows}
        self.assertIsNone(by_id[parent["task_id"]]["parent_id"])
        self.assertEqual(by_id[child["task_id"]]["parent_id"],
                         parent["task_id"])
        done = mind_store.task_set_status(mind, child["task_id"], "done")
        self.assertEqual(done["status"], "done")
        still_open = mind_store.task_list(mind)
        self.assertEqual([r["task_id"] for r in still_open],
                         [parent["task_id"]])
        self.assertFalse(mind_store.task_set_status(mind, child["task_id"],
                                                    "banana")["ok"])
        self.assertFalse(mind_store.task_set_status(mind, "task-nope",
                                                    "done")["ok"])

    def test_scratch_survives_and_expires(self):
        mind = mind_store.create()["mind_id"]
        mind_store.scratch_set(mind, "frontier", "hop-2 pending: mem:abc")
        mind_store.scratch_set(mind, "temp", "stale note", expires=0.0)
        self.assertEqual(mind_store.scratch_all(mind),
                         {"frontier": "hop-2 pending: mem:abc"})
        mind_store.scratch_set(mind, "frontier", "hop-3 pending")
        self.assertEqual(mind_store.scratch_all(mind)["frontier"],
                         "hop-3 pending")
        # expired rows live until read and die on read
        self.assertNotIn("temp", mind_store.scratch_all(mind))

    # ── the commit pipeline (H-012, P4 acceptance) ───────────────────────
    def test_commit_applies_atomically_and_advances_revision(self):
        mind = mind_store.create()["mind_id"]
        r = mind_store.apply_commit(mind, commit_id="c-ok",
                                    delta={"ops": [
                                        {"op": "save", "key": "pool.notes",
                                         "tier": "L2", "body": "grew to 16"},
                                        {"op": "pin", "key": "pool.size",
                                         "kind": "value", "value": "16"},
                                        {"op": "drop_scratch", "key": "front"}]},
                                    base_revision=0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["revision"], 1)
        self.assertEqual(mind_store.revision(mind), 1)
        # save → memory item + ledger projection; pin → pins row
        rows = mind_store.memory_search(mind, "grew to 16")
        self.assertTrue(rows)
        self.assertEqual(rows[0]["kind"], "saved")
        self.assertEqual(mind_store.ledger_get(mind, "save.pool.notes")["value"],
                         "grew to 16")
        pins = mind_store.get_pins(mind)
        self.assertEqual([p["value"] for p in pins], ["16"])
        # drop_scratch on an absent key is fine (idempotent)
        with mind_store._Conn(mind) as con:
            scratch = con.execute("SELECT count(*) FROM scratch").fetchone()[0]
        self.assertEqual(scratch, 0)
        # the commit row is the reconstructable record (P4): both ops replayable
        rep = mind_store.recent_commit_verdicts(mind, limit=1)
        self.assertEqual(rep[0]["kind"], "commit")
        self.assertEqual(rep[0]["revision"], 1)

    def test_stale_base_revision_is_rejected_never_applied(self):
        mind = mind_store.create()["mind_id"]
        mind_store.apply_commit(mind, commit_id="c-1",
                                delta={"ops": [{"op": "save", "key": "a.a",
                                                "tier": "L1", "body": "v1"}]},
                                base_revision=0)
        # a worker that read revision 0 now proposes against revision 1
        r = mind_store.apply_commit(mind, commit_id="c-stale",
                                    delta={"ops": [{"op": "save", "key": "b.b",
                                                    "tier": "L1", "body": "v"}]},
                                    base_revision=0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "stale_revision")
        self.assertEqual(mind_store.revision(mind), 1)  # unchanged
        # the rejected delta is inspectable with its why
        rep = mind_store.recent_commit_verdicts(mind)
        self.assertTrue(any(v["kind"] == "rejection"
                            and v["reason"] == "stale_revision" for v in rep))
        self.assertIsNone(mind_store.ledger_get(mind, "save.b.b"),
                          "a rejected proposal must not land")

    def test_two_workers_cannot_silently_overwrite_each_other(self):
        mind = mind_store.create()["mind_id"]
        ok1 = mind_store.apply_commit(mind, commit_id="w-1",
                                      delta={"ops": [{"op": "save", "key": "x.x",
                                                      "tier": "L2",
                                                      "body": "worker one"}]},
                                      base_revision=0)
        ok2 = mind_store.apply_commit(mind, commit_id="w-2",
                                      delta={"ops": [{"op": "save", "key": "x.x",
                                                      "tier": "L2",
                                                      "body": "worker two"}]},
                                      base_revision=0)  # read the same base!
        self.assertTrue(ok1["ok"])
        self.assertFalse(ok2["ok"])
        self.assertEqual(ok2["reason"], "stale_revision")
        self.assertEqual(mind_store.ledger_get(mind, "save.x.x")["value"],
                         "worker one")

    def test_hallucinated_or_malformed_ops_cannot_commit(self):
        mind = mind_store.create()["mind_id"]
        bad = [
            ({"ops": [{"op": "nuke", "key": "x.x"}]}, "invalid_op"),
            ({"ops": [{"op": "save", "key": "Bad Key!", "tier": "L1",
                       "body": "v"}]}, "invalid_op"),
            ({"ops": [{"op": "pin", "key": "p.p", "kind": "banana",
                       "value": "v"}]}, "invalid_op"),
            ({"ops": [{"op": "save", "key": "s.s", "tier": "L1",
                       "body": "x" * 4001}]}, "too_large"),
            ({"ops": []}, "invalid_op"),
        ]
        for i, (delta, reason) in enumerate(bad):
            r = mind_store.apply_commit(mind, commit_id=f"c-bad-{i}",
                                        delta=delta, base_revision=0)
            self.assertFalse(r["ok"], f"{delta} must not commit")
            self.assertEqual(r["reason"], reason)
            self.assertTrue(any(v['reject_id'] == f'c-bad-{i}'
                                for v in mind_store.recent_commit_verdicts(mind)),
                            f"{delta} must be inspectable")
        self.assertEqual(mind_store.revision(mind), 0)
        # a rejection does not reserve the id: a CORRECTED proposal may reuse it
        r2 = mind_store.apply_commit(mind, commit_id="c-bad-0",
                                     delta={"ops": [{"op": "save", "key": "k.k",
                                                     "tier": "L1", "body": "v"}]},
                                     base_revision=0)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["revision"], 1)
        # an ACCEPTED commit id retried must not double-commit (idempotent)
        r3 = mind_store.apply_commit(mind, commit_id="c-bad-0",
                                     delta={"ops": [{"op": "save", "key": "k.k",
                                                     "tier": "L1",
                                                     "body": "changed"}]},
                                     base_revision=1)
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["reason"], "duplicate_key")
        self.assertEqual(mind_store.ledger_get(mind, "save.k.k")["value"], "v")

    def test_ledger_projection_earns_a_revision_line(self):
        mind = mind_store.create()["mind_id"]
        mind_store.apply_commit(mind, commit_id="c-a",
                                delta={"ops": [{"op": "save", "key": "k1",
                                                "tier": "L1", "body": "one"}]},
                                base_revision=0)
        mind_store.apply_commit(mind, commit_id="c-b",
                                delta={"ops": [{"op": "save", "key": "k1",
                                                "tier": "L1", "body": "two"}]},
                                base_revision=1)
        rows = mind_store.ledger_all(mind)
        self.assertEqual(rows[0]["revision"], 2)
        self.assertEqual(rows[0]["value"], "two")
        self.assertEqual(rows[0]["commit_id"], "c-b")
        # and reconstruction from commits (P4): replay both deltas
        with mind_store._Conn(mind) as con:
            for r in con.execute("SELECT delta FROM commits ORDER BY seq"):
                pass  # deltas are stored; H-017 inspector replays them

    # ── lifecycle ────────────────────────────────────────────────────────
    def test_drop_removes_everything_but_only_its_own_dir(self):
        m1 = mind_store.create()["mind_id"]
        m2 = mind_store.create()["mind_id"]
        self.assertTrue(mind_store.drop(m1))
        self.assertFalse(mind_store._dir(m1).exists())
        self.assertTrue(mind_store._dir(m2).exists())


class CommitPipelineWireTest(unittest.TestCase):
    """parse_reply → commit_parsed_delta: the H-012 wiring end to end."""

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

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def test_accepted_delta_commits_and_verdicts_cite_the_seq(self):
        p = desk_directives.parse_reply(
            '[DELTA]\n{"base_revision":"0","ops":[{"op":"save","key":"n.n",'
            '"tier":"L2","body":"the number is 42"}]}\n[/DELTA]')
        r = desk_directives.commit_parsed_delta(self.mind, p)
        self.assertTrue(r["ok"])
        self.assertEqual(r["revision"], 1)
        self.assertEqual(
            mind_store.ledger_get(self.mind, "save.n.n")["value"],
            "the number is 42")
        # the next desk's LEDGER shows D-<seq> verdict
        lines = [v for v in mind_store.recent_commit_verdicts(self.mind)]
        self.assertEqual(lines[0]["kind"], "commit")
        self.assertEqual(lines[0]["seq"], 1)

    def test_broken_delta_fails_to_a_rejection_with_the_parse_reason(self):
        p = desk_directives.parse_reply(
            '[DELTA]\n{"base_revision":"0","ops":[{"op":"nuke","key":"x"}]}\n'
            '[/DELTA]')
        r = desk_directives.commit_parsed_delta(self.mind, p)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "invalid_op")
        self.assertEqual(mind_store.revision(self.mind), 0)
        rep = mind_store.recent_commit_verdicts(self.mind)
        self.assertTrue(any(v["kind"] == "rejection"
                            and v["reason"] == "invalid_op" for v in rep))

    def test_stale_revision_through_the_wiring(self):
        desk_directives.commit_parsed_delta(self.mind, desk_directives.parse_reply(
            '[DELTA]\n{"base_revision":"0","ops":[{"op":"save","key":"a.a",'
            '"tier":"L1","body":"one"}]}\n[/DELTA]'))
        r = desk_directives.commit_parsed_delta(self.mind, desk_directives.parse_reply(
            '[DELTA]\n{"base_revision":"0","ops":[{"op":"save","key":"b.b",'
            '"tier":"L1","body":"two"}]}\n[/DELTA]'))
        self.assertEqual(r["reason"], "stale_revision")

    # ── integrity ────────────────────────────────────────────────────────
    def test_check_passes_on_healthy_mind(self):
        mind = mind_store.create()["mind_id"]
        mind_store.record_event(mind, ext_id="x1", role="user", text="ok")
        rep = mind_store.check(mind)
        self.assertEqual(rep["quick_check"], "ok")
        self.assertEqual(rep["foreign_key_violations"], [])
        self.assertEqual(rep["missing"], [])
