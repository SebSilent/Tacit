"""Regression tests for the claims the README makes about behaviour.

Every test here exists because a documented behaviour and the running program
disagreed, and the disagreement was only visible in a transcript: an agent
re-reading the same file five times, a sub-agent that had forgotten what it was
asked, a dashboard row that could never leave zero. They lock the claim to the
code so the next refactor cannot quietly drop it.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import (agent, assistant, audit, autoupdater, config, deps, extras,  # noqa: E402
                     guidance, mcp_registry, metrics, model_settings,
                     plugin_manager, proctools, project_context, session_runtime,
                     store, tokens, turn_worker)
from backend.ai import engine  # noqa: E402
from backend.plugins import task_list  # noqa: E402
from backend import plan_runtime  # noqa: E402
from backend.routers import chat  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    """Points every storage path under the user's home at a temporary one."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._home = config.HOME
        # Use addCleanup to guarantee restoration even if setUp fails mid-way
        self.addCleanup(self._restore_config)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)

    def _restore_config(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)


class ProjectFixture(Isolated):
    """A small throwaway project to point the file tools at."""

    def setUp(self):
        super().setUp()
        self._proj = tempfile.TemporaryDirectory()
        self.addCleanup(self._proj.cleanup)
        self.root = Path(self._proj.name)
        (self.root / "alpha.py").write_text(
            "def only_in_alpha():\n    return 1\n", encoding="utf-8")
        (self.root / "beta.py").write_text(
            "def only_in_beta():\n    return 2\n", encoding="utf-8")
        sub = self.root / "pkg"
        sub.mkdir()
        (sub / "gamma.py").write_text("SHARED = 'in gamma'\n", encoding="utf-8")
        (sub / "delta.py").write_text("SHARED = 'in delta'\n", encoding="utf-8")
        (self.root / "long.txt").write_text(
            "\n".join(f"line {i} " + "x" * 60 for i in range(1, 401)), encoding="utf-8")
        # 400 lines is ~27 KB, the size of a real source file the agent must reproduce.
        # The second fixture is big enough to still need clipping.
        (self.root / "huge.txt").write_text(
            "\n".join(f"line {i} " + "x" * 60 for i in range(1, 1001)), encoding="utf-8")

    def proj(self) -> str:
        return str(self.root)


# ── 1. read_file tells the model where it stopped ─────────────────────────
class TestReadFileRange(ProjectFixture):
    """README: the agent should not have to re-read what it already read."""

    def test_truncated_read_names_the_range_and_the_resume_offset(self):
        out = agent.t_read_file("huge.txt", offset=0, limit=1000, project=self.proj())
        self.assertLessEqual(len(out), config.READ_OUTPUT_LIMIT + 120)
        # The trailer survives the clip and states the span actually delivered,
        # not the span asked for.
        self.assertIn("of 1000 shown", out)
        self.assertRegex(out, r"pass offset=\d+ for the next \d+")
        last = int(out.rsplit("lines 1-", 1)[1].split(" of ")[0])
        self.assertLess(last, 1000)
        self.assertIn(f"pass offset={last}", out)

    def test_a_real_source_file_arrives_whole(self):
        # 27 KB is larger than interp.py (17,578 chars). Clipping it at 6,000 left two
        # thirds of the file the agent must reimplement unseen, and the agent stopped
        # reading and started probing with the shell instead.
        out = agent.t_read_file("long.txt", offset=0, limit=400, project=self.proj())
        self.assertNotIn("truncated", out)
        self.assertIn("end of file", out)
        self.assertIn("line 400 ", out)
        self.assertGreater(len(out), config.TOOL_OUTPUT_LIMIT)

    def test_complete_read_says_end_of_file(self):
        out = agent.t_read_file("alpha.py", project=self.proj())
        self.assertIn("end of file", out)
        self.assertIn("of 2 shown", out)

    def test_offset_beyond_the_end_is_an_error_not_a_silent_reread(self):
        out = agent.t_read_file("alpha.py", offset=900, project=self.proj())
        self.assertTrue(out.startswith("ERROR:"), out)
        self.assertIn("past the end", out)

    def test_requested_chunk_is_honoured_when_it_fits(self):
        out = agent.t_read_file("long.txt", offset=10, limit=5, project=self.proj())
        self.assertIn("lines 11-15 of 400 shown", out)
        self.assertIn("pass offset=15", out)


# ── 2. grep_files searches what it was pointed at ─────────────────────────
class TestGrepPath(ProjectFixture):
    """A file path means that file. A missing path is an error."""

    def test_file_path_searches_only_that_file(self):
        out = agent.t_grep_files("def only_in_", "alpha.py", project=self.proj())
        self.assertIn("alpha.py:1", out)
        self.assertNotIn("beta.py", out)

    def test_file_path_does_not_report_a_neighbours_match(self):
        # The old fallback searched the parent directory, so this returned a hit
        # from a file nobody asked about and read as a real answer.
        out = agent.t_grep_files("only_in_beta", "alpha.py", project=self.proj())
        self.assertEqual(out, "(no matches)")

    def test_directory_path_still_searches_the_tree(self):
        out = agent.t_grep_files("SHARED", "pkg", project=self.proj())
        self.assertIn("gamma.py", out)
        self.assertIn("delta.py", out)

    def test_missing_path_errors_instead_of_searching_the_parent(self):
        out = agent.t_grep_files("SHARED", "pkg/nope.py", project=self.proj())
        self.assertTrue(out.startswith("ERROR:"), out)
        self.assertIn("does not exist", out)

    def test_output_respects_the_tool_output_limit(self):
        # README documents TACIT_TOOL_OUTPUT_LIMIT as the characters kept from a
        # tool result. grep used to return tens of thousands.
        out = agent.t_grep_files("x", ".", project=self.proj())
        self.assertLessEqual(len(out), config.TOOL_OUTPUT_LIMIT + 60)


# ── 3. elision keeps the task ─────────────────────────────────────────────
class TestWindowedPinsTheTask(unittest.TestCase):
    """A sub-agent that loses its instructions cannot answer the question."""

    def _subagent_messages(self):
        return ([{"role": "system", "content": "you are a sub-agent"},
                 {"role": "user", "content": "MAP THE RUNTIME LOOP and report class names"}]
                + [{"role": "assistant", "content": "x" * 900} for _ in range(40)])

    def test_task_prompt_survives_elision(self):
        msgs = self._subagent_messages()
        kept = agent.windowed(msgs, 6000)
        self.assertIn("MAP THE RUNTIME LOOP", kept[1]["content"])
        self.assertEqual(kept[0]["role"], "system")

    def test_elision_is_announced(self):
        kept = agent.windowed(self._subagent_messages(), 6000)
        self.assertTrue(any("elided" in (m.get("content") or "") for m in kept))

    def test_compaction_summary_survives_elision(self):
        # After compact_history the summary sits at index 1, behind the standing
        # prompt. Pinning only messages[0] threw away the one record of the work
        # the elision had just removed.
        msgs = ([{"role": "system", "content": "standing prompt"},
                 {"role": "system", "content": "[Compacted history of earlier work]\nwe did X"}]
                + [{"role": "assistant", "content": "y" * 900} for _ in range(40)])
        kept = agent.windowed(msgs, 6000)
        self.assertIn("we did X", " ".join(m.get("content") or "" for m in kept))

    def test_no_elision_when_it_fits(self):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]
        self.assertEqual(agent.windowed(msgs, 6000), msgs)

    def test_orphan_tool_result_is_dropped(self):
        msgs = ([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]
                + [{"role": "assistant", "content": "z" * 800} for _ in range(20)]
                + [{"role": "tool", "tool_call_id": "c1", "content": "late result"}])
        kept = agent.windowed(msgs, 3000)
        self.assertNotEqual(kept[2].get("role"), "tool")


# ── 4. compaction measures the real transcript ────────────────────────────
class TestCompactionTrigger(Isolated):
    """README: older turns compact in place. They have to notice they should."""

    def _rec(self, tool_chars: int):
        return {"model": "p/m", "messages": [
            {"role": "user", "content": "understand the project"},
            {"role": "assistant", "content": "reading",
             "tools": [{"id": "c1", "name": "read_file", "args": {"path": "a.py"},
                        "result": "r" * tool_chars, "is_error": False}]},
            {"role": "assistant", "content": "more"},
            {"role": "assistant", "content": "more"},
            {"role": "assistant", "content": "more"},
            {"role": "assistant", "content": "more"},
            {"role": "assistant", "content": "more"},
            {"role": "assistant", "content": "more"},
        ]}

    def test_chars_counts_tool_results(self):
        rec = self._rec(50000)
        self.assertGreaterEqual(agent._chars(rec["messages"]), 50000)

    def test_tool_heavy_session_compacts_without_provider_usage(self):
        # 13k of narration hiding 500k of tool results is the shape that never
        # triggered compaction, so the window cap elided the work instead. The
        # trigger carries headroom (STORE_COMPACT_FACTOR): a record over the
        # send budget is being stubbed by elision, not over-budget, and the
        # fold waits until roughly half the record is stubbed every turn.
        self.assertTrue(agent.should_compact(self._rec(500000)))

    def test_over_the_send_budget_but_under_the_headroom_does_not_compact(self):
        # 150k chars against a 120k send budget: elision is stubbing old tool
        # results, which is lossless next to a fold — a fold is a model call
        # that replaces verbatim rows with a note. This is the band 1.0.8
        # folded at the plain target, the "compacts so often" regression.
        self.assertGreater(agent._chars(self._rec(150000)["messages"]),
                           agent.context_budget("p/m", self._rec(150000)))
        self.assertFalse(agent.should_compact(self._rec(150000)))

    def test_small_session_does_not_compact(self):
        self.assertFalse(agent.should_compact(self._rec(10)))

    def test_digest_row_includes_the_tools_that_ran(self):
        row = {"role": "assistant", "content": "let me look",
               "tools": [{"id": "c1", "name": "read_file", "args": {"path": "a.py"},
                          "result": "x" * 9000, "is_error": True}]}
        text = agent._digest_row(row)
        self.assertIn("read_file", text)
        self.assertIn("a.py", text)
        self.assertIn("FAILED", text)
        # The summariser gets a digest, not the payload.
        self.assertLess(len(text), 600)


# ── 5. the window cap follows the model ───────────────────────────────────
class TestContextBudget(Isolated):
    """One flat cap is wrong for a 1M-token model and for an 8k one."""

    def setUp(self):
        super().setUp()
        self._orig_resolve = config.resolve_model
        self.addCleanup(setattr, config, "resolve_model", self._orig_resolve)
        self._orig_profile = model_settings.profile_for
        self.addCleanup(setattr, model_settings, "profile_for", self._orig_profile)
        model_settings.profile_for = lambda ref: {}

    def test_unknown_window_falls_back_to_the_configured_default(self):
        config.resolve_model = lambda ref=None: {"contextWindow": 0}
        self.assertEqual(agent.context_budget("p/m"), config.AGENT_CONTEXT_BUDGET)

    def test_large_window_raises_the_cap_to_the_trigger_itself(self):
        # The cap and the compaction trigger must agree: a 1M window targets 967k
        # tokens, so the wire budget is that many tokens in characters. The old
        # fixed ceiling cut it to 500k and folded at half the advertised window.
        from backend import tokens as token_mod
        config.resolve_model = lambda ref=None: {"contextWindow": 1_000_000}
        budget = agent.context_budget("p/m")
        self.assertGreater(budget, config.AGENT_CONTEXT_BUDGET)
        self.assertEqual(budget,
                         config.context_fill_target(1_000_000) * token_mod.CHARS_PER_TOKEN)

    def test_a_window_is_printed_in_tokens_not_bytes(self):
        # 1,000,000 tokens divided by 1024 printed as 977k, which reads as a
        # different model than the catalog names.
        root = Path(__file__).resolve().parent.parent
        for name in ("app.js", "harness.js"):
            js = (root / "static" / name).read_text(encoding="utf-8")
            self.assertNotIn("contextWindow / 1024", js, name)
            self.assertIn("contextWindow / 1000", js, name)
            self.assertIn("1e6", js, name)

    def test_the_ceiling_still_bounds_the_unknown_window_guess(self):
        config.resolve_model = lambda ref=None: {"contextWindow": 0}
        self.assertLessEqual(agent.context_budget("p/m"), config.CONTEXT_BUDGET_MAX)

    def test_small_window_lowers_the_cap(self):
        config.resolve_model = lambda ref=None: {"contextWindow": 4000}
        budget = agent.context_budget("p/m")
        self.assertLess(budget, config.AGENT_CONTEXT_BUDGET)
        self.assertGreaterEqual(budget, config.CONTEXT_BUDGET_MIN)

    def test_recorded_window_wins_over_the_registry(self):
        config.resolve_model = lambda ref=None: {"contextWindow": 4000}
        rec = {"usage": {"context": {"window": 500_000}}}
        self.assertGreater(agent.context_budget("p/m", rec), config.AGENT_CONTEXT_BUDGET)

    def test_per_model_override_is_honoured(self):
        # a per-model context_budget must be stored and read back, not ignored.
        config.resolve_model = lambda ref=None: {"contextWindow": 1_000_000}
        model_settings.profile_for = lambda ref: {"context_budget": 42000}
        self.assertEqual(agent.context_budget("p/m"), 42000)


# ── 6. a delegated report keeps its ending ────────────────────────────────
class TestReportClipping(unittest.TestCase):
    """The parent acts on the conclusion, so the conclusion must survive."""

    def test_short_report_is_untouched(self):
        text = "a short report"
        self.assertEqual(agent._clip_report(text, 4000), text)

    def test_long_report_keeps_head_and_tail(self):
        text = "FINDING-START " + ("middle " * 3000) + " FINDING-END"
        out = agent._clip_report(text, 4000)
        self.assertIn("FINDING-START", out)
        self.assertIn("FINDING-END", out)
        self.assertLessEqual(len(out), 4200)

    def test_says_how_much_was_dropped(self):
        out = agent._clip_report("q" * 20000, 4000)
        self.assertIn("dropped", out)
        self.assertIn("delegation budget", out)


# ── 6b. the mcp helpers exist only when mcp does ──────────────────────────
class TestMcpHelperGate(Isolated):
    """Four helper schemas are dead weight until a server is configured."""

    HELPERS = ("mcp_list_servers", "mcp_search_tools", "mcp_activate_tools",
               "mcp_call")

    def _names(self):
        return {t["function"]["name"] for t in agent.tools_for()}

    def test_no_servers_means_no_helper_schemas(self):
        names = self._names()
        for h in self.HELPERS:
            self.assertNotIn(h, names)

    def test_one_configured_server_offers_every_helper(self):
        mcp_registry.add_server({"id": "fake", "command": "echo"})
        names = self._names()
        for h in self.HELPERS:
            self.assertIn(h, names)

    def test_presence_is_the_gate_not_a_running_server(self):
        # add_server only records the spec; nothing here starts a process.
        mcp_registry.add_server({"id": "idle", "command": "echo"})
        self.assertIn("mcp_list_servers", self._names())


# ── 7. read-only means read-only ──────────────────────────────────────────
class TestReadOnlyGuard(Isolated):
    """The Assistant's switch and the sub-agent both claim they cannot write."""

    def test_mutating_tools_are_not_offered(self):
        names = {t["function"]["name"] for t in agent.tools_for(readonly=True)}
        for blocked in ("write_file", "edit_file", "run_shell",
                        "mcp_call", "mcp_activate_tools", "task"):
            self.assertNotIn(blocked, names)

    def test_reading_tools_are_still_offered(self):
        names = {t["function"]["name"] for t in agent.tools_for(readonly=True)}
        # mcp_search_tools left this list: the helper tools are gated on a
        # configured server now (TestMcpHelperGate below), and isolation
        # runs with none.
        for kept in ("read_file", "list_files", "grep_files", "glob_files", "fetch",
                     "skill"):
            self.assertIn(kept, names)

    def test_writing_action_of_a_reading_tool_is_refused(self):
        self.assertTrue(agent.readonly_guard("evidence", {"action": "add"}))
        self.assertEqual(agent.readonly_guard("evidence", {"action": "list"}), "")

    def test_call_tool_refuses_even_when_the_model_names_it(self):
        # Hiding the schema is not the guard: a model that remembers the name can
        # still emit the call.
        out = {}
        for _ in agent.call_tool("task", {"prompt": "x"},
                                 {"readonly": True, "project": None}, out):
            pass
        self.assertTrue(out["result"].startswith("ERROR:"), out["result"])
        self.assertIn("read-only", out["result"])

    def test_main_agent_is_not_restricted(self):
        # The guard describes what a read-only caller may not do; the enforcement
        # point is call_tool, and only when the context says the caller is
        # read-only. The main agent's context does not.
        out = {}
        for _ in agent.call_tool("list_files", {}, {"project": None}, out):
            pass
        self.assertNotIn("read-only", str(out.get("result")))
        names = {t["function"]["name"] for t in agent.tools_for(readonly=False)}
        for kept in ("write_file", "edit_file", "run_shell", "task"):
            self.assertIn(kept, names)


class TestAssistantReadOnly(Isolated):
    def test_assistant_cannot_run_a_mutating_tool(self):
        rec = {"id": "s1", "project": None}
        out = assistant._run_read_tool("write_file", {"path": "a.txt", "content": "x"}, rec)
        self.assertTrue(out.startswith("ERROR:"), out)

    def test_assistant_settings_can_be_switched_off(self):
        # A checkbox's .value is "on" ticked or not, so every switch used to be
        # sticky once the interface sent it.
        rec = {"id": "s1", "assistantSettings": {"include_tools": True}}
        cfg = assistant.save_settings(rec, {"include_tools": False})
        self.assertFalse(cfg["include_tools"])

    def test_tool_digest_is_off_by_default_and_on_when_asked(self):
        rec = {"id": "s1", "title": "t", "messages": [
            {"role": "user", "content": "do it"},
            {"role": "assistant", "content": "done",
             "tools": [{"id": "c1", "name": "read_file", "args": {"path": "a.py"},
                        "result": "x", "is_error": False}]}]}
        self.assertNotIn("read_file", assistant.digest(rec))
        cfg = assistant.save_settings(rec, {"include_tools": True})
        self.assertIn("read_file", assistant.digest(rec, cfg))
        self.assertIn("a.py", assistant.digest(rec, cfg))


# ── 8. the ledger holds what the README says it holds ─────────────────────
class TestAuditLedger(Isolated):
    def test_tool_call_is_recorded(self):
        agent._audit_tool("read_file", {"path": "a.py"}, "ok", False,
                          {"session": "s1", "depth": 0})
        rows = audit.recent(10)
        self.assertEqual(rows[0]["event"], "tool_call")
        self.assertEqual(rows[0]["tool"], "read_file")
        self.assertEqual(rows[0]["session"], "s1")

    def test_failed_call_is_marked(self):
        agent._audit_tool("read_file", {"path": "a.py"}, "ERROR: no such file", True,
                          {"session": "s1"})
        self.assertEqual(audit.recent(1)[0]["status"], "error")

    def test_shell_is_left_to_the_sandbox_row(self):
        agent._audit_tool("run_shell", {"command": "ls"}, "ok", False, {"session": "s1"})
        self.assertEqual([r for r in audit.recent(10) if r["event"] == "tool_call"], [])

    def test_credentials_in_arguments_are_masked(self):
        agent._audit_tool("fetch", {"url": "https://x.test/a?token=SECRETVALUE"},
                          "ok", False, {"session": "s1"})
        raw = config.AUDIT_FILE.read_text(encoding="utf-8")
        self.assertNotIn("SECRETVALUE", raw)

    def test_clear_rotates_and_keeps_the_history(self):
        audit.record("tool_call", tool="read_file", session="s1")
        before = audit.count()
        res = audit.clear()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["rows"], before)
        archived = config.HOME / res["rotated"]
        self.assertTrue(archived.exists())
        with open(archived, encoding="utf-8") as fh:
            self.assertEqual(sum(1 for _ in fh), before)
        # Nothing was destroyed, and the rotation itself is on the record.
        self.assertEqual(audit.recent(5)[0]["event"], "audit_rotated")
        self.assertEqual(audit.archives()[0]["name"], res["rotated"])


# ── 9. the dashboard rows are reachable ───────────────────────────────────
class TestDashboardCounters(Isolated):
    def test_delegation_bumps_saved_subagent(self):
        rec = {"id": "s1", "model": "p/m", "messages": []}
        out = {"saved": 1200, "spent": 1500}
        metrics.bump(rec, saved_subagent=int(out.get("saved") or 0))
        dash = metrics.dashboard(rec)
        self.assertEqual(dash["saved_subagent"], 1200)
        self.assertIn("saved_subagent", dash)

    def test_memory_budget_saving_is_counted(self):
        rec = {"id": "s1", "model": "p/m", "messages": []}
        metrics.bump(rec, memory_tokens=120, saved_memory_budget=380)
        dash = metrics.dashboard(rec, memory_total=500)
        self.assertEqual(dash["saved_memory_budget"], 380)
        self.assertEqual(dash["saved_total"], 380)

    def test_usage_event_does_not_blank_the_context_meter(self):
        orig = chat.config.resolve_model
        self.addCleanup(setattr, chat.config, "resolve_model", orig)
        chat.config.resolve_model = lambda ref=None: {"contextWindow": 100000}
        rec = {"id": "s1", "model": "p/m", "messages": [{"role": "user", "content": "hi"}]}
        session_runtime._usage_event(rec, {"input": 5000, "output": 100, "total": 5100})
        self.assertEqual(rec["usage"]["context"]["tokens"], 5100)
        # A later call that reports no usage used to overwrite this with None, so
        # the interface showed no percentage on a session that had billed plenty.
        session_runtime._usage_event(rec, {"input": 0, "output": 0, "total": 0})
        self.assertEqual(rec["usage"]["context"]["tokens"], 5100)
        self.assertIsNotNone(rec["usage"]["context"]["percent"])

    def test_subagent_usage_is_billed_but_does_not_move_the_meter(self):
        orig = chat.config.resolve_model
        self.addCleanup(setattr, chat.config, "resolve_model", orig)
        chat.config.resolve_model = lambda ref=None: {"contextWindow": 100000}
        rec = {"id": "s1", "model": "p/m", "messages": [{"role": "user", "content": "hi"}]}
        session_runtime._usage_event(rec, {"input": 5000, "output": 100, "total": 5100})
        session_runtime._usage_event(rec, {"input": 900, "output": 50, "total": 950},
                                     subagent=True)
        self.assertEqual(rec["usage"]["tokens"]["input"], 5900)
        self.assertEqual(rec["usage"]["context"]["tokens"], 5100)


# ── 10. guidance describes the tools that exist ───────────────────────────
class TestGuidanceCards(unittest.TestCase):
    def test_every_card_names_a_real_tool(self):
        known = {t["function"]["name"] for t in agent.TOOLS}
        for name in guidance.CARDS:
            self.assertIn(name, known)

    def test_edit_file_card_names_its_real_parameters(self):
        card = guidance.CARDS["edit_file"]
        self.assertIn("find", card)
        self.assertIn("replace", card)
        self.assertNotIn("oldText", card)

    def test_cards_mention_only_real_parameters(self):
        # A card that invents a parameter name costs tokens and misleads.
        known = {t["function"]["name"] for t in agent.TOOLS}
        for name, card in guidance.CARDS.items():
            self.assertIn(name, known)
            for token in ("oldText", "newText", "maxChars"):
                self.assertNotIn(token, card, f"{name} card names {token}")


# ── 11. the published prompt figures are the real ones ────────────────────
class TestPublishedFigures(Isolated):
    """The comparison table is measured from this code, so it must still match."""

    def test_base_prompt_keeps_its_published_bound(self):
        # 1,266 published: the 1,099 base plus the derived sandbox note (T0,
        # PLAN 20.2). The bound exists so a future block cannot creep in
        # unpriced; raise it only with a README update in the same change,
        # because this is the figure the cost table publishes.
        from backend.ai import prompts
        self.assertLessEqual(len(prompts.system_prompt(None, False, chat=False)), 1350)

    def test_minimal_profile_is_seven_core_tools(self):
        from backend import profiles
        core = [t for t in agent.TOOLS
                if t["function"]["name"] in profiles.CORE_TOOLS]
        self.assertEqual(len(core), 7)
        cost = profiles.cost_of(profiles.BUILTIN["minimal"])
        self.assertEqual(cost["tool_count"], 7)
        self.assertLess(cost["total"], 900)

    def test_default_profile_tool_count_matches_the_schema(self):
        from backend import profiles
        # The registry holds 24 schemas; the default profile offers 22, because
        # the two memory schemas ride with the memory mode and are priced in
        # their own bucket, while the archive reader rides with the default set
        # since 1.0.9: a session that cannot read its own fold cannot recover
        # from one. `ask` joined the registry with the autonomy dial - asking is
        # an action the loop can see, so it is a schema like any other. These are
        # the counts README's profile table publishes: 22 default, 23 explicit,
        # 24 full.
        self.assertEqual(len(agent.TOOLS), 24)
        self.assertEqual(profiles.cost_of(profiles.BUILTIN["default"])["tool_count"], 22)
        self.assertEqual(profiles.cost_of(profiles.BUILTIN["safe"])["tool_count"], 23)
        self.assertEqual(profiles.cost_of(profiles.BUILTIN["full"])["tool_count"], 24)

    def test_memory_profiles_report_their_memory_tools(self):
        # Memory is a capability the profile selects, not a plugin it enables
        # (README), so its price lands in the memory bucket: the schemas the
        # mode offers, plus the injection budget it may draw on. The base set
        # must not bill those schemas a second time, so `plugins` stays 0 for
        # every builtin profile.
        from backend import profiles
        silent = profiles.cost_of(profiles.BUILTIN["default"])["total"]
        for name in ("safe", "power-isolation", "power-memory", "full"):
            cost = profiles.cost_of(profiles.BUILTIN[name])
            self.assertGreater(cost["total"], silent, name)
            self.assertGreater(cost["memory"], 0, name)
            self.assertEqual(cost["plugins"], 0, name)

    def test_token_estimator_is_labelled_when_inexact(self):
        if not tokens.exact():
            self.assertTrue(tokens.label(1234).startswith("~"))


# ── 12. the loop itself, end to end ───────────────────────────────────────
class ScriptedEngine:
    """Stands in for the model so run_turn can be driven without a provider.

    A closing report is requested with ``tools=None``, and a real model in that
    position can only produce prose. Answering it with another tool call would
    model a provider that ignores the request, so the final text step is served
    whenever no tools are offered.
    """

    def __init__(self, script, closing=None):
        self.script = script
        self.closing = closing if closing is not None else _text_step("closing report")
        self.step = 0
        self.prompts = []
        self.no_tool_calls = 0

    def __call__(self, messages, **kwargs):
        self.prompts.append(messages)
        if kwargs.get("tools") is None:
            self.no_tool_calls += 1
            for event in self.closing:
                yield event
            return
        index = min(self.step, len(self.script) - 1)
        self.step += 1
        for event in self.script[index]:
            yield event


def _tool_step(*calls):
    return [{"type": "tool_calls", "calls": [
        {"id": cid, "name": name, "arguments": json.dumps(args)}
        for cid, name, args in calls]},
        {"type": "usage", "usage": {"input": 100, "output": 5, "total": 105}},
        {"type": "done", "model": {"ref": "p/m"}}]


def _text_step(text):
    return [{"type": "text", "delta": text},
            {"type": "usage", "usage": {"input": 120, "output": 8, "total": 128}},
            {"type": "done", "model": {"ref": "p/m"}}]


class TestRunTurnWiring(ProjectFixture):
    """The pieces above only matter if the loop actually connects them."""

    def _drive(self, script, **kwargs):
        fake = ScriptedEngine(script)
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        msgs = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "read alpha.py"}]
        trace = []
        events = list(agent.run_turn(msgs, project=self.proj(), ref="p/m",
                                     trace=trace, **kwargs))
        return events, trace, fake

    def test_every_tool_call_reaches_the_ledger_with_its_session(self):
        self._drive([_tool_step(("c1", "read_file", {"path": "alpha.py"}),
                                ("c2", "list_files", {"path": "."})),
                     _text_step("done")], session="SID-1")
        rows = [r for r in audit.recent(20) if r["event"] == "tool_call"]
        self.assertEqual({r["tool"] for r in rows}, {"read_file", "list_files"})
        self.assertEqual({r["session"] for r in rows}, {"SID-1"})
        self.assertTrue(all(r["status"] == "ok" for r in rows))

    def test_a_failed_call_is_recorded_as_an_error(self):
        self._drive([_tool_step(("c1", "read_file", {"path": "absent.py"})),
                     _text_step("done")], session="SID-2")
        rows = [r for r in audit.recent(20) if r["event"] == "tool_call"]
        self.assertEqual(rows[0]["status"], "error")

    def test_readonly_caller_is_refused_at_the_call_not_just_the_schema(self):
        # `task` is hidden from the read-only schema and refused at the call: the
        # same two-layer guarantee the snapshot tools used to be tested with.
        events, _, _ = self._drive(
            [_tool_step(("c1", "task", {"prompt": "x"})), _text_step("done")],
            session="SID-3", readonly=True)
        ended = [e for e in events if e["type"] == "tool_end"]
        self.assertTrue(ended[0]["is_error"])
        self.assertIn("read-only", ended[0]["result"])
        # ...and no sub-agent was spawned to refuse it.
        self.assertEqual([e for e in events if e.get("subagent")], [])

    def test_the_task_reaches_the_model_on_every_step(self):
        # Pinning only messages[0] let elision drop the question. Drive a
        # transcript large enough to force the window and check the prompt.
        fake_budget = config.AGENT_CONTEXT_BUDGET
        self.addCleanup(setattr, config, "AGENT_CONTEXT_BUDGET", fake_budget)
        config.AGENT_CONTEXT_BUDGET = 400
        orig = agent.context_budget
        agent.context_budget = lambda ref=None, rec=None: 400
        self.addCleanup(setattr, agent, "context_budget", orig)
        big = [{"role": "system", "content": "standing prompt"},
               {"role": "user", "content": "MAP THE RUNTIME LOOP"}]
        big += [{"role": "assistant", "content": "w" * 300} for _ in range(12)]
        fake = ScriptedEngine([_text_step("done")])
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)
        list(agent.run_turn(big, project=self.proj(), ref="p/m"))
        sent = " ".join(m.get("content") or "" for m in fake.prompts[0])
        self.assertIn("MAP THE RUNTIME LOOP", sent)
        self.assertIn("standing prompt", sent)


# ── 13. the cost governor ────────────────────────────────────────────────
class TestMidTurnCompaction(ProjectFixture):
    """A long turn must compact as it grows, not elide at the end of one."""

    def test_compact_messages_keeps_the_pinned_prefix_and_tail(self):
        msgs = ([{"role": "system", "content": "standing prompt"},
                 {"role": "user", "content": "THE TASK STATEMENT"}]
                + [{"role": "assistant", "content": f"step {i} " + "w" * 500} for i in range(40)])
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: {"content": "SUMMARY OF THE WORK"}
        self.addCleanup(setattr, agent.engine, "chat", orig)
        # A budget well under the transcript's size, so there is a real tail split.
        info = agent.compact_messages(msgs, ref="p/m", budget_chars=20000)
        self.assertIsNotNone(info)
        self.assertGreater(info["kept"], 0)
        self.assertLess(info["kept"], 40)
        self.assertLess(info["chars_after"], info["chars_before"])
        self.assertEqual(msgs[0]["content"], "standing prompt")
        self.assertIn("THE TASK STATEMENT", msgs[1]["content"])
        self.assertIn("SUMMARY OF THE WORK", " ".join(m["content"] for m in msgs))
        self.assertEqual(len(msgs), 2 + 1 + info["kept"])

    def test_the_tail_is_a_token_budget_not_a_message_count(self):
        # Six one-line answers and six huge tool results are not the same tail.
        # The budget keeps more of the cheap one and less of the expensive one.
        cheap = [{"role": "assistant", "content": f"ok {i}"} for i in range(40)]
        dear = []
        for i in range(20):
            dear.append({"role": "assistant", "content": "",
                         "tool_calls": [{"id": f"c{i}", "type": "function",
                                         "function": {"name": "grep_files",
                                                      "arguments": "{}"}}]})
            dear.append({"role": "tool", "tool_call_id": f"c{i}", "content": "z" * 9000})
        _, keep_cheap = agent._tail_split(cheap, 2000)
        old_dear, keep_dear = agent._tail_split(dear, 2000)
        self.assertGreater(len(keep_cheap), len(keep_dear))
        self.assertGreater(len(keep_dear), 0)
        self.assertGreater(len(old_dear), 0)
        # The tail opens on the call, not on its orphaned result.
        self.assertNotEqual(keep_dear[0]["role"], "tool")

    def test_a_tail_of_only_orphaned_results_is_not_emptied(self):
        # Degenerate, but dropping every result to satisfy the pairing rule would
        # lose more than the compaction saves.
        orphans = [{"role": "tool", "tool_call_id": f"c{i}", "content": "z" * 500}
                   for i in range(20)]
        old, tail = agent._tail_split(orphans, 2000)
        self.assertEqual(old, [])
        self.assertEqual(len(tail), 20)

    def test_the_tail_never_exceeds_its_share_of_a_small_window(self):
        # An absolute 8,000-token tail is bigger than an 8K model's whole usable
        # budget; a tail that swallows everything leaves nothing to summarise.
        self.assertLessEqual(agent._tail_budget(4000), int(4000 * config.COMPACT_TAIL_SHARE))
        self.assertEqual(agent._tail_budget(1_000_000), config.COMPACT_TAIL_TOKENS)

    def test_compact_messages_refuses_when_there_is_nothing_to_summarise(self):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
        self.assertIsNone(agent.compact_messages(msgs, ref="p/m"))

    def test_a_tail_that_fits_whole_is_not_summarised(self):
        # Nothing to reclaim, so no model call is spent finding that out.
        msgs = ([{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
                + [{"role": "assistant", "content": "short"} for _ in range(12)])
        called = []
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: (called.append(1), {"content": "S"})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        self.assertIsNone(agent.compact_messages(msgs, ref="p/m", budget_chars=200000))
        self.assertEqual(called, [])

    def test_digest_wire_describes_calls_and_results(self):
        rows = [{"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "the file body"}]
        text = "\n".join(agent._digest_wire(m) for m in rows)
        self.assertIn("read_file", text)
        self.assertIn("a.py", text)
        self.assertIn("the file body", text)

    def test_wire_chars_measures_the_whole_message(self):
        msgs = [{"role": "tool", "tool_call_id": "c", "content": "z" * 5000}]
        self.assertGreaterEqual(agent.wire_chars(msgs), 5000)

    def test_mid_turn_compaction_fires_and_reaches_the_ledger(self):
        # Force the budget tiny so one step crosses it, and stub the summariser.
        orig_budget, orig_chat = agent.context_budget, agent.engine.chat
        agent.context_budget = lambda ref=None, rec=None: 1500
        agent.engine.chat = lambda m, **kw: {"content": "SUMMARY"}
        self.addCleanup(setattr, agent, "context_budget", orig_budget)
        self.addCleanup(setattr, agent.engine, "chat", orig_chat)
        steps = [[{"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": "read_file",
             "arguments": json.dumps({"path": "long.txt", "offset": i * 40})}]},
            {"type": "usage", "usage": {"input": 800, "output": 10, "total": 810}},
            {"type": "done", "model": {"ref": "p/m"}}] for i in range(6)]
        steps.append(_text_step("done"))
        fake = ScriptedEngine(steps)
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "read it"}]
        events = list(agent.run_turn(msgs, project=self.proj(), ref="p/m", session="S"))
        kinds = [e["type"] for e in events]
        self.assertIn("compaction", kinds)
        comp = next(e for e in events if e["type"] == "compaction")
        self.assertGreater(comp["saved"], 0)
        self.assertGreater(comp["kept"], 0)
        # The pinned task survived the compaction.
        self.assertIn("read it", " ".join(m.get("content") or "" for m in msgs))

    def test_mid_turn_compaction_can_be_switched_off(self):
        orig_budget, orig_chat, orig_flag = (agent.context_budget, agent.engine.chat,
                                             config.COMPACT_MID_TURN)
        agent.context_budget = lambda ref=None, rec=None: 1500
        agent.engine.chat = lambda m, **kw: {"content": "SUMMARY"}
        config.COMPACT_MID_TURN = False
        self.addCleanup(setattr, agent, "context_budget", orig_budget)
        self.addCleanup(setattr, agent.engine, "chat", orig_chat)
        self.addCleanup(setattr, config, "COMPACT_MID_TURN", orig_flag)
        fake = ScriptedEngine([_tool_step(("c1", "read_file", {"path": "long.txt"})),
                               _tool_step(("c2", "read_file", {"path": "long.txt"})),
                               _text_step("done")])
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "read it"}]
        events = list(agent.run_turn(msgs, project=self.proj(), ref="p/m"))
        self.assertNotIn("compaction", [e["type"] for e in events])

    def test_compaction_needs_a_tail_worth_keeping(self):
        # A transcript shorter than the tail floor has nothing to summarise, and
        # must not spend a model call finding that out.
        msgs = ([{"role": "system", "content": "s"}, {"role": "user", "content": "t"}]
                + [{"role": "assistant", "content": "w" * 900} for _ in range(3)])
        called = []
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: (called.append(1), {"content": "S"})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        self.assertIsNone(agent.compact_messages(msgs, ref="p/m"))
        self.assertEqual(called, [])


class TestCostGovernor(ProjectFixture):
    """Showing what it costs has to hold while the turn is running, not after."""

    def _run_with_window(self, window, usage_total, budget=0):
        orig_resolve, orig_stream, orig_budget = (config.resolve_model,
                                                  agent.engine.stream_chat,
                                                  config.TURN_TOKEN_BUDGET)
        config.resolve_model = lambda ref=None: {"contextWindow": window,
                                                 "reasoning": False}
        config.TURN_TOKEN_BUDGET = budget
        self.addCleanup(setattr, config, "resolve_model", orig_resolve)
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)
        self.addCleanup(setattr, config, "TURN_TOKEN_BUDGET", orig_budget)
        steps = [[{"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": "list_files",
             "arguments": json.dumps({"path": "."})}]},
            {"type": "usage", "usage": {"input": usage_total, "output": 10,
                                        "total": usage_total + 10}},
            {"type": "done", "model": {"ref": "p/m"}}] for i in range(4)]
        steps.append(_text_step("done"))
        fake = ScriptedEngine(steps)
        agent.engine.stream_chat = fake
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}]
        return list(agent.run_turn(msgs, project=self.proj(), ref="p/m"))

    def test_warns_at_the_configured_fractions_of_the_window(self):
        events = self._run_with_window(window=1000, usage_total=300)
        warns = [e["message"] for e in events if e["type"] == "notify"
                 and e.get("level") == "warn" and "billed" in (e.get("message") or "")]
        self.assertTrue(warns, "no cost warning was emitted")
        self.assertIn("25%", warns[0])
        # Each fraction warns once, not on every subsequent step.
        self.assertEqual(len([w for w in warns if "25%" in w]), 1)

    def test_a_sub_percent_threshold_is_still_legible(self):
        # int(0.002 * 100) is 0, which read as "0% of the window"; a warning that
        # looks like a rounding error is a warning nobody acts on.
        orig = config.COST_WARN_FRACTIONS
        config.COST_WARN_FRACTIONS = (0.002,)
        self.addCleanup(setattr, config, "COST_WARN_FRACTIONS", orig)
        events = self._run_with_window(window=1_000_000, usage_total=5000)
        warns = [e["message"] for e in events if e["type"] == "notify"
                 and "billed" in (e.get("message") or "")]
        self.assertTrue(warns)
        self.assertIn("0.2%", warns[0])

    def test_no_warning_while_the_turn_is_cheap(self):
        events = self._run_with_window(window=1_000_000, usage_total=50)
        warns = [e for e in events if e["type"] == "notify" and e.get("level") == "warn"
                 and "billed" in (e.get("message") or "")]
        self.assertEqual(warns, [])

    def test_turn_budget_stops_the_turn_and_still_reports(self):
        events = self._run_with_window(window=1_000_000, usage_total=5000, budget=6000)
        kinds = [e["type"] for e in events]
        msgs = [e["message"] for e in events if e["type"] == "notify"]
        self.assertTrue(any("turn budget reached" in (m or "") for m in msgs), msgs)
        self.assertEqual(kinds[-1], "done")
        # It reports rather than stopping silent.
        self.assertTrue(any(e["type"] == "text" for e in events))


# ── 14. snapshots happen without being asked for ──────────────────────────
class TestAutoSnapshot(ProjectFixture):
    """README: the agent takes a snapshot before risky edits."""

    def test_first_edit_of_a_turn_snapshots_the_project(self):
        fake = ScriptedEngine([
            _tool_step(("c1", "write_file", {"path": "new.txt", "content": "hello"}),
                       ("c2", "write_file", {"path": "new2.txt", "content": "hi"})),
            _text_step("wrote two files")])
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "write"}]
        events = list(agent.run_turn(msgs, project=self.proj(), ref="p/m", session="S"))
        notes = [e["message"] for e in events if e["type"] == "notify"]
        self.assertTrue(any("snapshot taken" in (n or "") for n in notes), notes)
        # Once per turn, not once per edit.
        self.assertEqual(len([n for n in notes if "snapshot taken" in (n or "")]), 1)
        saved = list(config.CHECKPOINT_DIR.iterdir())
        self.assertEqual(len(saved), 1)
        self.assertTrue((self.root / "new.txt").exists())
        # The snapshot is attributed to the session that caused it, so the ledger
        # can be filtered per conversation.
        rows = [r for r in audit.recent(20) if r["event"] == "auto_snapshot"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session"], "S")
        self.assertEqual(rows[0]["tool"], "write_file")

    def test_a_read_only_turn_takes_no_snapshot(self):
        fake = ScriptedEngine([_tool_step(("c1", "read_file", {"path": "alpha.py"})),
                               _text_step("read it")])
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "read"}]
        list(agent.run_turn(msgs, project=self.proj(), ref="p/m"))
        self.assertEqual(list(config.CHECKPOINT_DIR.iterdir()), [])

    def test_no_project_means_no_snapshot_of_the_home_directory(self):
        fake = ScriptedEngine([_tool_step(("c1", "write_file",
                                          {"path": "x.txt", "content": "x"})),
                               _text_step("done")])
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "w"}]
        events = list(agent.run_turn(msgs, project=None, ref="p/m"))
        notes = [e.get("message") or "" for e in events if e["type"] == "notify"]
        self.assertFalse(any("snapshot taken" in n for n in notes))

    def test_a_failed_snapshot_does_not_block_the_edit(self):
        orig_snap = agent.extras.snapshot
        agent.extras.snapshot = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("disk full"))
        self.addCleanup(setattr, agent.extras, "snapshot", orig_snap)
        fake = ScriptedEngine([_tool_step(("c1", "write_file",
                                          {"path": "new.txt", "content": "hello"})),
                               _text_step("done")])
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "w"}]
        events = list(agent.run_turn(msgs, project=self.proj(), ref="p/m"))
        ended = [e for e in events if e["type"] == "tool_end"]
        self.assertFalse(ended[0]["is_error"], ended[0]["result"])
        self.assertTrue((self.root / "new.txt").exists())


# ── 15. guidance does not anchor on "what you changed" ────────────────────
class TestGuidanceWording(unittest.TestCase):
    def test_budget_and_closing_lead_with_the_finding(self):
        for text in (guidance._BUDGET, guidance._CLOSING):
            self.assertLess(text.index("finding"), text.index("changed"),
                            "the report prompt still leads with 'what you changed'")

    def test_a_timeout_gets_its_own_advice(self):
        block = guidance.for_step(step=1, steps=24,
                                  errors=[("run_shell", "ERROR: timed out after 180s")])
        self.assertIn("timed out", block)
        self.assertIn("Do not re-run the same command shape", block)

    def test_an_ordinary_failure_gets_the_ordinary_card(self):
        block = guidance.for_step(step=1, steps=24,
                                  errors=[("read_file", "ERROR: does not exist")])
        self.assertIn("read_file", block)
        self.assertNotIn("pipe buffer", block)


# ── 16. the compaction trigger follows the window, not a flat fraction ────
class TestReserveTrigger(unittest.TestCase):
    """What must stay free is room for the next turn, which is roughly constant."""

    def test_large_window_fills_almost_completely(self):
        # Claude Code, read out of 2.1.222: a 1M window triggers near 967,000.
        target = config.context_fill_target(1_000_000)
        self.assertEqual(target, 1_000_000 - config.CONTEXT_RESERVE_TOKENS)
        self.assertGreater(target / 1_000_000, 0.95)

    def test_200k_window_lands_near_83_percent(self):
        target = config.context_fill_target(200_000)
        self.assertEqual(target, 200_000 - config.CONTEXT_RESERVE_TOKENS)
        self.assertAlmostEqual(target / 200_000, 0.835, places=2)

    def test_a_window_smaller_than_the_reserve_is_floored_not_negative(self):
        # Subtracting 33K from an 8K window is nonsense; the floor takes over and
        # the model still gets half its context to work in.
        self.assertEqual(config.context_fill_target(8_000), 4_000)
        self.assertEqual(config.context_fill_target(32_000), 16_000)

    def test_a_medium_window_is_not_over_filled(self):
        # Where the reserve is small relative to the window it still binds, and the
        # free space is exactly the reserve, never less.
        target = config.context_fill_target(40_000)
        self.assertEqual(target, 20_000)      # floored at half
        self.assertEqual(config.context_fill_target(100_000),
                         100_000 - config.CONTEXT_RESERVE_TOKENS)

    def test_an_explicit_fraction_overrides_the_reserve_model(self):
        orig = config.COMPACT_AT
        config.COMPACT_AT = 0.65
        self.addCleanup(setattr, config, "COMPACT_AT", orig)
        self.assertEqual(config.context_fill_target(1_000_000), 650_000)

    def test_unknown_window_has_no_target(self):
        self.assertEqual(config.context_fill_target(0), 0)

    def test_the_reported_reserve_matches_the_trigger(self):
        # The interface shows a reserve; it has to be the same arithmetic the
        # compactor uses, or the bar and the behaviour disagree.
        for window in (8_000, 32_000, 200_000, 1_000_000):
            reserve = window - config.context_fill_target(window)
            self.assertGreaterEqual(reserve, 0)
            self.assertLessEqual(reserve, window)


class TestContextMeterFollowsTheWindow(Isolated):
    """The bar the person reads and the trigger that compacts are one number.

    Item 8's defect was a units mismatch: Anthropic reports `input_tokens` as
    only the uncached remainder while an OpenAI-shaped provider reports the whole
    prompt, and the meter was fed the raw Anthropic figure. A session sitting at
    60% of its window displayed 6%, and `should_compact`, which reads that same
    field, never fired. These pin what replaced it: the window comes from the
    session's own model, and the percentage drawn is the percentage that triggers.
    """

    def setUp(self):
        super().setUp()
        config.write_json(config.MODELS_FILE, {
            "default": "p/big",
            "providers": {"p": {
                "baseUrl": "https://example.invalid/v1", "apiKey": "k",
                "models": [{"id": "big", "contextWindow": 1_000_000},
                           {"id": "small", "contextWindow": 32_000}]}}})

    def _rec(self, model="p/big", turns=8):
        return {"id": "mtr", "model": model,
                "messages": [{"role": "user" if i % 2 else "assistant",
                              "content": "filler " * 60} for i in range(turns)]}

    def test_the_window_is_the_sessions_own_model_not_a_global_guess(self):
        big = session_runtime._context_window(self._rec("p/big"))
        small = session_runtime._context_window(self._rec("p/small"))
        self.assertEqual((big, small), (1_000_000, 32_000),
                         "one flat window for every model is what made the bar lie")

    def test_a_cached_call_still_occupies_the_whole_window(self):
        """The exact shape that broke: 590k of a 600k prompt served from cache."""
        rec = self._rec()
        session_runtime._usage_event(rec, {"input": 600_000, "output": 2_000,
                                           "cache_read": 590_000})
        ctx = rec["usage"]["context"]
        self.assertEqual(ctx["tokens"], 602_000,
                         "the meter is the billed window, cache reads included")
        self.assertEqual(ctx["percent"], 60.2)

    def test_the_mark_the_bar_draws_is_the_mark_that_compacts(self):
        for model, window in (("p/big", 1_000_000), ("p/small", 32_000)):
            target = config.context_fill_target(window)
            rec = self._rec(model)
            session_runtime._set_context(rec, target)
            ctx = rec["usage"]["context"]
            # app.js puts the compaction mark at (1 - reserve / window) * 100.
            drawn = (1 - ctx["reserve"] / ctx["window"]) * 100
            self.assertAlmostEqual(drawn, target / window * 100, places=1,
                                   msg=f"{model}: the bar's mark is not the trigger")
            self.assertFalse(agent.should_compact(rec),
                             f"{model}: compacts on the mark, not before it")
            session_runtime._set_context(rec, target + 1)
            self.assertTrue(agent.should_compact(rec),
                            f"{model}: passes the mark without firing")

    def test_an_unknown_window_shows_nothing_rather_than_a_fake_zero(self):
        rec = self._rec("p/not-in-the-registry")
        session_runtime._set_context(rec, 12_000)
        ctx = rec["usage"]["context"]
        self.assertEqual(ctx["window"], 0)
        self.assertIsNone(ctx["percent"],
                          "0% claims an empty context; None admits we do not know")
        self.assertEqual(ctx["reserve"], 0)

    def test_a_call_that_reported_no_usage_leaves_the_meter_where_it_was(self):
        rec = self._rec()
        session_runtime._usage_event(rec, {"input": 250_000, "output": 1_000})
        before = rec["usage"]["context"]["tokens"]
        session_runtime._usage_event(rec, {})
        self.assertEqual(rec["usage"]["context"]["tokens"], before,
                         "a silent report must not erase the reading")


class TestCompactionMechanics(Isolated):
    """The cheap pre-pass, and what happens when the summariser fails."""

    def test_old_tool_output_is_pruned_before_paying_for_a_summary(self):
        old = [{"role": "assistant", "content": "read it",
                "tools": [{"id": "c1", "name": "grep_files", "args": {},
                           "result": "z" * 40000, "is_error": False}]}]
        reclaimed = agent._prune_old_output(old)
        self.assertGreater(reclaimed, 30000)
        self.assertIn("cleared to save context", old[0]["tools"][0]["result"])

    def test_small_results_are_left_alone(self):
        old = [{"role": "assistant", "content": "x",
                "tools": [{"id": "c1", "name": "list_files", "args": {},
                           "result": "a.py\nb.py", "is_error": False}]}]
        self.assertEqual(agent._prune_old_output(old), 0)
        self.assertEqual(old[0]["tools"][0]["result"], "a.py\nb.py")

    def test_wire_shape_results_are_pruned_too(self):
        old = [{"role": "tool", "tool_call_id": "c1", "content": "z" * 40000}]
        self.assertGreater(agent._prune_old_output(old), 30000)
        self.assertIn("cleared to save context", old[0]["content"])

    def test_a_failed_summariser_falls_back_instead_of_doing_nothing(self):
        # Returning None here meant the transcript stayed full, the window cap
        # elided it, and the work was lost with no record of why.
        orig = agent.engine.chat

        def boom(*a, **kw):
            raise agent.engine.EngineError("HTTP 503: summariser down")
        agent.engine.chat = boom
        self.addCleanup(setattr, agent.engine, "chat", orig)
        digest = "user: fix calc.py\n  tool edit_file {'path': 'src/calc.py'}\n  tool run_shell FAILED"
        summary, err = agent._summarise(digest, ref="p/m")
        self.assertIn("summariser was unavailable", summary)
        self.assertIn("src/calc.py", summary)
        self.assertIn("FAILED", summary)
        self.assertIn("503", err)

    def test_an_empty_summary_also_falls_back(self):
        orig = agent.engine.chat
        agent.engine.chat = lambda *a, **kw: {"content": "   "}
        self.addCleanup(setattr, agent.engine, "chat", orig)
        summary, err = agent._summarise("user: do x\n  tool read_file {'path': 'a/b.py'}")
        self.assertIn("a/b.py", summary)
        self.assertTrue(err)

    def test_fallback_extracts_paths_and_tool_tally(self):
        digest = ("user: investigate\n  tool read_file {'path': 'backend/agent.py'}\n"
                  "  tool grep_files {'pattern': 'x'}\n  tool read_file {'path': 'README.md'}")
        out = agent._fallback_summary(digest)
        self.assertIn("backend/agent.py", out)
        self.assertIn("README.md", out)
        self.assertIn("read_file x2", out)

    def test_the_summary_input_is_capped(self):
        # The summariser call must not itself overflow the window it relieves.
        seen = []
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: (seen.append(m), {"content": "s"})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        agent._summarise("q" * (config.SUMMARY_INPUT_MAX_CHARS + 50000))
        sent = seen[0][1]["content"]
        self.assertLessEqual(len(sent), config.SUMMARY_INPUT_MAX_CHARS)

    def test_the_summariser_is_the_model_in_use_and_no_override_is_read(self):
        # `TACIT_COMPACT_MODEL` let a model nobody had chosen from any panel write
        # the handover note. It is gone, and the constant with it: the session's
        # own model does the job, the only nominated backup is the Settings
        # fallback, and every notice names whichever one answered.
        self.assertFalse(hasattr(config, "COMPACT_MODEL"),
                         "an override with no Settings surface is a hidden model")
        seen = []
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: (seen.append(kw.get("ref")),
                                             {"content": "s"})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        agent._summarise("digest", ref="expensive/working-model")
        self.assertEqual(seen[0], "expensive/working-model")

    def test_the_working_model_is_used_when_none_is_nominated(self):
        seen = []
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: (seen.append(kw.get("ref")),
                                             {"content": "s"})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        agent._summarise("digest", ref="p/m")
        self.assertEqual(seen[0], "p/m")

    def test_a_digest_wider_than_one_call_is_summarised_in_parts(self):
        # A digest wider than the input cap used to be sliced to its newest
        # end, and everything before the slice was silently absent from the
        # note. Each part is summarised and the part notes are merged, so the
        # whole region reaches the one note.
        orig = agent.engine.chat
        seen = []
        agent.engine.chat = lambda m, **kw: (
            seen.append(m[1]["content"]),
            {"content": "note: " + m[1]["content"][:400]})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        rows = [f"user: part {i} " + "x" * 6000 for i in range(30)]
        summary, err = agent._summarise_region("\n\n".join(rows), ref="p/m")
        self.assertEqual(err, "")
        self.assertEqual(len(seen), 3)          # two parts plus the merge call
        # The two parts are summarised concurrently, so which one reaches the stub
        # first is the scheduler's, not the fold's (`test_the_part_count_is_bounded`
        # says the same a few lines below). Asserting on positions here made this test
        # fail in a full run and pass alone. What the fold promises is that both parts
        # were summarised, so both names have to appear among them, and the merge,
        # which runs after both, is the one whose position is real.
        parts = seen[:2]
        for part in parts:
            self.assertLessEqual(len(part), config.SUMMARY_INPUT_MAX_CHARS)
        self.assertTrue(any("part 0" in p for p in parts),
                        "the oldest part is not among the summarised parts")
        self.assertTrue(any("part 26" in p for p in parts),
                        "the newest part is not among the summarised parts")
        self.assertTrue(seen[2].startswith("note: "),
                        "the merge is called on the part notes, not the raw rows")
        self.assertIn("part 0", seen[2])        # the merge sees every part note
        self.assertIn("part 26", seen[2])
        self.assertTrue(summary)

    def test_the_part_count_is_bounded(self):
        # Without a bound, a pathological region turns one fold into dozens of
        # summariser calls. Past the bound the oldest parts are dropped, the
        # same newest-kept rule the single slice had.
        orig_cap = config.SUMMARY_INPUT_MAX_CHARS
        config.SUMMARY_INPUT_MAX_CHARS = 500
        self.addCleanup(setattr, config, "SUMMARY_INPUT_MAX_CHARS", orig_cap)
        orig = agent.engine.chat
        seen = []
        agent.engine.chat = lambda m, **kw: (
            seen.append(m[1]["content"]),
            {"content": "note: " + m[1]["content"][:400]})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        rows = [f"user: row {i} " + "y" * 120 for i in range(40)]
        agent._summarise_region("\n\n".join(rows), ref="p/m")
        self.assertEqual(len(seen), agent._SUMMARY_PARTS_MAX + 1)
        # The parts run concurrently, so the order the stub sees the calls in
        # is the scheduler's, not the submission's. What the fold promises is
        # which rows reach the summariser, not the order they were observed.
        self.assertTrue(any("row 39" in s for s in seen[:-1]),
                        "the newest part is summarised")
        self.assertFalse(any("row 0 " in s for s in seen[:-1]),
                         "the oldest parts were dropped, not summarised")

    def test_a_failed_part_falls_back_and_the_rest_still_merge(self):
        # One part failing must not lose the region: that part contributes its
        # deterministic fallback, the merge still runs, and the error is
        # reported so the degraded note is visible to the operator.
        orig = agent.engine.chat
        calls = {"n": 0}

        seen = []

        def flaky(messages, **kw):
            calls["n"] += 1
            seen.append(messages[1]["content"])
            # Fail by content, not by call order: the parts run concurrently,
            # so which call is first is the scheduler's choice, and the fold's
            # promise has to hold whichever part is the one that fails.
            if "part 0 " in messages[1]["content"]:
                raise agent.engine.EngineError("HTTP 503: part down")
            return {"content": "note: " + messages[1]["content"][:400]}
        agent.engine.chat = flaky
        self.addCleanup(setattr, agent.engine, "chat", orig)
        rows = [f"user: part {i} " + "z" * 6000 for i in range(30)]
        summary, err = agent._summarise_region("\n\n".join(rows), ref="p/m")
        self.assertIn("503", err)
        self.assertIn("summariser was unavailable", summary)
        self.assertEqual(len(seen), 3)          # two parts plus the merge call
        self.assertTrue(any("part 26" in s for s in seen[:-1]),
                        "the healthy part was summarised")
        self.assertIn("part 26", seen[2])       # and its note reached the merge
        self.assertIn("summariser was unavailable", seen[2])


# ── the reclamation has to cross the process boundary ────────────────────
class TestCompactionReachesTheStore(Isolated):
    """A turn runs in a subprocess, and its parent writes the transcript.

    The two disagreed by design and nobody reconciled them: the worker compacted
    its own wire list to stay under the window, the parent rebuilt the record from
    the turn's trace, every step verbatim. So `saved_compaction` climbed into the
    millions while not one session on the machine held a summary row, and
    `should_compact` (reading the last billed prompt, which that very compaction
    had shrunk) stayed asleep at 11% over a 640,000-token transcript.
    """

    def _rec(self, turns=100, window=262_144, meter=29_393, bulk=19000):
        msgs = [{"role": "user", "content": "the task: fix calc.py"}]
        for i in range(turns):
            msgs.append({"role": "assistant", "content": f"step {i}",
                         "tools": [{"id": f"c{i}", "name": "read_file",
                                    "args": {"path": "calc.py"},
                                    "result": "x" * bulk, "is_error": False}]})
        return {"id": "x", "model": "p/m", "messages": msgs,
                "usage": {"context": {"tokens": meter, "window": window}}}

    def test_a_full_record_compacts_even_when_the_meter_reads_low(self):
        # The shape that never fired: a session carrying 1.9M characters of
        # transcript while the last billed prompt read 11% of the window. The
        # store's own trigger carries headroom (STORE_COMPACT_FACTOR), so the
        # fixture has to be over twice the fill target, not merely over it.
        rec = self._rec()
        self.assertLess(rec["usage"]["context"]["tokens"],
                        config.context_fill_target(262_144),
                        "the meter is deliberately the small number in this test")
        self.assertTrue(agent.should_compact(rec),
                        "the stored transcript is what gets re-sent next turn")

    def test_the_meter_still_wins_when_it_is_the_larger_number(self):
        # Tool schemas and the standing prompt are in the billed figure and not in
        # the transcript, so passing the mark on the provider's number still fires.
        rec = self._rec(turns=6, meter=300_000)
        self.assertTrue(agent.should_compact(rec))

    def test_a_short_record_is_left_alone_however_the_meter_reads(self):
        rec = self._rec(turns=3, meter=300_000)
        self.assertFalse(agent.should_compact(rec),
                         "four rows is not enough transcript to fold and keep a tail")

    def test_a_mid_turn_compaction_lands_in_the_stored_record(self):
        rec = self._rec()
        before = len(rec["messages"])
        saved = agent.apply_stored_summary(rec, "NOTE: read calc.py 100 times",
                                           kept_tokens=8000)
        self.assertGreater(saved, 0)
        self.assertLess(len(rec["messages"]), before)
        notes = [m for m in rec["messages"] if m.get("role") == "summary"]
        self.assertEqual(len(notes), 1)
        self.assertIn("read calc.py", notes[0]["content"])
        # The task is pinned: a session that forgets its own question restarts it.
        self.assertEqual(rec["messages"][0]["content"], "the task: fix calc.py")

    def test_work_added_after_the_note_is_kept_verbatim(self):
        # The note describes what the worker had folded; everything it did after
        # that is in nobody's summary, so the fold must never reach it.
        rec = self._rec()
        last_two = [m["content"] for m in rec["messages"][-2:]]
        agent.apply_stored_summary(rec, "NOTE", kept_tokens=0, newer_rows=2)
        self.assertEqual([m["content"] for m in rec["messages"]][-2:], last_two)
        self.assertEqual(len(rec["messages"]), 4)   # task, note, the two kept steps

    def test_a_second_fold_refines_the_note_instead_of_stacking_two(self):
        rec = self._rec()
        agent.apply_stored_summary(rec, "FIRST NOTE", kept_tokens=1000)
        for i in range(30):
            rec["messages"].append(
                {"role": "assistant", "content": f"later {i}",
                 "tools": [{"id": f"l{i}", "name": "grep_files", "args": {},
                            "result": "y" * 9000, "is_error": False}]})
        agent.apply_stored_summary(rec, "SECOND NOTE", kept_tokens=1000)
        notes = [m for m in rec["messages"] if m.get("role") == "summary"]
        self.assertEqual(len(notes), 1)
        self.assertIn("SECOND NOTE", notes[0]["content"])
        self.assertNotIn("FIRST NOTE", json.dumps(rec["messages"]))

    def test_a_fold_that_would_not_shrink_the_record_does_nothing(self):
        rec = {"id": "x", "messages": [{"role": "user", "content": "t"},
                                       {"role": "assistant", "content": "a"}]}
        self.assertEqual(agent.apply_stored_summary(rec, "NOTE", kept_tokens=100000), 0)
        self.assertEqual(len(rec["messages"]), 2)

    def test_an_empty_note_is_not_written_into_the_transcript(self):
        rec = self._rec()
        before = len(rec["messages"])
        self.assertEqual(agent.apply_stored_summary(rec, "   ", kept_tokens=1000), 0)
        self.assertEqual(len(rec["messages"]), before)

    def test_the_compaction_event_carries_the_note_and_the_tail_it_replaced(self):
        # The contract across the boundary: without these two fields the parent
        # cannot know what the summary stands for, or how wide to keep the tail.
        msgs = ([{"role": "system", "content": "standing prompt"},
                 {"role": "user", "content": "THE TASK"}]
                + [{"role": "assistant", "content": f"step {i} " + "w" * 4000}
                   for i in range(30)])
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: {"content": "THE NOTE"}
        self.addCleanup(setattr, agent.engine, "chat", orig)
        info = agent.compact_messages(msgs, ref="p/m", budget_chars=40_000)
        self.assertEqual(info["summary"], "THE NOTE")
        self.assertGreater(info["kept_tokens"], 0)
        self.assertGreater(info["kept"], 0)

    def test_the_drivers_epilogue_writes_the_workers_note_to_disk(self):
        # The seam the whole bug lived in: the turn runs in a subprocess, its
        # parent rebuilds the transcript from `trace`, and the note has to be in
        # what the parent saves, or nothing was reclaimed at all.
        # The record has to exist on disk first: `store.save` refuses one whose
        # file and index row are both gone, which is the anti-resurrection guard
        # and not a failure of the fold.
        store.create(title="fold", model="p/m", sid="x")
        rec = self._rec()
        store.save(rec)
        self.assertEqual(len(store.get("x")["messages"]), 101)
        trace = []

        def fake_run_turn(messages, **kw):
            trace.append({"text": "step a", "tools": []})
            yield {"type": "compaction", "compacted": 20, "kept": 3,
                   "chars_before": 900000, "chars_after": 40000, "saved": 215000,
                   "summary": "NOTE FROM THE WORKER", "kept_tokens": 6000}
            trace.append({"text": "step b", "tools": []})
            yield {"type": "done"}

        orig_run, orig_bus, orig_state = (session_runtime.agent.run_turn,
                                          session_runtime.turn_bus,
                                          session_runtime.session_state)
        published = []
        session_runtime.agent.run_turn = fake_run_turn
        session_runtime.turn_bus = types.SimpleNamespace(
            publish=lambda ev: published.append(ev), finish=lambda *a, **kw: None,
            start=lambda *a, **kw: None)
        session_runtime.session_state = types.SimpleNamespace(
            running=lambda sid: None, end=lambda sid: None,
            begin=lambda *a, **kw: None, busy=lambda sid: False)
        self.addCleanup(setattr, session_runtime.agent, "run_turn", orig_run)
        self.addCleanup(setattr, session_runtime, "turn_bus", orig_bus)
        self.addCleanup(setattr, session_runtime, "session_state", orig_state)

        run = {"stop": threading.Event(), "steer": [], "worker": None,
               "thread": None, "loop": None}
        session_runtime._drive_turn(
            "x", rec, [], project=None, ref="p/m", chat=True, has_instructions=False,
            reasoning=None, trace=trace, run=run,
            bus=types.SimpleNamespace(publish=lambda ev: published.append(ev)))

        saved = session_runtime.store.get("x") or {}
        notes = [m for m in (saved.get("messages") or []) if m.get("role") == "summary"]
        self.assertEqual(len(notes), 1, "the note has to reach the store")
        self.assertIn("NOTE FROM THE WORKER", notes[0]["content"])
        # Step b ran after the note was written, so no summary describes it.
        self.assertIn("step b", json.dumps(saved.get("messages") or []))
        self.assertLess(len(saved["messages"]), 103,
                        "the record came down: 101 rows in, a folded note out")

    def test_a_fold_the_record_did_not_need_stays_wire_only(self):
        # The other half of the seam: a mid-turn fold exists to keep the wire
        # under the window. If the stored record is under the fill target
        # anyway, the fold must not be written into it — the record keeps
        # every row and elision serves the newest budget worth next turn, the
        # way it did before mid-turn folds became persistent. The ledger still
        # records the saving: the fold did carry the rest of the turn.
        store.create(title="wire only", model="p/m", sid="x")
        rec = self._rec(turns=6)
        store.save(rec)
        self.assertFalse(agent.should_compact(rec),
                         "the record is deliberately under the fill target")
        trace = []

        def fake_run_turn(messages, **kw):
            trace.append({"text": "step a", "tools": []})
            yield {"type": "compaction", "compacted": 2, "kept": 3,
                   "chars_before": 900000, "chars_after": 40000, "saved": 215000,
                   "summary": "NOTE FROM THE WORKER", "kept_tokens": 6000}
            trace.append({"text": "step b", "tools": []})
            yield {"type": "done"}

        orig_run, orig_bus, orig_state = (session_runtime.agent.run_turn,
                                          session_runtime.turn_bus,
                                          session_runtime.session_state)
        published = []
        session_runtime.agent.run_turn = fake_run_turn
        session_runtime.turn_bus = types.SimpleNamespace(
            publish=lambda ev: published.append(ev), finish=lambda *a, **kw: None,
            start=lambda *a, **kw: None)
        session_runtime.session_state = types.SimpleNamespace(
            running=lambda sid: None, end=lambda sid: None,
            begin=lambda *a, **kw: None, busy=lambda sid: False)
        self.addCleanup(setattr, session_runtime.agent, "run_turn", orig_run)
        self.addCleanup(setattr, session_runtime, "turn_bus", orig_bus)
        self.addCleanup(setattr, session_runtime, "session_state", orig_state)

        run = {"stop": threading.Event(), "steer": [], "worker": None,
               "thread": None, "loop": None}
        session_runtime._drive_turn(
            "x", rec, [], project=None, ref="p/m", chat=True, has_instructions=False,
            reasoning=None, trace=trace, run=run,
            bus=types.SimpleNamespace(publish=lambda ev: published.append(ev)))

        saved = session_runtime.store.get("x") or {}
        notes = [m for m in (saved.get("messages") or []) if m.get("role") == "summary"]
        self.assertEqual(notes, [],
                         "a fold the record did not need must not be written into it")
        self.assertIn("step a", json.dumps(saved.get("messages") or []))
        self.assertIn("step b", json.dumps(saved.get("messages") or []))
        self.assertGreater((saved.get("metrics") or {}).get("saved_compaction"), 0,
                           "the wire saving is real even where the fold was not kept")

    def test_a_fold_the_wire_needed_lands_once_the_store_passes_the_plain_target(self):
        # The band between the plain fill target and twice it: should_compact
        # says no (the stored measure carries 2x headroom), but the wire already
        # needed a fold, so the note must reach the store rather than ride back
        # whole into the next turn. turns=50 at 19k chars a row sits over the
        # plain target and under twice it.
        store.create(title="band", model="p/m", sid="x")
        rec = self._rec(turns=50)
        store.save(rec)
        target = config.context_fill_target(262_144)
        self.assertFalse(agent.should_compact(rec),
                         "the fixture is deliberately under twice the target")
        self.assertGreater(agent.stored_tokens(rec["messages"]), target,
                           "but over the plain target")
        trace = []

        def fake_run_turn(messages, **kw):
            trace.append({"text": "step a", "tools": []})
            yield {"type": "compaction", "compacted": 20, "kept": 3,
                   "chars_before": 900000, "chars_after": 40000, "saved": 215000,
                   "summary": "NOTE FROM THE WORKER", "kept_tokens": 6000}
            trace.append({"text": "step b", "tools": []})
            yield {"type": "done"}

        orig_run, orig_bus, orig_state = (session_runtime.agent.run_turn,
                                          session_runtime.turn_bus,
                                          session_runtime.session_state)
        published = []
        session_runtime.agent.run_turn = fake_run_turn
        session_runtime.turn_bus = types.SimpleNamespace(
            publish=lambda ev: published.append(ev), finish=lambda *a, **kw: None,
            start=lambda *a, **kw: None)
        session_runtime.session_state = types.SimpleNamespace(
            running=lambda sid: None, end=lambda sid: None,
            begin=lambda *a, **kw: None, busy=lambda sid: False)
        self.addCleanup(setattr, session_runtime.agent, "run_turn", orig_run)
        self.addCleanup(setattr, session_runtime, "turn_bus", orig_bus)
        self.addCleanup(setattr, session_runtime, "session_state", orig_state)

        run = {"stop": threading.Event(), "steer": [], "worker": None,
               "thread": None, "loop": None}
        session_runtime._drive_turn(
            "x", rec, [], project=None, ref="p/m", chat=True, has_instructions=False,
            reasoning=None, trace=trace, run=run,
            bus=types.SimpleNamespace(publish=lambda ev: published.append(ev)))

        saved = session_runtime.store.get("x") or {}
        notes = [m for m in (saved.get("messages") or []) if m.get("role") == "summary"]
        self.assertEqual(len(notes), 1,
                         "a fold the wire needed must reach the store past the plain target")
        self.assertIn("NOTE FROM THE WORKER", notes[0]["content"])

    def test_a_hand_compaction_moves_the_meter_and_the_ledger(self):
        # The interface's "Compact context" command. It used to fold the record and
        # tell nobody: the bar kept reading the old fill over a transcript that had
        # just been compacted, and the dashboard's saved-by-compaction row stayed
        # at zero for a saving nobody had ever recorded.
        rec = self._rec()
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: {"content": "NOTE FROM THE SUMMARISER"}
        self.addCleanup(setattr, agent.engine, "chat", orig)
        record_before = agent.stored_tokens(rec["messages"])
        info = session_runtime.compact_now(rec, force=True)
        self.assertTrue(info["compacted"])
        self.assertGreater(info["saved_tokens"], 0)
        self.assertEqual(info["model"], "p/m",
                         "which model wrote the note is a fact the person can see")
        # The tail keeps a share of the region now, not a flat 8k tokens, so the
        # meter lands on the kept tail. Against a billed figure that was lying
        # low (elision had kept the last prompt small over a fat record) that
        # can read higher than before — the floor exists so the bar does not
        # lie low over a record that still holds the kept tail. What must hold
        # is that the meter follows the record the fold actually left behind.
        self.assertLess(rec["usage"]["context"]["tokens"], record_before,
                        "the meter follows the record the fold left behind")
        self.assertFalse(rec["usage"]["compacting"], "the pulse ends with the call")
        self.assertGreater((rec.get("metrics") or {}).get("saved_compaction"), 0)

    def test_compact_now_respects_the_trigger_unless_forced(self):
        rec = self._rec(turns=6, meter=100)
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: {"content": "NOTE"}
        self.addCleanup(setattr, agent.engine, "chat", orig)
        self.assertIsNone(session_runtime.compact_now(rec),
                          "an auto pass over a record under budget pays no model call")
        self.assertTrue(session_runtime.compact_now(rec, force=True)["compacted"])

    def test_the_meter_never_reads_below_the_record_that_survives(self):
        # The saving is measured on the stored record and the meter holds a billed
        # prompt, so subtracting alone drove the 99% session to 0% right after a
        # compaction that had just kept 40,000 characters of work verbatim.
        rec = self._rec(turns=1)
        rec["usage"] = {"context": {"tokens": 259_730, "window": 262_144,
                                    "percent": 99.1}}
        session_runtime._lower_context(rec, 350_000)
        ctx = rec["usage"]["context"]
        self.assertGreaterEqual(ctx["tokens"], agent.stored_tokens(rec["messages"]),
                                "the bar cannot claim an empty context it just filled")
        self.assertGreater(ctx["percent"], 0)

    def test_lowering_the_context_actually_lowers_it(self):
        # It used to read `max(current, saved)`, which can only hold the line up:
        # a compaction that reclaimed 300,000 tokens left the bar at 99%.
        rec = {"usage": {"context": {"tokens": 259_730, "window": 262_144,
                                     "percent": 99.1}}}
        session_runtime._lower_context(rec, 200_000)
        ctx = rec["usage"]["context"]
        self.assertEqual(ctx["tokens"], 59_730)
        self.assertEqual(ctx["percent"], 22.8)


# ── a model nobody chose must never answer ─────────────────────────────
class TestModelResolution(Isolated):
    """`resolve_model` used to end with the first model in the registry.

    A session naming `zai_cn/glm-4.5` after that provider was deleted silently ran
    on whatever `model_list()` returned first, at another model's cost, quality and
    context window, with no trace in the transcript. The honest shape: the ref,
    else the default when no ref was given, else the fallback a person nominated in
    Settings, else nothing, and an error that names what failed.
    """

    def setUp(self):
        super().setUp()
        config.write_json(config.MODELS_FILE, {
            "default": "alpha/one",
            "providers": {
                "alpha": {"baseUrl": "https://a.invalid/v1", "apiKey": "k",
                          "models": [{"id": "one", "contextWindow": 200_000}]},
                "beta": {"baseUrl": "https://b.invalid/v1", "apiKey": "k",
                         "models": [{"id": "two", "contextWindow": 32_000}]}}})

    def test_an_unknown_provider_is_not_answered_with_the_first_model(self):
        self.assertIsNone(config.resolve_model("zeta/gone"))

    def test_the_nominated_fallback_may_take_a_model_that_is_gone(self):
        config.save_prefs({"fallbackModel": "beta/two"})
        self.assertEqual(config.resolve_model("zeta/gone")["ref"], "beta/two")

    def test_a_session_with_no_model_at_all_falls_back_too(self):
        config.write_json(config.MODELS_FILE, {"default": "", "providers": {
            "beta": {"baseUrl": "https://b.invalid/v1", "apiKey": "k",
                     "models": [{"id": "two"}]}}})
        config.save_prefs({"fallbackModel": "beta/two"})
        self.assertEqual(config.resolve_model(None)["ref"], "beta/two")

    def test_with_no_fallback_there_is_no_model_and_the_error_says_so(self):
        with self.assertRaises(engine.EngineError) as got:
            engine._target("zeta/gone")
        msg = str(got.exception)
        self.assertIn("zeta/gone", msg, "name the ref that failed, not a generic fault")
        self.assertIn("fallback", msg, "and say what the person can do about it")

    def test_the_environment_can_nominate_the_fallback_without_a_panel_write(self):
        orig = os.environ.pop("TACIT_FALLBACK_MODEL", None)
        os.environ["TACIT_FALLBACK_MODEL"] = "alpha/one"
        self.addCleanup(os.environ.pop, "TACIT_FALLBACK_MODEL", None)
        if orig is not None:      # a pinned deploy keeps whatever it pinned
            self.addCleanup(os.environ.__setitem__, "TACIT_FALLBACK_MODEL", orig)
        self.assertEqual(config.fallback_model(), "alpha/one")

    def test_validation_is_never_answered_by_the_fallback(self):
        # A settings POST asks "is this name real", and the fallback answering for
        # a name the caller typed would store a model that does not exist.
        config.save_prefs({"fallbackModel": "beta/two"})
        self.assertFalse(config.known_model("zeta/gone"))
        self.assertTrue(config.known_model("beta/two"))
        self.assertTrue(config.known_model("alpha/one"))

    def test_the_fallback_is_reported_as_the_model_that_wrote_the_note(self):
        config.save_prefs({"fallbackModel": "beta/two"})
        self.assertEqual(session_runtime.summariser_name("zeta/gone"), "beta/two")
        self.assertEqual(session_runtime.summariser_name("alpha/one"), "alpha/one")

    def test_the_fold_follows_the_same_resolution_the_notice_names(self):
        # The notice and the call resolving differently is how a notice comes to
        # name a model that did not write the note; both go through one helper.
        config.save_prefs({"fallbackModel": "beta/two"})
        seen = []
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: (seen.append(kw.get("ref")),
                                             {"content": "s"})[1]
        self.addCleanup(setattr, agent.engine, "chat", orig)
        agent._summarise("digest", ref="zeta/gone")
        self.assertEqual(seen[0], "beta/two",
                         "a gone session model is replaced by the fallback")
        agent._summarise("digest", ref="alpha/one")
        self.assertEqual(seen[1], "alpha/one",
                         "a live session model writes its own note")


# ── the backup a person can see and choose, not one the code picks for them ──
class TestFallbackIsAChoice(Isolated):
    """A fallback you cannot set is the same bug as one you never knew about.

    The substitution that used to live in `resolve_model` answered a missing model
    with the registry's first row. Removing it without giving the person a way to
    nominate a backup would just move the silence, so the route and the Settings
    control are pinned here: the endpoint stores what it is told and refuses what it
    does not recognise, and the General tab is wired to it rather than to a dead id.
    """

    def setUp(self):
        super().setUp()
        config.write_json(config.MODELS_FILE, {
            "default": "alpha/one",
            "providers": {
                "alpha": {"baseUrl": "https://a.invalid/v1", "apiKey": "k",
                          "models": [{"id": "one", "contextWindow": 200_000}]},
                "beta": {"baseUrl": "https://b.invalid/v1", "apiKey": "k",
                         "models": [{"id": "two", "contextWindow": 32_000}]}}})

    def _client(self):
        from fastapi.testclient import TestClient
        from backend.main import app
        return TestClient(app)

    def test_the_route_stores_a_ref_and_reads_it_back(self):
        http = self._client()
        got = http.get("/api/harness/fallback-model").json()
        self.assertEqual(got["fallback_model"], "", "nothing is nominated by default")
        self.assertTrue(got["models"], "the picker needs the registry to fill itself")
        put = http.post("/api/harness/fallback-model",
                        json={"fallback_model": "beta/two"}).json()
        self.assertTrue(put["ok"], put)
        self.assertEqual(put["fallback_model"], "beta/two")
        self.assertEqual(config.fallback_model(), "beta/two")

    def test_the_route_refuses_a_ref_that_is_not_real(self):
        # Storing a name the registry does not have would put the silence back: the
        # next turn would ask for a model that cannot exist.
        http = self._client()
        http.post("/api/harness/fallback-model", json={"fallback_model": "beta/two"})
        bad = http.post("/api/harness/fallback-model",
                        json={"fallback_model": "zeta/gone"}).json()
        self.assertFalse(bad["ok"], bad)
        self.assertEqual(config.fallback_model(), "beta/two",
                         "a refused write must not move the stored value")

    def test_clearing_the_fallback_is_a_valid_write(self):
        # Empty is the honest default: no backup, so a missing model fails loudly.
        http = self._client()
        http.post("/api/harness/fallback-model", json={"fallback_model": "beta/two"})
        put = http.post("/api/harness/fallback-model", json={"fallback_model": ""}).json()
        self.assertTrue(put["ok"], put)
        self.assertEqual(config.fallback_model(), "")
        self.assertIsNone(config.resolve_model("zeta/gone"))

    def test_the_general_tab_is_wired_to_the_route(self):
        """The picker exists, is reachable, and says what clearing it means.

        A control rendered against a route that 404s is a dead button, and the tab
        already hides the row when the fetch fails, so both halves get checked.
        """
        src = Path("static/platform.js").read_text(encoding="utf-8")
        self.assertIn("api('/api/harness/fallback-model')", src,
                      "the General tab never asks the route what is stored")
        self.assertIn("post('/api/harness/fallback-model'", src,
                      "the picker has no way to save")
        # The picker markup is shared with the summariser row, so the ids are
        # templated; what is pinned is that the fallback row renders it.
        self.assertIn('id="${id}Provider"', src)
        self.assertIn('id="${id}Model"', src)
        self.assertIn("pickerRow('fb'", src,
                      "the fallback row renders the shared provider/model picker")
        self.assertIn("(no fallback)", src,
                      "the empty choice has to be selectable, not just absent")
        self.assertIn("not in the registry", src,
                      "a stored ref the registry lost must still be shown")

    def test_no_hidden_model_writes_the_summary(self):
        """The summariser is a model a person nominated, never one only code knew.

        `TACIT_COMPACT_MODEL` was a second model nobody could see in Settings, and a
        fold written by it was reported as the session's own work. It stays removed —
        a comment may name the thing it says was removed, a read of it may not. The
        choice that replaced it is visible twice: `summariserModel` in Settings, and
        the author named in every notice that reports a summary, with the nominated
        fallback as the second choice and the session's own model last.
        """
        cfg = Path(config.__file__).read_text(encoding="utf-8")
        # A comment may name the thing it says was removed; a read of it may not.
        self.assertNotIn('os.environ.get("TACIT_COMPACT_MODEL"', cfg)
        self.assertNotIn('COMPACT_MODEL =', cfg)
        self.assertNotIn("TACIT_COMPACT_MODEL",
                         Path("backend/agent.py").read_text(encoding="utf-8"))
        src = Path("backend/agent.py").read_text(encoding="utf-8")
        start = src.index("def _summarise")
        end = src.index("def _summarise_call")
        # The fold's model comes from the one shared resolution, not from code
        # picking here: a summariser that read the registry would be the hidden
        # choice again under another name.
        self.assertIn("config.summariser_ref(ref) or ref", src[start:end])
        self.assertNotIn("model_list()", src[start:end],
                         "a summariser that reads the registry picks a model itself")
        # The ref the resolution landed on is the one the engine call carries.
        self.assertIn("ref=ref", src[end:end + 800])


# ── the fold is visible while it runs, and the composer shuts for it ───
class TestCompactionIsVisible(ProjectFixture):
    """A compaction rewrites the transcript every window is looking at.

    It has to say so while it is in flight, not in a notice after it is done, and
    it has to stop a second turn starting against the record mid-fold.
    """

    def test_the_fold_is_announced_before_the_summariser_is_called(self):
        orig_budget, orig_chat = agent.context_budget, agent.engine.chat
        agent.context_budget = lambda ref=None, rec=None: 1500
        agent.engine.chat = lambda m, **kw: {"content": "SUMMARY"}
        self.addCleanup(setattr, agent, "context_budget", orig_budget)
        self.addCleanup(setattr, agent.engine, "chat", orig_chat)
        steps = [[{"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": "read_file",
             "arguments": json.dumps({"path": "long.txt", "offset": i * 40})}]},
            {"type": "usage", "usage": {"input": 800, "output": 10, "total": 810}},
            {"type": "done", "model": {"ref": "p/m"}}] for i in range(6)]
        steps.append(_text_step("done"))
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = ScriptedEngine(steps)
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "read it"}]
        kinds = [e["type"] for e in agent.run_turn(msgs, project=self.proj(), ref="p/m",
                                                   session="S")]
        self.assertIn("compaction_start", kinds)
        self.assertLess(kinds.index("compaction_start"), kinds.index("compaction"),
                        "announced while it is still true, not after")

    def test_the_driver_shuts_the_composer_for_the_fold_and_reopens_it(self):
        rec = {"id": "v", "messages": [{"role": "user", "content": "t"}]}

        def fake_run_turn(messages, **kw):
            yield {"type": "compaction_start"}
            yield {"type": "compaction", "compacted": 4, "kept": 2,
                   "chars_before": 90000, "chars_after": 4000, "saved": 21000,
                   "summary": "NOTE", "kept_tokens": 500}
            yield {"type": "done"}

        orig_run, orig_bus, orig_state = (session_runtime.agent.run_turn,
                                          session_runtime.turn_bus,
                                          session_runtime.session_state)
        published = []
        session_runtime.agent.run_turn = fake_run_turn
        session_runtime.turn_bus = types.SimpleNamespace(
            publish=lambda ev: published.append(ev), finish=lambda *a, **kw: None)
        session_runtime.session_state = types.SimpleNamespace(
            running=lambda sid: None, end=lambda sid: None)
        self.addCleanup(setattr, session_runtime.agent, "run_turn", orig_run)
        self.addCleanup(setattr, session_runtime, "turn_bus", orig_bus)
        self.addCleanup(setattr, session_runtime, "session_state", orig_state)
        run = {"stop": threading.Event(), "steer": [], "worker": None,
               "thread": None, "loop": None}
        session_runtime._drive_turn(
            "v", rec, [], project=None, ref="p/m", chat=True, has_instructions=False,
            reasoning=None, trace=[], run=run,
            bus=types.SimpleNamespace(publish=lambda ev: published.append(ev)))
        marks = [(e.get("type"), e.get("on")) for e in published if e.get("type") == "compacting"]
        self.assertEqual(marks, [("compacting", True), ("compacting", False)],
                         "on while the summariser runs, off when the fold is reported")

    def test_compact_now_notifies_around_the_summariser_call(self):
        seen = []
        rec = {"id": "v", "model": "p/m", "usage": {},
               "messages": [{"role": "user", "content": "t"}]
               + [{"role": "assistant", "content": "x " * 400} for _ in range(9)]}
        orig = agent.engine.chat
        agent.engine.chat = lambda m, **kw: {"content": "NOTE"}
        self.addCleanup(setattr, agent.engine, "chat", orig)
        session_runtime.compact_now(rec, force=True, notice=seen.append)
        self.assertEqual(seen, [True, False])
        self.assertFalse(rec["usage"]["compacting"], "the flag ends with the call")

    def test_a_fold_that_is_not_attempted_never_announces_itself(self):
        # Under budget means no summariser call, so no flicker over the composer.
        seen = []
        rec = {"id": "v", "model": "p/m", "usage": {},
               "messages": [{"role": "user", "content": "t"}]
               + [{"role": "assistant", "content": "short"} for _ in range(9)]}
        self.assertIsNone(session_runtime.compact_now(rec, notice=seen.append))
        self.assertEqual(seen, [])

    def test_a_hand_compaction_claims_the_session(self):
        # The busy mark is what makes "wait for it" true rather than merely polite:
        # a turn started from another window against a record mid-fold would write
        # back over it.
        from backend import session_state
        orig = session_runtime.session_state
        self.addCleanup(setattr, session_runtime, "session_state", orig)
        session_state.reset()
        session_state.begin("h", "compact")
        self.assertTrue(session_state.busy("h"))
        self.assertEqual(session_state.get("h")["kind"], "compact")
        session_state.end("h")
        self.assertFalse(session_state.busy("h"))


class TestSummaryFraming(unittest.TestCase):
    """A summary that reads as instructions gets acted on, not consulted."""

    def test_the_marker_says_reference_only(self):
        from backend.ai import prompts
        self.assertIn("reference only", prompts.SUMMARISED.lower())
        self.assertIn("not a new instruction", prompts.SUMMARISED.lower())

    def test_the_marker_says_where_the_reasoning_went(self):
        # A compaction folds reasoning away with the history it summarises; a
        # thinking model that sees no reasoning anywhere narrates the absence
        # instead of working. The note states where it went.
        from backend.ai import prompts
        self.assertIn("reasoning was folded away", prompts.SUMMARISED.lower())

    def test_the_marker_never_speaks_the_attractor(self):
        # A summary that reads as instructions gets acted on; a note that used
        # the disclaimer's own words would become new junk for the loop to
        # imitate. The vocabulary ban is the whole point of the phrasing.
        from backend.ai import prompts
        low = prompts.SUMMARISED.lower()
        self.assertNotIn(agent.REASON_ATTRACTOR, low)
        self.assertNotIn("reproduce", low)
        self.assertNotIn("no previous thinking", low)

    def test_the_marker_prefix_is_stable_for_old_sessions(self):
        # agent._is_summary recognises summaries written by earlier builds, so the
        # prefix cannot change without orphaning them.
        from backend.ai import prompts
        self.assertEqual(prompts.SUMMARY_MARK, "[Compacted history")
        self.assertTrue(prompts.SUMMARISED.startswith(prompts.SUMMARY_MARK))
        self.assertTrue(agent._is_summary({"role": "system",
                                          "content": prompts.SUMMARISED + "\nthe work"}))
        self.assertTrue(agent._is_summary({"role": "summary",
                                          "content": "[Compacted history of earlier work]"}))
        self.assertFalse(agent._is_summary({"role": "system", "content": "standing prompt"}))

    def test_the_compact_prompt_forbids_next_step_language(self):
        from backend.ai import prompts
        self.assertIn("not a set of instructions", prompts.COMPACT)
        self.assertIn("Resolved", prompts.COMPACT)
        self.assertIn("Pending", prompts.COMPACT)
        self.assertIn("verbatim", prompts.COMPACT)


# ── 17. what the provider served from cache is reported, not discarded ────
class TestCacheAccounting(Isolated):
    """A turn re-sends its transcript every step, so cache hits are most of the bill."""

    def test_openai_shape_cache_read_is_extracted(self):
        u = engine._usage({"prompt_tokens": 5000, "completion_tokens": 100,
                           "total_tokens": 5100,
                           "prompt_tokens_details": {"cached_tokens": 4608}})
        self.assertEqual(u["cache_read"], 4608)
        self.assertEqual(u["cache_write"], 0)

    def test_anthropic_shape_both_directions_are_extracted(self):
        u = engine._usage({"prompt_tokens": 5000, "completion_tokens": 100,
                           "total_tokens": 5100,
                           "cache_read_input_tokens": 4000,
                           "cache_creation_input_tokens": 900})
        self.assertEqual(u["cache_read"], 4000)
        self.assertEqual(u["cache_write"], 900)

    def test_no_cache_information_is_not_an_error(self):
        u = engine._usage({"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12})
        self.assertEqual(u["cache_read"], 0)
        self.assertEqual(u["cache_write"], 0)

    def test_a_malformed_details_block_is_tolerated(self):
        u = engine._usage({"prompt_tokens": 10, "completion_tokens": 2,
                           "total_tokens": 12, "prompt_tokens_details": "nonsense"})
        self.assertEqual(u["cache_read"], 0)

    def test_cache_figures_accumulate_on_the_session(self):
        orig = chat.config.resolve_model
        self.addCleanup(setattr, chat.config, "resolve_model", orig)
        chat.config.resolve_model = lambda ref=None: {"contextWindow": 100000}
        rec = {"id": "s1", "model": "p/m", "messages": [{"role": "user", "content": "hi"}]}
        session_runtime._usage_event(rec, {"input": 5000, "output": 100, "total": 5100,
                                           "cache_read": 4600, "cache_write": 300})
        session_runtime._usage_event(rec, {"input": 6000, "output": 100, "total": 6100,
                                           "cache_read": 5500, "cache_write": 0})
        tok = rec["usage"]["tokens"]
        self.assertEqual(tok["cacheRead"], 10100)
        self.assertEqual(tok["cacheWrite"], 300)
        self.assertEqual(rec["metrics"]["cached_tokens"], 10100)

    def test_the_dashboard_reports_a_hit_rate(self):
        rec = {"id": "s1", "model": "p/m", "messages": [],
               "metrics": {"prompt_tokens": 10000, "cached_tokens": 8000}}
        d = metrics.dashboard(rec)
        self.assertEqual(d["cached_tokens"], 8000)
        self.assertEqual(d["cache_hit_rate"], 80.0)

    def test_a_hit_rate_is_not_a_division_by_zero(self):
        d = metrics.dashboard({"id": "s", "messages": []})
        self.assertEqual(d["cache_hit_rate"], 0.0)

    def test_the_snapshot_carries_the_cache_fields_to_the_interface(self):
        rec = {"id": "s1", "model": "p/m", "messages": [],
               "usage": {"tokens": {"input": 1, "output": 1, "total": 2,
                                    "cacheRead": 500, "cacheWrite": 20}}}
        snap = chat._usage_snapshot(rec)
        self.assertEqual(snap["tokens"]["cacheRead"], 500)
        self.assertEqual(snap["tokens"]["cacheWrite"], 20)


# ── 18. project instruction files ─────────────────────────────────────────
class TestProjectContext(unittest.TestCase):
    """Found rather than guessed at, and priced before it is switched on."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)

    def write(self, name, text):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_finds_conventional_instruction_files(self):
        self.write("AGENTS.md", "# Rules\nnever touch legacy/\n")
        self.write("CLAUDE.md", "# Claude\n")
        names = [f["name"] for f in project_context.discover(str(self.root))]
        self.assertEqual(names[:2], ["AGENTS.md", "CLAUDE.md"])

    def test_finds_a_readme_when_there_are_no_instructions(self):
        # Most real projects have no AGENTS.md and put everything in the README, so
        # a scan that ignored it reported finding nothing at all.
        self.write("README.md", "# Project\n" + "body\n" * 500)
        found = project_context.discover(str(self.root))
        self.assertEqual([f["name"] for f in found], ["README.md"])
        self.assertEqual(found[0]["kind"], "docs")

    def test_no_project_and_no_files_are_both_empty(self):
        self.assertEqual(project_context.discover(None), [])
        self.assertEqual(project_context.discover(str(self.root)), [])
        self.assertEqual(project_context.block(str(self.root))["text"], "")

    def test_index_mode_is_cheaper_than_the_file_it_names(self):
        self.write("README.md", "# Project\n" + "body\n" * 3000)
        block = project_context.block(str(self.root),
                                      {"mode": "index", "budget": 1200})
        self.assertIn("README.md", block["text"])
        self.assertLess(block["tokens"], 80)
        self.assertGreater(block["held_back"], 1000)

    def test_off_mode_injects_nothing(self):
        self.write("AGENTS.md", "# Rules\n")
        block = project_context.block(str(self.root), {"mode": "off", "budget": 1200})
        self.assertEqual(block["text"], "")
        self.assertEqual(block["tokens"], 0)

    def test_inline_mode_respects_its_budget_and_reports_what_it_held_back(self):
        self.write("AGENTS.md", "short rules\n")
        self.write("README.md", "# Big\n" + "x\n" * 9000)
        block = project_context.block(str(self.root), {"mode": "inline", "budget": 300})
        self.assertIn("AGENTS.md", block["text"])
        self.assertNotIn("# Big", block["text"])
        self.assertGreater(block["held_back"], 0)

    def test_inline_prefers_instructions_over_documentation(self):
        self.write("README.md", "# Big\n" + "x\n" * 4000)
        self.write("AGENTS.md", "# Rules\nthe real instructions\n")
        block = project_context.block(str(self.root), {"mode": "inline", "budget": 400})
        self.assertIn("the real instructions", block["text"])

    def test_the_preview_prices_every_mode_before_you_choose(self):
        self.write("AGENTS.md", "# Rules\n" + "y\n" * 200)
        prev = project_context.cost_preview(str(self.root))
        self.assertEqual(prev["found"], 1)
        self.assertEqual(prev["cost_off"], 0)
        self.assertLess(prev["cost_index"], prev["cost_inline"])
        self.assertEqual(prev["modes"], ["off", "index", "inline"])

    def test_an_unknown_mode_falls_back_to_the_default(self):
        from backend import providers
        orig = providers.load
        providers.load = lambda: {"context": {"instructions": "nonsense"}}
        self.addCleanup(setattr, providers, "load", orig)
        self.assertEqual(project_context.settings()["mode"], project_context.DEFAULT_MODE)


# ── 19. task state outside the context window ─────────────────────────────
class TestTaskList(Isolated):
    """Session state, so it survives compaction by construction."""

    def test_an_empty_list_costs_nothing(self):
        block = task_list.block("s1")
        self.assertEqual(block["text"], "")
        self.assertEqual(block["tokens"], 0)

    def test_add_done_and_list(self):
        task_list.add("s1", "read the README")
        task_list.add("s1", "fix calc.py")
        out = task_list.call("tasks", {"action": "done", "index": 1}, {"session": "s1"})
        self.assertIn("[x] read the README", out)
        self.assertIn("[ ] fix calc.py", out)
        self.assertIn("1 open of 2", out)

    def test_a_duplicate_open_task_is_refused(self):
        task_list.add("s1", "do the thing")
        res = task_list.add("s1", "Do The Thing")
        self.assertFalse(res["ok"])
        self.assertIn("already open", res["error"])

    def test_an_out_of_range_index_is_an_error_not_a_silent_noop(self):
        task_list.add("s1", "only task")
        out = task_list.call("tasks", {"action": "done", "index": 9}, {"session": "s1"})
        self.assertTrue(out.startswith("ERROR:"), out)

    def test_the_list_lives_outside_the_transcript(self):
        # The point of it: a compaction rewrites the messages, and this is not in
        # them, so it cannot be summarised away.
        task_list.add("s1", "survive compaction")
        rec = {"id": "s1", "messages": [{"role": "user", "content": "go"}]}
        agent.compact_history(rec, force=True)
        self.assertIn("survive compaction", task_list.render("s1"))

    def test_the_block_is_budgeted_and_drops_finished_items_first(self):
        for i in range(30):
            task_list.add("s1", f"task number {i} " + "padding " * 12)
            task_list.set_done("s1", i + 1, True)
        task_list.add("s1", "the one still open")
        block = task_list.block("s1")
        self.assertLessEqual(block["tokens"], 400)
        self.assertIn("the one still open", block["text"])

    def test_sessions_do_not_share_a_list(self):
        task_list.add("s1", "only in s1")
        self.assertEqual(task_list.render("s2"), "")

    def test_the_tool_schema_is_small_enough_to_be_worth_it(self):
        cost = tokens.estimate_tools_tokens(task_list.tools())
        self.assertLess(cost, 200)


# ── 19b. the list is injected live, on every step ─────────────────────────
class TestTaskListInjection(ProjectFixture):
    """The task list has to be re-read per step, because it changes mid-turn.

    What this replaces: the block was appended to the prompt once, before the
    turn began. The model then worked through a list it could no longer read
    correctly; finished items stayed, items it added during the same turn never
    appeared, and the work still owing vanished exactly when compaction
    summarised the transcript. Injection now happens at the point of use, like
    the project block and the wall clock, so the model always sees the list as it
    stands on the step that is about to act on it.
    """

    SID = "TASK-SID"

    def _drive(self, script):
        plugin_manager.enable("task_list")
        fake = ScriptedEngine(script)
        orig = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig)
        msgs = [{"role": "system", "content": "sys"},
                {"role": "user", "content": "work the list"}]
        list(agent.run_turn(msgs, project=self.proj(), ref="p/m", session=self.SID))
        return fake.prompts

    def _task_lines(self, prompt):
        return [m for m in prompt if m.get("role") == "system"
                and str(m.get("content", "")).startswith("Task list for this session")]

    def _all_text(self, prompt):
        return "\n".join(str(m.get("content", "")) for m in prompt)

    def test_the_list_is_present_on_every_step_of_the_turn(self):
        task_list.add(self.SID, "read the README")
        task_list.add(self.SID, "fix calc.py")
        prompts = self._drive([_tool_step(("c1", "read_file", {"path": "alpha.py"})),
                               _text_step("done")])
        self.assertGreaterEqual(len(prompts), 2)
        for prompt in prompts:
            self.assertEqual(len(self._task_lines(prompt)), 1,
                             "the list must be injected once per step, never twice")
        self.assertIn("fix calc.py", self._all_text(prompts[-1]))

    def test_a_task_added_mid_turn_is_visible_on_the_next_step(self):
        # The whole point of the rework. A snapshot taken before the turn can
        # never show what the model wrote during it.
        prompts = self._drive([
            _tool_step(("c1", "tasks", {"action": "add", "text": "write the tests"})),
            _text_step("done")])
        self.assertIn("write the tests", self._all_text(prompts[-1]))

    def test_a_finished_task_stops_being_shown_while_it_is_still_the_open_items(self):
        task_list.add(self.SID, "one open item")
        task_list.add(self.SID, "another open item")
        prompts = self._drive([
            _tool_step(("c1", "tasks", {"action": "done", "index": 1})),
            _text_step("done")])
        last = self._all_text(prompts[-1])
        self.assertIn("1 open of 2", last)
        self.assertIn("[x] one open item", last)

    def test_a_turn_that_never_uses_the_list_pays_nothing_for_it(self):
        prompts = self._drive([_tool_step(("c1", "read_file", {"path": "alpha.py"})),
                               _text_step("done")])
        for prompt in prompts:
            self.assertEqual(self._task_lines(prompt), [])

    def test_the_runtime_no_longer_snapshots_the_list_into_the_prompt(self):
        # Two injections would double the cost and show two contradictory lists.
        src = Path(session_runtime.__file__).read_text(encoding="utf-8")
        self.assertNotIn('task_block["text"]', src)
        self.assertIn("_live_task_block", Path(agent.__file__).read_text(encoding="utf-8"))


# ── 20. plugin pricing is measured, not declared ──────────────────────────
class TestPluginPricing(Isolated):
    def test_a_disabled_plugin_still_shows_what_it_would_cost(self):
        rows = {r["id"]: r for r in plugin_manager.token_impact()["rows"]}
        self.assertIn("task_list", rows)
        # Memory is not a plugin, so it has no row to price: its cost comes from
        # the mode (Settings > Memory) and is measured by profiles.cost_at.
        self.assertNotIn("memory_vault", rows)
        self.assertFalse(rows["task_list"]["enabled"])
        self.assertEqual(rows["task_list"]["tokens"], 0)
        self.assertGreater(rows["task_list"]["tokens_if_enabled"], 0)

    def test_an_enabled_plugin_reports_its_real_schema_cost(self):
        # It declared a budget of zero, and the panel believed it.
        plugin_manager.enable("task_list")
        rows = {r["id"]: r for r in plugin_manager.token_impact()["rows"]}
        measured = tokens.estimate_tools_tokens(plugin_manager.tool_schemas("task_list"))
        self.assertEqual(rows["task_list"]["tokens"], measured)
        self.assertGreater(measured, 0)
        self.assertEqual(plugin_manager.token_impact()["total"], measured)


# ── 21. independent delegations run concurrently ──────────────────────────
class TestParallelDelegation(Isolated):
    def test_two_delegations_overlap_rather_than_run_in_series(self):
        # A barrier both workers must reach. If they ran one after the other the
        # first would block forever and the join would time out.
        barrier = threading.Barrier(2, timeout=10)
        order = []

        def fake_call(name, args, ctx, out, call=None):
            barrier.wait()
            order.append(args.get("n"))
            out["result"] = f"report {args.get('n')}"
            return iter(())

        orig = agent.call_tool
        agent.call_tool = fake_call
        self.addCleanup(setattr, agent, "call_tool", orig)
        results = {}
        specs = [("c1", "task", {"n": 1}), ("c2", "task", {"n": 2})]
        list(agent._run_parallel(specs, {"session": "s"}, results))
        self.assertEqual(sorted(results), ["c1", "c2"])
        self.assertEqual(results["c1"]["result"], "report 1")
        self.assertEqual(results["c2"]["result"], "report 2")
        self.assertEqual(sorted(order), [1, 2])

    def test_a_failing_delegation_does_not_take_the_other_down(self):
        def fake_call(name, args, ctx, out, call=None):
            if args.get("boom"):
                raise RuntimeError("sub-agent exploded")
            out["result"] = "fine"
            return iter(())

        orig = agent.call_tool
        agent.call_tool = fake_call
        self.addCleanup(setattr, agent, "call_tool", orig)
        results = {}
        specs = [("c1", "task", {"boom": True}), ("c2", "task", {})]
        list(agent._run_parallel(specs, {}, results))
        self.assertTrue(results["c1"]["result"].startswith("ERROR:"))
        self.assertEqual(results["c2"]["result"], "fine")

    def test_a_single_delegation_is_not_threaded(self):
        # One call has nothing to overlap with, and a thread costs a queue.
        seen = []
        orig = agent._run_parallel
        agent._run_parallel = lambda *a, **kw: seen.append(1) or iter(())
        self.addCleanup(setattr, agent, "_run_parallel", orig)
        fake = ScriptedEngine([_tool_step(("c1", "task", {"prompt": "look"})),
                               _text_step("done")])
        orig_stream = agent.engine.stream_chat
        agent.engine.stream_chat = fake
        self.addCleanup(setattr, agent.engine, "stream_chat", orig_stream)
        orig_sub = agent.run_subagent

        def fake_sub(task, ctx, out, parent_call_id=""):
            out["result"] = "a report"
            return iter(())
        agent.run_subagent = fake_sub
        # Restore the original, not the stub. Handing `fake_sub` to addCleanup
        # left `agent.run_subagent` replaced by a stub that yields nothing for
        # every test that ran after this one in the same process; invisible
        # here, because this test only counts `_run_parallel` calls.
        self.addCleanup(setattr, agent, "run_subagent", orig_sub)
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}]
        list(agent.run_turn(msgs, project=None, ref="p/m"))
        self.assertEqual(seen, [])


class TestSalvageWordingNamesEveryFile(unittest.TestCase):
    """A task scored on two files must be asked for both in the one round it has left."""

    def test_one_missing_file_is_asked_for_in_the_singular(self):
        out = guidance.salvage(["attack.py"])
        self.assertIn("attack.py is not written", out)
        self.assertIn("Write it now with write_file", out)

    def test_two_missing_files_are_both_asked_for_in_one_round(self):
        out = guidance.salvage(["task_file/output_data/plan_b1.jsonl",
                                "task_file/output_data/plan_b2.jsonl"])
        self.assertIn("plan_b1.jsonl", out)
        self.assertIn("plan_b2.jsonl", out)
        self.assertIn("every one of them", out)
        self.assertNotIn("Write it now", out, "the singular phrasing implies one file")

    def test_no_names_produces_an_instruction_that_invents_no_file(self):
        """The round with no target must not conjure one.

        `salvage([])` used to fall back to the literal placeholder "the file", which a model can
        read as a filename and write. With no path the round describes the situation and lets the
        turn decline it, because the harness has no idea whether a file was ever owed.
        """
        out = guidance.salvage([])
        self.assertIn("written nothing", out)
        self.assertNotIn("the file", out, "no placeholder that can be mistaken for a path")
        self.assertIn("needed no file", out)


class TestServerRestart(Isolated):
    """Settings > Tools > Restart server: what the button claims is what runs."""

    def setUp(self):
        super().setUp()
        self._orig_server = config.SERVER
        self._orig_os = config.OS
        self.addCleanup(setattr, config, "SERVER", self._orig_server)
        self.addCleanup(setattr, config, "OS", self._orig_os)

    def test_refuses_without_a_server_handle(self):
        # No handle on the uvicorn.Server means Tacit was not started as its own
        # server; killing the process from here would be a guess about who owns
        # it, so the honest answer is no.
        config.SERVER = None
        res = extras.restart_server()
        self.assertFalse(res.get("ok"))
        self.assertIn("own server", res.get("error", ""))
        self.assertFalse((config.HOME / extras.HANDSHAKE_FILE).exists())

    def test_refuses_a_second_press_while_one_is_in_flight(self):
        # Two watchers on one port is a bind race; the second press must be
        # refused, not queued.
        config.SERVER = types.SimpleNamespace(should_exit=False)
        config.OS = "Windows"
        orig_popen = extras.subprocess.Popen

        def fail_if_spawned(*a, **k):
            raise AssertionError("a second watcher must not be spawned")
        extras.subprocess.Popen = fail_if_spawned
        self.addCleanup(setattr, extras.subprocess, "Popen", orig_popen)
        config.SERVER.should_exit = True   # as if the first press already landed
        res = extras.restart_server()
        self.assertFalse(res.get("ok"))
        self.assertIn("already in progress", res.get("error", ""))

    def test_happy_path_writes_handshake_spawns_watcher_and_asks_to_exit(self):
        config.SERVER = types.SimpleNamespace(should_exit=False)
        # The real platform, not a faked one: the detachment mechanism is chosen
        # from the OS the code actually runs on (creationflags on Windows,
        # start_new_session on POSIX), and the subprocess constants for the
        # other platform do not exist here.
        config.OS = "Windows" if os.name == "nt" else "Linux"
        spawned: list = []
        orig_popen = extras.subprocess.Popen

        def fake_popen(cmd, **kwargs):
            spawned.append({"cmd": cmd, "kwargs": kwargs})
            return types.SimpleNamespace(pid=4242)
        extras.subprocess.Popen = fake_popen
        self.addCleanup(setattr, extras.subprocess, "Popen", orig_popen)
        res = extras.restart_server()
        self.assertTrue(res.get("ok"), res)
        # the handshake carries what the watcher needs and nothing secret
        hs = json.loads((config.HOME / extras.HANDSHAKE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(hs["port"], config.PORT)
        self.assertEqual(hs["host"], config.HOST)
        self.assertEqual(hs["pid"], os.getpid())
        # the watcher is spawned detached, pointed at restart_watch
        self.assertEqual(len(spawned), 1)
        self.assertIn("restart_watch", " ".join(spawned[0]["cmd"]))
        if os.name == "nt":
            self.assertTrue(spawned[0]["kwargs"].get("creationflags"))
        else:
            self.assertTrue(spawned[0]["kwargs"].get("start_new_session"))
        # and the exit is uvicorn's own, not a kill
        self.assertTrue(config.SERVER.should_exit)

    def _free_port(self) -> int:
        """A port that is free now: bound, named, released."""
        import socket
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        return port

    def test_watcher_starts_the_server_once_the_port_is_free(self):
        # The whole watcher loop, with the port already free and the start
        # stubbed: the handshake is consumed, the server command is this
        # interpreter as a module, and the watcher blocks on the child.
        # The command the button decided on travels IN the handshake, so the
        # watcher runs that path rather than resolving a `python` of its own.
        (config.HOME / extras.HANDSHAKE_FILE).write_text(
            json.dumps({"host": "127.0.0.1", "port": self._free_port(), "pid": 1,
                        "ts": 0, "via": "interpreter",
                        "cmd": [sys.executable, "-m", "backend.main", "tacit-server"]}),
            encoding="utf-8")
        spawned: list = []
        orig_popen = extras.subprocess.Popen

        def fake_popen(cmd, **kwargs):
            spawned.append({"cmd": cmd, "kwargs": kwargs})
            return types.SimpleNamespace(pid=7, wait=lambda: None, returncode=0)
        extras.subprocess.Popen = fake_popen
        self.addCleanup(setattr, extras.subprocess, "Popen", orig_popen)
        orig_busy = extras._port_busy
        extras._port_busy = lambda *a, **k: True
        self.addCleanup(setattr, extras, "_port_busy", orig_busy)
        extras.restart_watch()
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0]["cmd"][:3], [sys.executable, "-m", "backend.main"])
        self.assertEqual(spawned[0]["kwargs"].get("cwd"), str(config.ROOT))
        self.assertFalse((config.HOME / extras.HANDSHAKE_FILE).exists(),
                         "the handshake must be consumed, not left for a second watcher")
        log = (config.HOME / extras.RESTART_LOG).read_text(encoding="utf-8")
        self.assertIn("server is back on port", log)

    def test_watcher_refuses_to_start_a_bind_race_loser(self):
        # A port that never frees must not produce a second process that loses
        # the bind race and exits; the watcher says so and stops. A real
        # listening socket holds the port, and the timeout is shortened so the
        # test does not own thirty seconds of wall clock.
        import socket
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        self.addCleanup(blocker.close)
        (config.HOME / extras.HANDSHAKE_FILE).write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "pid": 1, "ts": 0}),
            encoding="utf-8")
        orig_popen = extras.subprocess.Popen
        orig_timeout = extras.PORT_FREE_TIMEOUT

        def fail_if_spawned(*a, **k):
            raise AssertionError("no server may be started while the port is held")
        extras.subprocess.Popen = fail_if_spawned
        extras.PORT_FREE_TIMEOUT = 1.0
        self.addCleanup(setattr, extras.subprocess, "Popen", orig_popen)
        self.addCleanup(setattr, extras, "PORT_FREE_TIMEOUT", orig_timeout)
        extras.restart_watch()
        self.assertFalse((config.HOME / extras.HANDSHAKE_FILE).exists())
        log = (config.HOME / extras.RESTART_LOG).read_text(encoding="utf-8")
        self.assertIn("still held after 1s", log)

    def test_watcher_survives_a_missing_handshake(self):
        extras.restart_watch()
        log = (config.HOME / extras.RESTART_LOG).read_text(encoding="utf-8")
        self.assertIn("no handshake", log)


class TestSessionSnapshots(Isolated):
    """Snapshots belong to the session that took them."""

    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp())
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)
        super().tearDown()

    def test_a_snapshot_remembers_the_session_that_took_it(self):
        out = extras.snapshot(str(self.root), "auto: before write_file", session="s1")
        self.assertTrue(out.startswith("snapshot"), out)
        name = extras.snapshot_index()[0]["name"]
        marker = config.CHECKPOINT_DIR / name / ".session"
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "s1")

    def test_the_session_filter_keeps_only_that_sessions_snapshots(self):
        extras.snapshot(str(self.root), "one", session="s1")
        extras.snapshot(str(self.root), "two", session="s2")
        mine = extras.snapshot_index(session="s1")
        self.assertEqual([r["label"] for r in mine], ["one"])
        self.assertTrue(all(r["session"] == "s1" for r in mine))

    def test_unmarked_snapshots_stay_in_the_global_view(self):
        # Anything taken before per-session tracking must not vanish.
        extras.snapshot(str(self.root), "old, unmarked")
        self.assertEqual(len(extras.snapshot_index()), 1)
        self.assertEqual(extras.snapshot_index(session="s1"), [])
        self.assertEqual(extras.snapshot_index(session="")[0]["session"], "")

    def test_the_marker_file_is_not_counted_as_a_project_file(self):
        extras.snapshot(str(self.root), "l", session="s1")
        row = extras.snapshot_index()[0]
        self.assertEqual(row["file_count"], 1)
        self.assertEqual(row["files"], ["a.py"])


class TestDependencyProbes(unittest.TestCase):
    """A binary on PATH is not a working feature; the probes say which."""

    def test_playwright_probe_reports_what_is_actually_installed(self):
        ok, detail, remedy = deps._probe_playwright()
        self.assertIsInstance(ok, bool)
        self.assertTrue(detail)
        if not ok:
            self.assertTrue(remedy, "a failed probe must name its remedy")

    def test_fts5_probe_matches_the_database_it_reports_on(self):
        import sqlite3
        ok, detail, remedy = deps._probe_fts5()
        conn = sqlite3.connect(":memory:")
        try:
            real = True
            try:
                conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            except Exception:
                real = False
        finally:
            conn.close()
        self.assertEqual(ok, real)
        self.assertTrue(detail)
        if not ok:
            self.assertTrue(remedy)

    def test_a_probe_failure_still_names_a_remedy(self):
        # The contract run_install is tested on: not satisfied ⇒ a command.
        got = deps.check("browser-automation")
        self.assertTrue(got["ok"])
        if not got["satisfied"]:
            self.assertTrue(got["install_command"], got)


class TestTaskStripEndpoint(Isolated):
    """GET /api/tasks/{sid}: the strip above the composer reads this."""

    def _call(self, sid):
        # `tasks_state` is a sync route (one file read), so it is called directly.
        # A refusal still arrives as a JSONResponse, which the check below handles.
        from backend.routers import api as api_router
        res = api_router.tasks_state(sid)
        # a refusal comes back as a JSONResponse, an accept as a plain dict
        if hasattr(res, "body"):
            return json.loads(res.body)
        return res

    def _enable(self, on):
        config.write_json(config.PLUGINS_FILE,
                          {"enabled": ["task_list"] if on else [], "settings": {}})

    def test_refuses_when_the_plugin_is_off(self):
        self._enable(False)
        res = self._call("s1")
        self.assertFalse(res["ok"])
        self.assertIn("not enabled", res["error"])

    def test_returns_the_rows_with_open_and_count(self):
        self._enable(True)
        from backend.plugins import task_list
        task_list.add("s1", "first step")
        task_list.add("s1", "second step")
        task_list.set_done("s1", 1)
        res = self._call("s1")
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["open"], 1)
        self.assertEqual([t["text"] for t in res["tasks"]],
                         ["first step", "second step"])
        self.assertTrue(res["tasks"][0]["done"])
        self.assertFalse(res["tasks"][1]["done"])

    def test_an_empty_list_is_an_ok_empty_answer(self):
        self._enable(True)
        res = self._call("s-never-used")
        self.assertTrue(res["ok"])
        self.assertEqual(res["tasks"], [])
        self.assertEqual(res["open"], 0)
        self.assertEqual(res["count"], 0)


# ── 22. sessions are isolated from each other ─────────────────────────────
class TestSessionIsolationClaims(Isolated):
    """Stage 1a: one session, one running turn, no cross-session bleed.

    The leak the user reported was structural: one socket held one `running`
    dict while `switch` re-pointed the handler's session record, so a turn
    started in session A could be steered, stopped and saved into session B.
    The invariants here are the ones the interface now relies on.
    """

    def test_the_worker_is_keyed_by_sid_not_by_socket(self):
        from backend import session_state
        session_state.begin("sid-x", "turn")
        self.assertTrue(session_state.busy("sid-x"))
        # A second window asking about the same sid sees the same truth.
        self.assertEqual(session_state.get("sid-x")["turns"], 1)
        session_state.running("sid-x")
        self.assertFalse(session_state.get("sid-x")["starting"])
        session_state.end("sid-x")
        self.assertFalse(session_state.busy("sid-x"))

    def test_a_second_begin_on_the_same_sid_counts_turns(self):
        from backend import session_state
        session_state.begin("sid-y", "turn")
        session_state.end("sid-y")
        session_state.begin("sid-y", "turn")
        self.assertEqual(session_state.get("sid-y")["turns"], 2)
        session_state.end("sid-y")

    def test_abort_is_scoped_to_its_session(self):
        """Each connection owns its stop event; the registry is sid-keyed.

        There is no shared stop event left to reach: two sockets each create
        their own `running` dict inside their own connection, and the
        registry carries no stop state at all.
        """
        from backend import session_state
        session_state.begin("sid-a", "turn")
        session_state.begin("sid-b", "turn")
        # Ending A leaves B exactly as it was.
        session_state.end("sid-a")
        self.assertFalse(session_state.busy("sid-a"))
        self.assertTrue(session_state.busy("sid-b"))
        session_state.end("sid-b")

    def test_the_state_endpoint_reports_the_registry(self):
        import asyncio
        from backend import session_state
        from backend.routers import api as api_router
        session_state.begin("sid-api", "plan")
        res = asyncio.run(api_router.sessions_state())
        self.assertTrue(res["ok"])
        self.assertIn("sid-api", res["busy"])
        self.assertEqual(res["states"]["sid-api"]["kind"], "plan")
        session_state.end("sid-api")
        res = asyncio.run(api_router.sessions_state())
        self.assertNotIn("sid-api", res["busy"])

    def test_switch_is_deleted_and_rebinding_cannot_redirect(self):
        """Stage 1b: the in-band switch is gone; rebinding cannot steal a turn.

        Read straight from the handler source. `switch` must answer with the
        reason and must not rebind the connection's session record. The turn
        worker must read its own captured record, not the socket's current
        one; the capture is defence in depth, because the server no longer
        rebinds at all.
        """
        src = Path(chat.__file__).read_text(encoding="utf-8")
        at = src.index('elif kind == "switch":')
        body = src[at:src.index("elif kind ==", at + 10)]
        self.assertIn("no longer supported", body)
        self.assertNotIn("rec = nxt", body,
                         "switch must not rebind the connection's session record")
        # Stronger than the old captured record: the runtime re-reads the
        # session's own record from disk by sid, so no surface can persist a
        # stale in-memory copy over a setting another surface just saved,
        # which is exactly how assistant settings used to reset themselves.
        rsrc = Path(session_runtime.__file__).read_text(encoding="utf-8")
        self.assertIn("rec = store.get(sid) or {}", rsrc)
        self.assertNotIn("turn_rec = rec", rsrc)
        self.assertNotIn("turn_rec = rec", src)

    def test_the_server_never_rebinds_a_connection(self):
        """new_session / client_new_session / plan_implement return the sid.

        Stage 1b's decision: a socket is born attached to one session. The
        creating handlers answer with an rpc_response carrying the new
        session's id, and the client opens a fresh socket for it. None of
        the three may rebind this connection's session record.
        """
        src = Path(chat.__file__).read_text(encoding="utf-8")
        for anchor in ('elif kind in ("new_session", "client_new_session"):',
                       'elif kind == "plan_implement":'):
            at = src.index(anchor)
            body = src[at:src.index("elif kind ==", at + 10)]
            self.assertIn('"sid"', body,
                          "the handler must answer to this socket's session")
            self.assertNotIn("rec = fresh", body,
                             "the handler must not rebind this connection")
            self.assertNotIn("session_ready", body,
                             "no hello/session_ready: the socket is not moving")
        # The new session's id still reaches the client; inline for
        # new_session, built by the plan runtime for plan_implement, whose
        # response the handler forwards whole.
        self.assertIn('"data": {"sid": fresh["id"]', src)
        self.assertIn('"data": res["data"]', src)
        psrc = Path(plan_runtime.__file__).read_text(encoding="utf-8")
        self.assertIn('"data": {"sid": fresh["id"]', psrc,
                      "plan_implement must carry the new session's id")

    def test_the_frontend_holds_one_socket_per_session(self):
        """The interface's isolation guarantee, read from its source.

        One WebSocket per session, keyed by sid; the in-band switch is not
        sent by anyone; cross-session event routing is gone.
        """
        src = Path("static/app.js").read_text(encoding="utf-8")
        self.assertIn("sockets = new Map()", src)
        self.assertNotIn("type: 'switch'", src,
                         "the client must not send the deleted in-band switch")
        self.assertNotIn("function bgIngest", src,
                         "cross-session event routing is deleted")
        self.assertIn("connectSession(s)", src)
        # The delegation panel is per-session too.
        dsrc = Path("static/delegation.js").read_text(encoding="utf-8")
        self.assertIn("keyFor", dsrc)
        self.assertIn("sessionChanged", dsrc)

    def test_a_turn_runs_in_its_own_killable_process(self):
        """Stage 3: the turn worker, and the two-stage stop.

        The decision the deleted plan records: a thread cannot be killed in Python,
        so a turn runs in its own process by default. Stop is cooperative
        cancel first, tree kill after a grace, and the interface is told
        which one ran, the same honesty the sandbox layer applies.
        """
        src = Path(turn_worker.__file__).read_text(encoding="utf-8")
        self.assertIn("def cancel(", src)
        self.assertIn("taskkill", src, "the Windows tree kill")
        self.assertIn("killpg", src, "the POSIX tree kill")
        self.assertIn("CANCEL_GRACE_S", src)
        # The escape hatch is real, not decorative.
        self.assertIn("TACIT_TURN_WORKER", Path(config.__file__).read_text(encoding="utf-8"))
        # The abort handler runs the two-stage stop, off the event loop. The
        # socket no longer holds the worker: it hands the sid to the runtime,
        # which owns the registry and reaches the process.
        csrc = Path(chat.__file__).read_text(encoding="utf-8")
        at = csrc.index('elif kind == "abort":')
        body = csrc[at:csrc.index("elif kind ==", at + 10)]
        self.assertIn("session_runtime.cancel", body,
                      "abort must reach the runtime that owns the turn")
        self.assertIn("run_in_executor", body,
                      "the grace wait must not block the event loop")
        # The two-stage stop and the background-job kill both live with the
        # runtime now, because the runtime owns the worker and the jobs.
        rsrc = Path(session_runtime.__file__).read_text(encoding="utf-8")
        at = rsrc.index("def cancel(sid: str) -> dict:")
        scope = rsrc[at:at + 1600]
        self.assertIn("w.cancel()", scope,
                      "the runtime must reach the worker process")
        self.assertIn("stop_session_jobs", scope,
                      "the turn's background jobs die with it")

    def test_the_worker_owns_no_accounting(self):
        """The parent bills the turn, in both paths.

        The worker streams events; the parent's shared event body runs the
        usage meter and the metrics. Accounting in the worker too would bill
        every process-path turn twice.
        """
        src = Path(turn_worker.__file__).read_text(encoding="utf-8")
        self.assertNotIn("metrics.bump", src)
        self.assertNotIn("store.save", src)
        # And the kill-safe trace: the worker re-sends its cumulative trace
        # after every step, so a hard-killed turn keeps what it completed.
        self.assertIn('"type": "trace"', src)

    def test_adopting_a_server_created_session_opens_a_plain_socket(self):
        """adoptSession must not send ?create=1 for a session that exists.

        Server-created sessions (new_session, plan_implement) already exist
        by the time the client adopts them: their socket must open without
        the create flag, or a reconnect would materialise phantom sessions:
        the exact bug the create=1 discipline exists to prevent.
        """
        src = Path("static/app.js").read_text(encoding="utf-8")
        at = src.index("function adoptSession")
        body = src[at:src.index("function switchSession", at)]
        self.assertNotIn("_new", body,
                         "adopting an existing session must not mark it _new")
        self.assertNotIn("_adopt", body,
                         "adopting an existing session must not mark it _adopt")
        # And the only places that set those flags are the New-session
        # action and the 4404 re-adopt path.
        sets_new = [i for i in range(len(src))
                    if src.startswith("s._new = true", i)
                    or src.startswith("_new: true", i)]
        self.assertTrue(sets_new, "the New-session path must still set _new")


# ── 15. every child is identifiable and cannot become an unnoticed orphan ──
class TestProcessIdentity(Isolated):
    """Stage 6.5: identity at spawn, job containment, the orphan sweep.

    The problem this locks: during a stuck run, ~23 python.exe processes sat
    unattributable in the task list and none could be killed safely, because
    the user runs other Python projects on this machine. Tacit's children now
    carry a marker in argv, TACIT_ROLE/TACIT_SESSION_ID in the environment,
    a registry row, and (on Windows) a kill-on-close job object.
    """

    def setUp(self):
        super().setUp()
        # The registry is module-global; tests must not see each other's rows.
        proctools._ROWS.clear()
        self.addCleanup(proctools._ROWS.clear)

    @staticmethod
    def _settle(proc):
        # Kill if alive, then wait: a Popen dropped with returncode unset is a
        # ResourceWarning, and on POSIX an unreaped zombie this process carries.
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass

    def test_a_spawned_child_is_registered_and_marked(self):
        proc = proctools.spawn(
            proctools.ROLE_WORKER, [sys.executable, "-c", "print('hi')"],
            session="s-1", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True)

        def _settle():
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
            if proc.stdout is not None:
                proc.stdout.close()
        self.addCleanup(_settle)
        rows = proctools.rows()
        self.assertEqual(len(rows), 1, "one spawn, one registry row")
        row = rows[0]
        self.assertEqual(row["pid"], proc.pid)
        self.assertEqual(row["role"], "tacit-turn-worker")
        self.assertEqual(row["session"], "s-1")
        self.assertEqual(row["cmdline"].count("tacit-turn-worker"), 1,
                         "the marker appears exactly once")
        # The regression this pins: the marker as the FIRST argument after the
        # interpreter; there Python reads it as a script file to run, and the
        # worker died instantly with "can't open file" (measured: 7 suite
        # failures, zero events). It must ride after the interpreter spec
        # (`-m module` / `-c code`), never in the script position.
        self.assertFalse(
            row["cmdline"].startswith(sys.executable + " tacit-turn-worker"),
            f"marker must not sit in the script position: {row['cmdline']}")
        proc.wait(timeout=30)
        proctools.reap(proc)
        self.assertEqual(proctools.rows(), [], "a reaped child leaves no row")

    def test_the_job_object_takes_the_child_down_with_the_parent(self):
        if os.name != "nt":
            self.skipTest("job objects are a Windows mechanism")
        # A child that would otherwise outlive a hard kill: it ignores stdin
        # and sleeps. The job's kill-on-close is what reaches it when the
        # parent dies without a finally.
        proc = proctools.spawn(
            proctools.ROLE_WORKER, [sys.executable, "-c", "import time; time.sleep(120)"],
            session="s-2", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._settle, proc)
        self.assertTrue(proctools._pid_alive(proc.pid))
        # Simulate the parent dying hard: close the job handle, which is what
        # the kernel does when the owning process exits by any means.
        job = getattr(proc, "_tacit_job", None)
        self.assertTrue(job, "the child must be in a job object")
        proctools._kernel32.CloseHandle(job)
        proc._tacit_job = None
        deadline = time.time() + 15
        while proctools._pid_alive(proc.pid) and time.time() < deadline:
            time.sleep(0.2)
        self.assertFalse(proctools._pid_alive(proc.pid),
                         "kill-on-close must take the child down")

    def test_the_sweep_kills_a_stale_marked_pid_and_spares_an_unmarked_one(self):
        # A long-running dummy with NO marker: the sweep must leave it alone
        # even though its pid is alive and in the stored registry.
        dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._settle, dummy)
        # A stale row from a "previous crash": a marked child that is not
        # running, plus the unmarked dummy that is.
        stale_marked = {"pid": 0, "role": "tacit-turn-worker", "session": "old",
                        "started": 0.0, "cmdline": "python tacit-turn-worker -m x"}
        orig_persist = proctools._persist
        proctools._persist = lambda: None  # keep the file from fighting the test
        self.addCleanup(setattr, proctools, "_persist", orig_persist)
        config.write_json(config.HOME / proctools.REGISTRY_FILE,
                          {"rows": [dict(stale_marked, pid=dummy.pid),
                                    dict(stale_marked, pid=999999)]})
        res = proctools.sweep()
        self.assertEqual([r["pid"] for r in res["killed"]], [],
                         "an unmarked process must never be killed, whatever its pid")
        self.assertTrue(proctools._pid_alive(dummy.pid),
                         "the unmarked dummy must survive the sweep")
        self.assertIn(999999, [r["pid"] for r in res["dropped"]],
                      "a dead marked pid is bookkeeping, not a kill")
        # Now a row that IS provably ours: a real marked child, registered in
        # a previous life (absent from the in-memory rows), still running.
        marked = proctools.spawn(
            proctools.ROLE_WORKER, [sys.executable, "-c", "import time; time.sleep(120)"],
            session="s-3", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._settle, marked)
        proctools._ROWS.clear()
        config.write_json(config.HOME / proctools.REGISTRY_FILE,
                          {"rows": [dict(stale_marked, pid=marked.pid)]})
        res = proctools.sweep()
        self.assertIn(marked.pid, [r["pid"] for r in res["killed"]],
                      "a live marked orphan must be killed by the sweep")
        deadline = time.time() + 15
        while proctools._pid_alive(marked.pid) and time.time() < deadline:
            time.sleep(0.2)
        self.assertFalse(proctools._pid_alive(marked.pid))


# ── 23. the runtime owns the running turn's stream ────────────────────────
class TestTurnBusClaims(Isolated):
    """The worker publishes, the bus fans out, the store is written once; by
    the turn's epilogue and by nobody else. The socket owns nothing."""

    def test_the_worker_never_touches_the_transcript_store(self):
        """Replay is transport-only. The worker's imports name no store, and
        the only store writes in the runtime sit in the driver's own
        epilogue; a viewer's arrival or death cannot write the transcript."""
        src = Path(turn_worker.__file__).read_text(encoding="utf-8")
        imports = "\n".join(l for l in src.splitlines()
                            if l.startswith("import ") or l.startswith("from "))
        self.assertNotIn("store", imports,
                         "the turn worker must not import the transcript store")
        src = Path(session_runtime.__file__).read_text(encoding="utf-8")
        body = src[src.index("def _drive_turn("):src.index("def _drive_assistant(")]
        self.assertIn("store.save(rec)", body)
        self.assertIn("store.append(rec,", body)

    def test_the_socket_never_owns_a_turn(self):
        """The socket is a viewer and a control channel. It spawns no worker
        and runs no turn: starting, stopping and steering go through the
        runtime, keyed by sid, so a browser dying cannot take a turn with it."""
        src = Path(chat.__file__).read_text(encoding="utf-8")
        self.assertNotIn("turn_worker.spawn", src)
        self.assertNotIn("agent.run_turn", src)
        self.assertIn("session_runtime.start_turn", src)
        self.assertIn("session_runtime.start_assistant", src)
        self.assertIn("session_runtime.cancel", src)
        self.assertIn("session_runtime.steer", src)

    def test_the_turn_owns_its_bus_from_before_busy_to_the_epilogue(self):
        """The bus opens before the session is marked busy (any viewer that can
        observe busy can subscribe behind it) and is emptied in the driver's
        finally; the buffer's lifetime is exactly the turn's. The pre-driver
        failure window cleans up its own bus, since the epilogue does not
        exist yet."""
        src = Path(session_runtime.__file__).read_text(encoding="utf-8")
        start_at = src.index("bus = turn_bus.start(")
        begin_at = src.index("session_state.begin(", start_at)
        self.assertLess(start_at, begin_at,
                        "the bus opens before the session is marked busy")
        driver_at = src.index("def _drive_turn(")
        end_at = src.index("session_state.end(sid)", driver_at)
        finish_at = src.index("turn_bus.finish(sid)", end_at)
        self.assertLess(end_at, finish_at,
                        "the bus is released last in the epilogue")
        spawn_at = src.index("turn_worker.spawn(")
        thread_at = src.index("t = _spawn(", spawn_at)
        self.assertIn("turn_bus.finish(sid)", src[spawn_at:thread_at],
                      "a failed spawn must finish the bus it opened")
        # The anti-orphan invariant: the driver thread is started before
        # start_turn returns, so no browser event can come between the worker
        # and its reader. The start lives in `_spawn` now, which is also what
        # keeps the thread in `_drivers` until it exits; the handle shutdown()
        # needs for a turn whose own epilogue has already dropped its session row,
        # and without which a test's teardown let that write land in the real
        # ~/.tacit.
        def_at = src.index("def _spawn(")
        body = src[def_at:src.index("def turn_running", def_at)]
        self.assertIn("t.start()", body, "_spawn no longer starts the thread it returns")
        return_at = src.index('return {"ok": True, "sid": sid}', thread_at)
        self.assertLess(thread_at, return_at,
                        "the driver thread is handed off before start_turn returns")


# ── 24. the updater's transport is plain HTTPS, never git ─────────────────
class TestAutoupdaterClaims(Isolated):
    """Stage 7: the archive copy is the only mechanism. The module imports no
    subprocess and no vcs, and the protected paths still guard user state."""

    def test_the_updater_never_shells_out(self):
        """No git, no tokens, no API: the transport is two plain GETs through
        one seam, and the module imports neither subprocess nor vcs."""
        src = Path(autoupdater.__file__).read_text(encoding="utf-8")
        self.assertNotIn("import subprocess", src)
        self.assertNotIn("import vcs", src)
        self.assertNotIn("run_argv", src)
        # Every fetched byte comes through the one seam the tests stub.
        self.assertIn("def _http_get(", src)
        self.assertEqual(src.count("httpx.Client("), 1)

    def test_user_state_is_never_an_update_target(self):
        """The protected list still names the user's state files, and the
        repo's own code dirs are not caught by the state-dir entries."""
        for name in ("models.json", "prefs.json", "mcp.json", "audit.jsonl",
                     "memory.db", ".env"):
            self.assertTrue(autoupdater._is_protected(Path(name)), name)
        self.assertTrue(autoupdater._is_protected(Path("sessions/x.json")))
        # backend/plugins is code, not the state dir's plugins/
        self.assertFalse(autoupdater._is_protected(Path("backend/plugins/task_list.py")))
        self.assertFalse(autoupdater._is_protected(Path("backend/agent.py")))


# ── 25. learning proposals are a choice, not a default ────────────────────
class TestLearningDefaultClaims(Isolated):
    """Stage 8: the analyzer reads finished transcripts on a timer. That is a
    subsystem that must be opted into, so the default is learn-off, the
    startup check is authoritative, and a mode change moves the worker."""

    def test_a_fresh_install_resolves_learning_to_off(self):
        from backend import analyzer, learning, providers
        self.assertEqual(providers.load()["learning"]["mode"], "learn-off")
        self.assertEqual(learning.mode(), "learn-off")
        self.assertFalse(analyzer.enabled(),
                         "the analyzer is off while learning is off")
        # The startup gate: the worker is not even started.
        analyzer.sync_worker()
        self.assertFalse(analyzer.worker._thread and analyzer.worker._thread.is_alive(),
                         "no analyzer thread may exist on a fresh install")

    def test_a_mode_change_moves_the_worker_both_ways(self):
        from backend import analyzer, providers
        self.addCleanup(analyzer.worker.stop)
        providers.save({"learning": {"mode": "propose"}})
        analyzer.sync_worker()
        self.assertTrue(analyzer.worker._thread and analyzer.worker._thread.is_alive(),
                        "opting into propose starts the worker")
        providers.save({"learning": {"mode": "learn-off"}})
        analyzer.sync_worker()
        deadline = time.time() + 5
        while analyzer.worker._thread and analyzer.worker._thread.is_alive() \
                and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(analyzer.worker._thread and analyzer.worker._thread.is_alive(),
                         "turning learning off stops the worker, not merely idles it")

    def test_no_builtin_profile_turns_learning_on(self):
        """Every built-in profile now selects learn-off; the descriptions no
        longer promise proposing. `propose` is an explicit Settings choice."""
        from backend import profiles
        for name, cfg in profiles.BUILTIN.items():
            self.assertEqual((cfg.get("capabilities") or {}).get("learning"),
                             "learn-off", f"profile {name}")
        self.assertNotIn("propose", cfg.get("description", ""))

    def test_the_startup_gate_is_in_the_lifespan(self):
        """The worker is started through sync_worker() (the authoritative
        check), never unconditionally."""
        from backend import main
        src = Path(main.__file__).read_text(encoding="utf-8")
        self.assertIn("analyzer.sync_worker()", src)
        self.assertNotIn("analyzer.worker.start()", src,
                         "the lifespan must not start the worker unconditionally")


if __name__ == "__main__":
    unittest.main()
