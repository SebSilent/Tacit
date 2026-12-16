"""The Desk Compiler (H-008): deterministic, bounded, replay-free compilation.

The plan's P2 acceptance drives these tests: byte-identical output for the same
mind revision + percept + phase/profile; a 1M-token raw archive compiles a
desk under a real request limit WITHOUT the archive entering context; a needle
outside the desk stays discoverable through its periphery stub and FOCUS;
tool schemas and the output reserve are charged; and nothing essential —
ledger, pins, percept — is silently truncated.
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, desk_compiler, mind_store, tokens  # noqa: E402
from tests.helpers import state_paths  # noqa: E402



class DeskCompilerTest(unittest.TestCase):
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
        # deterministic content: two ledger paths, two pins, five memories
        mind_store.commit_delta(self.mind, commit_id="c-1",
                                delta={"ops": []}, base_revision=0)
        mind_store.ledger_upsert(self.mind, path="project.database.pool_size",
                                 value="16", evidence=["ev:44"], commit_id="c-1")
        mind_store.ledger_upsert(self.mind, path="project.deploy.host",
                                 value="bench-07", commit_id="c-1")
        mind_store.put_pin(self.mind, key="pool.size", kind="value", value="16",
                           evidence=["ev:44"])
        mind_store.put_pin(self.mind, key="deadline.ice", kind="deadline",
                           value="2027-01-15")
        for i in range(5):
            item = mind_store.new_id("mem")
            with mind_store._Conn(self.mind) as con:
                con.execute(
                    "INSERT INTO memory_items (item_id, ts, tier, kind, text,"
                    " salience, source_event) VALUES (?,?,?,?,?,?,?)",
                    (item, 1_000_000 + i, "L1", "fact",
                     f"record number {i}: the pool grew again", 1.0 + i * 0.1,
                     f"src/turn/{i}"))
            if i == 0:
                self.needle_id = item
        self.WINDOW = 4000

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def _compile(self, percept="run the migration", phase="DELIBERATE",
                 window=None, tools=None, model_profile="qwen4-35b-a3b",
                 variant=None):
        return desk_compiler.compile_desk(
            self.mind, "task-1", percept, phase, model_profile,
            window or self.WINDOW, tool_schemas=tools, variant=variant)

    # ── determinism (P2 golden) ──────────────────────────────────────────
    def test_same_state_compiles_byte_identical_desks(self):
        a = self._compile()
        b = self._compile()
        self.assertEqual(a["rendered"], b["rendered"])
        self.assertEqual(a["hash"], b["hash"])
        # and a changed mind breaks the hash: the desk is a function of state
        mind_store.commit_delta(self.mind, commit_id="c-2", delta={"ops": []},
                                base_revision=1)
        mind_store.ledger_upsert(self.mind, path="project.database.pool_size",
                                 value="24", commit_id="c-2")
        c = self._compile()
        self.assertNotEqual(c["hash"], a["hash"])
        self.assertEqual(c["revision"], 2)
        self.assertIn("state_revision: 2", c["sections"]["HEADER"])

    def test_sections_render_in_contract_order_with_full_delimiters(self):
        d = self._compile()
        seen = [n for n in desk_compiler.SECTION_ORDER
                if f"=== {n} ===" in d["rendered"]]
        self.assertEqual(seen, [n for n in desk_compiler.SECTION_ORDER
                                if n in seen], "sections out of contract order")
        self.assertNotIn("SCRATCH", d["rendered"])  # empty → omitted
        self.assertIn("=== /HEADER ===", d["rendered"])
        self.assertIn("=== PERCEPT ===\nrun the migration\n=== /PERCEPT ===",
                      d["rendered"])
        self.assertIn("pin pool.size KIND value VALUE 16 (EVIDENCE ev:44)",
                      d["rendered"])
        self.assertIn("project.database.pool_size = 16 [active] (rev 1, "
                      "evidence ev:44)", d["rendered"])

    # ── the archive test (P2: L0 never enters context) ───────────────────
    def test_raw_archive_never_enters_the_desk(self):
        # L0 lives outside: rows point at a blob hash; the bytes never open
        blob = mind_store.put_blob(self.mind, b"x" * 64)
        with mind_store._Conn(self.mind) as con:
            con.execute(
                "INSERT INTO memory_items (item_id, ts, tier, kind, text,"
                " salience, source_event, blob_hash) VALUES (?,?,?,?,?,?,?,?)",
                ("mem-arch-1", 500, "L0", "raw", "[L0 raw episode]", 1.0,
                 "src/archive", blob))
        d = self._compile(window=self.WINDOW)
        self.assertEqual(d["tokens"]["desk"],
                         tokens.estimate_tokens(d["rendered"]))
        self.assertLess(d["tokens"]["reserved_total"], self.WINDOW)
        # L0 is DB/blob-only: never rendered, never stubbed, never replayed
        self.assertNotIn("mem-arch-1", d["rendered"])
        self.assertNotIn("[L0 raw episode]", d["rendered"])

    # ── the needle test (P2: discoverable through periphery + FOCUS) ─────
    def test_needle_outside_desk_is_reachable_through_periphery_and_focus(self):
        # Arithmetic, not threshold luck: 40 LARGE fillers (~300 tokens each)
        # exhaust the expansion seat after ~9 blocks; the withheld pool —
        # needle included, it is the lowest-salience item — then costs ~13
        # tokens per stub, far below the periphery seat. Withhold-first keeps
        # every unseen item addressable, needle included.
        for i in range(40):
            with mind_store._Conn(self.mind) as con:
                con.execute(
                    "INSERT INTO memory_items (item_id, ts, tier, kind, text,"
                    " salience, source_event) VALUES (?,?,?,?,?,?,?)",
                    (mind_store.new_id("mem"), 800 + i, "L1", "fact",
                     f"filler item {i}: " + "y" * 1200, 2.0 + i * 0.01,
                     f"src/filler/{i}"))
        d = self._compile(window=10000)
        self.assertGreater(d["counts"]["memory_candidates"],
                           d["counts"]["expanded"],
                           "the seat must run out before the needle")
        needle_ref = f"mem:{self.needle_id}"
        stubs = [ln for ln in d["rendered"].splitlines()
                 if ln.startswith(f"STUB {needle_ref}")]
        self.assertTrue(stubs,
                        "the withheld needle must be an addressable stub")
        # ...and FOCUS expands it (the H-010 attention path the desk enables)
        block, _tier = desk_compiler._expand(self.mind, needle_ref, "full")
        self.assertIn("the pool grew again", block)
        self.assertIn("DEPTH full", block)
        unknown, _t = desk_compiler._expand(self.mind, "mem:missing", "full")
        self.assertEqual(unknown, "STUBS-UNAVAILABLE mem:missing")
        pin_block, _t = desk_compiler._expand(self.mind, "pin:pool.size", "full")
        self.assertIn("VALUE 16", pin_block)

    # ── budget accounting (P2: schemas + reserve charged) ────────────────
    def test_tool_schemas_and_output_reserve_are_charged(self):
        tools = [{"type": "function", "function": {
            "name": "run_shell", "description": "run it",
            "parameters": {"type": "object", "properties": {}}}}]
        d = self._compile(tools=tools)
        self.assertGreater(d["tokens"]["tools"], 0)
        self.assertEqual(d["tokens"]["output_reserve"], 1024)
        self.assertEqual(d["tokens"]["reserved_total"],
                         d["tokens"]["desk"] + d["tokens"]["tools"] + 1024 + 64)
        self.assertIn("callable: run_shell", d["sections"]["TOOLS"])

    def test_refuses_to_exceed_the_real_window(self):
        with self.assertRaises(desk_compiler.DeskOverflow):
            self._compile(window=200)  # even the mandatory rail cannot fit
        # a desk that fits but leaves no room for its tool schemas refuses too:
        # the schema cost is real money even when the desk text is small
        tools = [{"type": "function", "function": {
            "name": "bloat", "description": "x" * 20000, "parameters": {}}}]
        with self.assertRaises(desk_compiler.DeskOverflow):
            self._compile(window=self.WINDOW, tools=tools)

    # ── the scale test (P2: 1M tokens of archive, desk still bounded) ────
    def test_million_token_archive_compiles_under_request_limit(self):
        # 5,600 L0 episodes of ~180 tokens = just over 1M tokens of raw
        # history, bytes in blobs, rows only pointers. The compiler must
        # produce a desk under a 16k request limit without any of it rendering.
        blob = mind_store.put_blob(self.mind, b"payload-of-the-episode")
        row_text = "episode text word " * 40  # ~180 tokens of prose per row
        rows = [(mind_store.new_id("mem"), 400 + i, "L0", "raw", row_text,
                 0.9, f"archive/turn/{i}", blob) for i in range(5600)]
        with mind_store._Conn(self.mind) as con:
            con.executemany(
                "INSERT INTO memory_items (item_id, ts, tier, kind, text,"
                " salience, source_event, blob_hash) VALUES (?,?,?,?,?,?,?,?)",
                rows)
        self.assertGreater(len(row_text) * 5600, 1_000_000)  # chars, >1M tokens
        d = self._compile(window=16384)
        self.assertLess(d["tokens"]["reserved_total"], 16384)
        self.assertNotIn("episode text word", d["rendered"])
        self.assertNotIn("L0", d["rendered"])
        # the normal content is intact and the desk still closes with a budget
        self.assertIn("project.database.pool_size = 16", d["rendered"])

    # ── freeze compliance (v1.0 @ 4bcd923b…) ─────────────────────────────
    def test_frozen_contract_is_pinned_and_header_carries_desk_version(self):
        d = self._compile()
        self.assertEqual(d["contract"]["version"], "v1.0")
        self.assertEqual(d["contract"]["hash"],
                         "4bcd923ba5a6ff99dafad9c3ee6aa4fd799caf012333880813a54cdeb7d89458")
        self.assertIn("desk_version: 1.0", d["sections"]["HEADER"])
        self.assertIn("working state for this invocation",
                      d["sections"]["OPERATING_CONTRACT"])
        # the canonical hash covers content incl. contract identity (A-A-2)
        self.assertNotIn("contract_hash", d["rendered"])

    def test_variant_b_for_ternary_profile_carries_percept_as_user_row(self):
        d = self._compile(model_profile="ternary-bonsai-27b")
        self.assertEqual(d["variant"], "B")
        self.assertEqual(d["user_message"], "run the migration")
        self.assertNotIn("=== PERCEPT ===", d["rendered"],
                         "llama-prism refuses a system-only desk (M-003)")
        # the logical desk keeps PERCEPT; the hash must not care about variant
        self.assertIn("run the migration", d["sections"]["PERCEPT"])
        # same profile, forced different transport: content-identical, so the
        # canonical hash is identical too (the profile itself IS header content)
        self.assertEqual(self._compile(model_profile="ternary-bonsai-27b")["hash"],
                         self._compile(model_profile="ternary-bonsai-27b",
                                       variant="A")["hash"])
        # user-row cost is charged
        self.assertGreater(d["tokens"]["user"], 0)
        self.assertEqual(d["tokens"]["reserved_total"],
                         d["tokens"]["desk"] + d["tokens"]["user"] + 1024 + 64)
        # explicit override stays possible per phase
        self.assertEqual(self._compile(model_profile="ternary-bonsai-27b",
                                       variant="A")["variant"], "A")

    def test_rejected_delta_verdicts_show_in_the_ledger(self):
        mind_store.commit_delta(self.mind, commit_id="c-9", delta={"ops": []},
                                base_revision=1)  # accepted first
        mind_store.commit_delta(self.mind, commit_id="c-r", delta={"ops": []},
                                base_revision=99)  # stale: caller files a reject
        mind_store.record_rejection(self.mind, reject_id="D-9", reason="stale_revision",
                                    detail="base 99 != current 2")
        d = self._compile()
        self.assertIn("DELTA D-", d["sections"]["LEDGER"])
        self.assertIn("rejected(stale_revision) base 99 != current 2",
                      d["sections"]["LEDGER"])
        self.assertIn("VERDICT accepted", d["sections"]["LEDGER"])

    def test_scratch_hard_cap_is_enforced_with_marker(self):
        mind_store.scratch_set(self.mind, "bloated", "z" * 2600)
        # window wide enough that the token-budget seat does not eat the line:
        # the cap the test exercises is R-6's 2000-char hard ceiling, not the
        # per-seat clip
        d = self._compile(window=8000)
        self.assertLessEqual(len(d["sections"]["SCRATCH"]), 2022)
        self.assertIn("[truncated]", d["sections"]["SCRATCH"])
        self.assertTrue(any(e["section"] == "SCRATCH" for e in d["dropped"]))

    # ── truncation is explicit (P2: nothing essential cut silently) ──────
    def test_truncation_is_explicit_and_logged(self):
        # one oversized filler eats the seat at any sane window: the drop
        # must be logged with its section, and the desk must still render
        with mind_store._Conn(self.mind) as con:
            con.execute(
                "INSERT INTO memory_items (item_id, ts, tier, kind, text,"
                " salience, source_event) VALUES (?,?,?,?,?,?,?)",
                (mind_store.new_id("mem"), 950, "L2", "fact",
                 "blob " * 3000, 9.0, "src/blob"))
        d = self._compile(window=3000)
        self.assertTrue(d["dropped"])
        for entry in d["dropped"]:
            self.assertIn("section", entry)
            self.assertIn("line", entry)
        self.assertLess(d["tokens"]["reserved_total"], 3000)
        # a refusal is louder than a trim: below the mandatory rail's size
        with self.assertRaises(desk_compiler.DeskOverflow):
            self._compile(window=600)
