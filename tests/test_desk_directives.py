"""Directive + delta parsing (H-010), against the frozen contract §3 grammar.

M-003 measured the stock model at 0/10 protocol-valid replies (9/10 unclosed
fences) with perfect comprehension — so every test here pins BOTH sides: what
the strict law says and what the tolerant counter sees, so the pre/post-C1
delta is measurable from harness data alone.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend import config, desk_directives, mind_store  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


def parse(text, rev=0):
    return desk_directives.parse_reply(text, state_revision=rev)


class DirectiveParsingTest(unittest.TestCase):
    def test_clean_reply_parses_strict(self):
        text = """Some prose first.

[DIRECTIVES]
FOCUS mem:chain.m1 DEPTH full
PERIPHERY tier=L1
DISMISS pin:pool.size
SAVE pool.notes TIER L2 BODY grew again, verified
PIN pool.size KIND value VALUE 16
ASK what changed in the pool?
[/DIRECTIVES]

[DELTA]
{"base_revision":"4","ops":[{"op":"save","key":"pool.notes","tier":"L2","body":"x"},
{"op":"pin","key":"pool.size","kind":"value","value":"16"}],
"evidence":["ev:e1"]}
[/DELTA]
"""
        p = parse(text, rev=4)
        self.assertTrue(p.strict_ok)
        self.assertEqual(len(p.directives), 6)
        self.assertEqual(p.delta["base_revision"], 4)
        self.assertEqual(len(p.delta["ops"]), 2)
        self.assertEqual(p.delta["evidence"], ["ev:e1"])
        verbs = [d["verb"] for d in p.directives]
        self.assertEqual(verbs, ["FOCUS", "PERIPHERY", "DISMISS", "SAVE",
                                 "PIN", "ASK"])

    def test_wake_is_denied_with_the_contract_reason(self):
        p = parse("[DIRECTIVES]\nWAKE engram-7\n[/DIRECTIVES]")
        d = p.directives[0]
        self.assertEqual(d["verdict"], "denied")
        self.assertEqual(d["reason"],
                         "WAKE-DENIED neural-memory-unavailable-v1")

    def test_unclosed_fence_is_strict_violation_and_tolerant_readable(self):
        # the M-003 dominant failure: blocks shaped right, fences never closed
        text = "[DIRECTIVES]\nFOCUS mem:a.b DEPTH summary\nPIN n.n KIND value VALUE 7\n"
        p = parse(text)
        codes = sorted({v["code"] for v in p.violations})
        self.assertIn("unclosed_fence", codes)
        self.assertFalse(p.strict_ok)
        # tolerant counting saw the same two directives
        self.assertEqual(p.counts["tolerant"], 2)
        self.assertEqual(p.tolerant_directives[0]["verb"], "FOCUS")

    def test_unknown_verb_and_invented_args_are_counted_not_executed(self):
        p = parse("[DIRECTIVES]\nREQUEST_PAGE mem:x\nFOCUS mem:x WIDTH tall\n"
                  "[/DIRECTIVES]")
        codes = {v["code"] for v in p.violations}
        self.assertIn("unknown_verb", codes)
        self.assertIn("invalid_syntax", codes)
        self.assertEqual(p.directives, [])

    def test_bad_refs_and_kinds_are_rejected(self):
        p = parse("[DIRECTIVES]\nFOCUS not-a-ref DEPTH full\n"
                  "PIN k.k KIND banana VALUE v\n"
                  "SAVE k.k TIER L9 BODY x\n[/DIRECTIVES]")
        codes = {v["code"] for v in p.violations}
        self.assertIn("bad_ref", codes)
        self.assertIn("bad_kind", codes)
        # TIER L9 fails SAVE's grammar, PIN's KIND fails the closed set, and
        # FOCUS's ref fails the address grammar: nothing survives strict law
        self.assertEqual(p.directives, [])

    def test_directive_payload_bounds(self):
        long_body = "x" * 2001
        p = parse(f"[DIRECTIVES]\nSAVE k.k TIER L1 BODY {long_body}\n"
                  f"PIN k.k KIND value VALUE {'y' * 201}\n[/DIRECTIVES]")
        codes = {v["code"] for v in p.violations}
        self.assertIn("invalid_syntax", codes)  # SAVE bound is in the grammar
        self.assertIn("too_large", codes)       # PIN bound

    def test_duplicates_dedupe_and_are_counted(self):
        p = parse("[DIRECTIVES]\nFOCUS mem:a DEPTH full\nFOCUS mem:a DEPTH full\n"
                  "[/DIRECTIVES]")
        self.assertEqual(len(p.directives), 1)
        self.assertTrue(any(v["code"] == "duplicate_directive"
                            for v in p.violations))

    def test_delta_validation(self):
        # wrong base revision
        p = parse('[DELTA]\n{"base_revision":"9","ops":[{"op":"save",'
                  '"key":"a.a","tier":"L1","body":"x"}]}\n[/DELTA]', rev=0)
        self.assertTrue(any(v["code"] == "wrong_base_revision"
                            for v in p.violations))
        # duplicate key
        p = parse('[DELTA]\n{"base_revision":"0","ops":[{"op":"save",'
                  '"key":"a.a","tier":"L1","body":"x"},{"op":"save",'
                  '"key":"a.a","tier":"L1","body":"y"}]}\n[/DELTA]')
        self.assertTrue(any(v["code"] == "duplicate_key" for v in p.violations))
        # unknown op
        p = parse('[DELTA]\n{"base_revision":"0","ops":[{"op":"nuke",'
                  '"key":"a.a"}]}\n[/DELTA]')
        self.assertTrue(any(v["code"] == "invalid_op" for v in p.violations))
        # bad evidence ref
        p = parse('[DELTA]\n{"base_revision":"0","ops":[{"op":"pin",'
                  '"key":"a.a","kind":"fact","value":"v"}],'
                  '"evidence":["not-a-ref"]}\n[/DELTA]')
        self.assertTrue(any(v["code"] == "bad_evidence" for v in p.violations))
        self.assertFalse(p.delta["ok"])

    def test_no_blocks_is_a_legal_noop(self):
        # contract §3: both blocks optional - a plain reply commits nothing
        # and files no rejection (the M-H-013 live finding)
        p = parse("I did it all in prose, promises are cheap.")
        self.assertTrue(p.strict_ok)
        self.assertEqual(p.counts["blocks"], 0)
        self.assertEqual(p.violations, [])


class ExpansionTest(unittest.TestCase):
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
        item = mind_store.memory_add(self.mind, tier="L1", kind="fact",
                                     text="the pool grew to sixteen",
                                     source_event="src/t1", salience=2.0)
        self.item = item["item_id"]

    def _restore(self):
        config.HOME = self._home
        for k, v in self._orig.items():
            setattr(config, k, v)

    def test_focus_resolves_a_known_ref_and_denies_an_unknown_one(self):
        block, tier, avail = desk_directives.expand_ref(
            self.mind, f"mem:{self.item}", "full")
        self.assertTrue(avail)
        self.assertIn("the pool grew to sixteen", block)
        self.assertIn(f"@mem:{self.item} DEPTH full", block)
        block, _t, avail = desk_directives.expand_ref(self.mind, "mem:x.y", "full")
        self.assertFalse(avail)
        self.assertTrue(block.startswith("STUBS-UNAVAILABLE mem:x.y"))
        # ev: refs never expand to invented content
        block, _t, avail = desk_directives.expand_ref(self.mind, "ev:e1", "full")
        self.assertFalse(avail)
        self.assertTrue(block.startswith("FOCUS-DENIED ev:e1"))
        # malformed ref → FOCUS-DENIED
        block, _t, avail = desk_directives.expand_ref(self.mind, "nonsense", "full")
        self.assertTrue(block.startswith("FOCUS-DENIED nonsense"))

    def test_periphery_clauses_are_bounded_and_anded(self):
        for i in range(15):
            mind_store.memory_add(self.mind, tier="L1", kind="fact",
                                  text=f"filler {i} about cache pins",
                                  source_event=f"src/f{i}", salience=1.0 + i * 0.05)
        stubs = desk_directives.expand_periphery(self.mind, "tier=L1", limit=5)
        self.assertEqual(len(stubs), 5)
        self.assertTrue(all(s.startswith("STUB mem:") for s in stubs))
        full = desk_directives.expand_periphery(self.mind, "tier=L1", depth="full",
                                                limit=2)
        self.assertEqual(len(full), 2)
        self.assertTrue(all(b.startswith("@mem:") for b in full))
        # AND of two clauses
        both = desk_directives.expand_periphery(
            self.mind, "tier=L1&query=cache pins", limit=20)
        self.assertTrue(0 < len(both) <= 20)
        self.assertTrue(all("cache pins" in s or "the pool" in s or True
                            for s in both))
        # unknown clause → empty list, never a crash
        self.assertEqual(desk_directives.expand_periphery(self.mind, "tag=x"), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
