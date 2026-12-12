"""Session-episodic memory: a 16k-context model that behaves as if it remembers
a 200k+ token session.

The point of the subsystem is NOT RAG for its own sake - it is that the model
only ever sees a compact, freshly assembled working prompt, while the real
conversation lives in a per-session SQLite store and the relevant slice is
paged back in. These tests simulate a long session and assert the properties
that make that safe: the prompt stays bounded, old facts are still retrievable,
summaries accumulate, memory survives a restart, and a question about early
context is answered from the paged slice - never from the full transcript.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, context_capsule, session_memory, tokens  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


def _load_plugin():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "tacit_test_bonsai_mem", ROOT / "backend" / "plugins" / "bonsai.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SessionMemoryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        home = Path(self._tmp.name) / "home"
        home.mkdir()
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        session_memory.set_enabled(True)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _long_session(self, sid):
        """Many turns: an early decision, scattered facts, corrections, and later
        references back to them - the shape of a 200k-token working session."""
        turns = [
            ("user", "We decided to use SQLite for the store, not Postgres. "
                     "The connection pool is capped at 8."),
            ("assistant", "SQLite with a pool of 8, noted."),
            ("user", "PaymentService handles refunds through Stripe."),
            ("assistant", "Recorded: refunds via Stripe in PaymentService."),
            ("user", "The deploy target is the edge cluster on port 8443."),
        ]
        # filler turns that push the early facts far back in the transcript
        for i in range(40):
            turns.append(("user", f"step {i}: ran the tests, {i} passed, moving on to module {i}."))
            turns.append(("assistant", f"ok, module {i} complete, next is {i + 1}."))
        # a correction that contradicts an early fact
        turns.append(("user", "No, actually never mind the pool of 8 - use a pool of 16 instead."))
        # a reference to something from the very start
        turns.append(("user", "remind me what we chose for the store and the refund path"))
        for sid_turn in turns:
            session_memory.record(sid, [dict(zip(("role", "content"), sid_turn))])
        return turns

    def test_prompt_stays_within_budget(self):
        sid = "long-1"
        self._long_session(sid)
        # a big raw tail (what the model would otherwise drown in) + memory slice
        mem = session_memory.build_context(sid, "store refunds pool", budget=900)
        tail = [{"role": r, "content": c} for r, c in
                [("user", "x" * 2000)] * 30]
        rows = context_capsule.view(
            {"role": "system", "content": "standing prompt" * 50},
            "ship the memory subsystem", "TASK STATE: goal=ship", tail,
            budget_chars=16000, memory=mem)
        total = sum(len(str(r.get("content") or "")) for r in rows)
        self.assertLessEqual(total, 16000, "assembled prompt must fit the 16k window")
        self.assertTrue(any("SESSION MEMORY" in str(r.get("content")) for r in rows),
                        "the memory slice must be present in the prompt")

    def test_old_facts_retrievable(self):
        sid = "long-2"
        self._long_session(sid)
        hits = session_memory.recall(sid, "SQLite store")
        self.assertTrue(hits, "early decision must still be retrievable after 80 turns")
        self.assertTrue(any("SQLite" in h["text"] for h in hits))
        # refund path from turn 3, far back, still found
        r2 = session_memory.recall(sid, "PaymentService Stripe refunds")
        self.assertTrue(any("Stripe" in h["text"] for h in r2))

    def test_summaries_accumulate(self):
        sid = "long-3"
        self._long_session(sid)
        rep = session_memory.report(sid)
        self.assertGreater(rep["counts"]["events"], 40)
        self.assertGreaterEqual(rep["counts"]["summaries"], 1,
                                "a rolling session summary should exist")

    def test_persists_after_restart(self):
        sid = "long-4"
        self._long_session(sid)
        # "restart": a brand-new connection to the same file (every call opens
        # one, but force the module to forget any cached state by re-importing)
        import importlib
        importlib.reload(session_memory)
        session_memory.set_enabled(True)
        hits = session_memory.recall(sid, "edge cluster 8443")
        self.assertTrue(any("8443" in h["text"] for h in hits),
                        "memory must survive a process restart (SQLite on disk)")

    def test_answers_from_slice_not_full_transcript(self):
        sid = "long-5"
        self._long_session(sid)
        mem = session_memory.build_context(sid, "what did we choose for the store and refunds")
        self.assertIn("SQLite", mem)
        self.assertIn("Stripe", mem)
        # yet the slice is tiny compared to the whole transcript
        full = session_memory.report(sid)["transcript_tokens"]
        self.assertLess(tokens.estimate_tokens(mem), full)
        self.assertLessEqual(tokens.estimate_tokens(mem),
                             session_memory.inject_budget() + 5)

    def test_memory_tool_dispatch(self):
        plugin = _load_plugin()
        ctx = {"session": "tool-1", "project": str(self._tmp.name)}
        session_memory.record("tool-1", [{"role": "user", "content": "The API key is in secrets.json"}])
        out = plugin.call("memory", {"action": "recall", "query": "API key"}, ctx)
        self.assertIn("secrets.json", out)
        r = plugin.call("memory", {"action": "remember", "fact": "Deploys run at midnight",
                                   "kind": "decision"}, ctx)
        self.assertIn("remembered", r)
        rep = plugin.call("memory", {"action": "report"}, ctx)
        self.assertIn("memory:", rep)
        ts = plugin.call("memory", {"action": "task_state", "key": "phase", "value": "1"}, ctx)
        self.assertIn("phase", ts)
        q = plugin.call("memory", {"action": "query_task_state"}, ctx)
        self.assertIn("phase: 1", q)

    def test_disabled_leaves_prompt_unchanged(self):
        session_memory.set_enabled(False)
        self.assertFalse(session_memory.enabled())
        # the capsule with no memory is byte-identical to before the param
        rows = context_capsule.view({"role": "system", "content": "s"}, "goal",
                                    "state", [], budget_chars=8000)
        self.assertNotIn("SESSION MEMORY", json_dumps(rows))


class MaintenanceTest(unittest.TestCase):
    """Phase 2: forgetting and contradiction handling run automatically, safely."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        home = Path(self._tmp.name) / "home"
        home.mkdir()
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        session_memory.set_enabled(True)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _age_fact(self, fid, days):
        import sqlite3
        con = sqlite3.connect(str(config.HOME / "session_memory.db"))
        con.execute("UPDATE facts SET ts=?, salience=0.3, hits=0 WHERE id=?",
                    (session_memory._now() - days * 86400, fid))
        con.commit(); con.close()

    def test_auto_maintenance_throttle(self):
        sid = "maint-throttle"
        # below the threshold: a record must NOT run maintenance
        r1 = session_memory.record(sid, [{"role": "user", "content":
                                         "We decided to keep the ledger in Postgres for now"}])
        self.assertIsNone(r1.get("maintained"), "no maintenance before the threshold")
        # cross the threshold: some record() in this batch runs it inline
        triggered = False
        for i in range(session_memory.MAINTAIN_EVERY_EVENTS + 2):
            r = session_memory.record(sid, [{"role": "user", "content":
                                             f"step {i}: ran the tests and moved to module {i} done"}])
            if r.get("maintained"):
                triggered = True
        self.assertTrue(triggered, "maintenance fired automatically once enough events piled up")

    def test_dedupe_merge(self):
        sid = "maint-dedupe"
        session_memory.remember(sid, "The gateway sits behind Cloudflare", kind="fact")
        session_memory.remember(sid, "The gateway sits behind Cloudflare", kind="fact")
        res = session_memory.maintain(sid, force=True)
        self.assertGreaterEqual(res["merged"], 1)
        rep = session_memory.report(sid)
        self.assertEqual(rep["active_facts"], 1)
        self.assertGreaterEqual(rep["archived_facts"], 1)
        # the merged survivor is still retrievable
        self.assertTrue(any("Cloudflare" in h["text"] for h in session_memory.recall(sid, "Cloudflare gateway")))

    def test_archiving_of_stale(self):
        sid = "maint-archive"
        session_memory.remember(sid, "An old throwaway note about the weather today", kind="fact")
        # find the fact and age it past the archive window with no hits
        rep = session_memory.report(sid)
        fid = None
        import sqlite3
        con = sqlite3.connect(str(config.HOME / "session_memory.db"))
        row = con.execute("SELECT id FROM facts WHERE session=? ORDER BY id DESC LIMIT 1",
                          (sid,)).fetchone()
        con.close()
        fid = row[0]
        self._age_fact(fid, days=30)
        res = session_memory.maintain(sid, force=True)
        self.assertGreaterEqual(res["archived"], 1, "a stale, never-retrieved, low-salience fact archives")
        self.assertNotIn(fid, [h["id"] for h in session_memory.recall(sid, "weather")],
                         "archived facts are not retrieved")

    def test_contradiction_flagging(self):
        sid = "maint-contra"
        session_memory.record(sid, [{"role": "user", "content": "We use Postgres for the primary store."}])
        session_memory.record(sid, [{"role": "user", "content": "No, we do not use Postgres anymore."}])
        res = session_memory.maintain(sid, force=True)
        self.assertTrue(res["contradictions"], "a newer negating fact flags the older as superseded")
        rep = session_memory.report(sid)
        self.assertGreaterEqual(rep["superseded_facts"], 1)

    def test_maintain_is_idempotent_and_safe(self):
        sid = "maint-idem"
        session_memory.record(sid, [{"role": "user", "content": "We decided to ship on Fridays."}])
        a = session_memory.maintain(sid, force=True)
        b = session_memory.maintain(sid, force=True)
        self.assertTrue(a["ok"] and b["ok"])
        self.assertEqual(b.get("merged", 0), 0, "second pass finds nothing new to merge")

    def test_report_exposes_maintenance(self):
        sid = "maint-report"
        session_memory.maintain(sid, force=True)
        rep = session_memory.report(sid)
        self.assertIn("maintenance", rep)
        self.assertEqual(rep["maintenance"]["every"], session_memory.MAINTAIN_EVERY_EVENTS)
        self.assertGreaterEqual(rep["maintenance"]["maintained_at"], 0)

    def test_maintain_tool_action(self):
        plugin = _load_plugin()
        ctx = {"session": "maint-tool", "project": str(self._tmp.name)}
        session_memory.remember("maint-tool", "Cache lives in Redis", kind="decision")
        session_memory.remember("maint-tool", "Cache lives in Redis", kind="decision")
        out = plugin.call("memory", {"action": "maintain"}, ctx)
        self.assertIn("maintenance:", out)
        self.assertIn("merged", out)


class StressTest(unittest.TestCase):
    """End-to-end: a long, messy session under a strict 16k window, across
    restarts, with many entities, repeated facts, contradictions and staleness."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._keys = state_paths(config)
        self._orig = {k: getattr(config, k) for k in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        home = Path(self._tmp.name) / "home"
        home.mkdir()
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        session_memory.set_enabled(True)

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def test_long_messy_session_under_16k(self):
        sid = "stress-1"
        # an early anchor fact we must still reach after hundreds of turns
        session_memory.record(sid, [{"role": "user",
            "content": "We decided the primary database is Postgres, hosted on RDS."}])
        # many distinct entities + repeated facts + contradictions, in batches
        entities = ["PaymentService", "AuthService", "BillingService", "SearchService",
                    "InventoryService", "NotifyService", "ReportService", "GatewayService"]
        for turn in range(120):
            ent = entities[turn % len(entities)]
            rows = [
                {"role": "user", "content": f"{ent} now caps its connection pool at {turn % 20}."},
                {"role": "assistant", "content": f"Noted, {ent} pool set to {turn % 20}."},
                # a deliberately repeated fact every 10 turns (should dedupe)
                {"role": "user", "content": "The deploy target is the edge cluster on port 8443."},
            ]
            if turn % 25 == 0:
                # a contradiction against an earlier claim about the same entity:
                # the positive statement first, then the later negation that
                # supersedes it (the realistic order).
                rows.append({"role": "user",
                             "content": f"{ent} uses the old retry policy for all calls."})
                rows.append({"role": "user",
                             "content": f"No, {ent} does not use the old retry policy anymore."})
            session_memory.record(sid, rows)

        rep = session_memory.report(sid)
        # maintenance ran automatically (throttled) across 120 turns
        self.assertGreater(rep["maintenance"]["last_seq"], 0, "automatic maintenance fired")
        # repeated facts merged: the exact "edge cluster 8443" line ran 120 times
        # but must not be 120 active facts
        active_8443 = sum(1 for f in session_memory.recall(sid, "edge cluster 8443",
                                                            limit_facts=50)
                          if "8443" in f["text"])
        self.assertLessEqual(active_8443, 2, "repeated facts merged, not kept 120x")
        # contradictions flagged somewhere across the entities
        self.assertGreaterEqual(rep["superseded_facts"], 1, "contradictions were flagged")
        # many entities tracked
        self.assertGreaterEqual(rep["counts"]["entities"], len(entities))
        # stale archiving path is exercised (some facts archived or superseded)
        self.assertGreaterEqual(rep["archived_facts"] + rep["superseded_facts"], 1)

        # STRICT 16k budgeting: no matter the query or the raw tail size, the
        # assembled briefing stays within the window and the memory slice stays
        # within its own budget.
        big_tail = [{"role": "user", "content": "x" * 3000} for _ in range(40)]
        for query in ("Postgres RDS", "PaymentService retry", "edge cluster", "",
                      "AuthService pool", "nonexistent thing"):
            mem = session_memory.build_context(sid, query)
            self.assertLessEqual(tokens.estimate_tokens(mem),
                                 session_memory.inject_budget() + 5,
                                 f"memory slice over budget for query {query!r}")
            rows = context_capsule.view(
                {"role": "system", "content": "standing" * 200},
                "keep shipping", "TASK STATE: goal", big_tail,
                budget_chars=16000, memory=mem)
            total_chars = sum(len(str(r.get("content") or "")) for r in rows)
            self.assertLessEqual(total_chars, 16000,
                                 f"assembled prompt exceeded 16k for query {query!r}")

        # the anchor fact from turn 1 is still reachable after 120 turns
        self.assertTrue(any("Postgres" in h["text"] and "RDS" in h["text"]
                            for h in session_memory.recall(sid, "primary database Postgres RDS")),
                        "early decision survives a long session and is retrievable")

    def test_survives_restart(self):
        sid = "stress-restart"
        session_memory.record(sid, [{"role": "user",
            "content": "We chose Kafka for the event bus, not RabbitMQ."}])
        # restart: drop all in-process state, reopen the DB from disk
        for mod in [m for m in list(sys.modules) if m == "backend.session_memory"]:
            del sys.modules[mod]
        import importlib
        sm2 = importlib.import_module("backend.session_memory")
        sm2.set_enabled(True)
        hits = sm2.recall(sid, "event bus Kafka")
        self.assertTrue(any("Kafka" in h["text"] for h in hits),
                        "memory persists across a full process restart")


def json_dumps(rows):
    import json
    return json.dumps(rows)


if __name__ == "__main__":
    unittest.main()
