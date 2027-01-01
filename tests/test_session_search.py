"""Cross-session search: ranking, exact spans, and what a scan promises.

The store is the index here - the scan reads the session records directly - so
the properties that matter are the ones an index usually gets wrong for free: a
deleted session must vanish from results, an edited one must be found by its new
words, and a scan that stopped at a bound must say which bound it hit instead of
returning a short list that looks like an answer.
"""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import config, session_search  # noqa: E402
from tests.helpers import state_paths  # noqa: E402


class Isolated(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self.dir = config.SESSIONS_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        session_search._CACHE.clear()
        self.addCleanup(session_search._CACHE.clear)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def session(self, sid, title="Session", project="", messages=None, updated=None):
        rec = {"id": sid, "title": title, "project": project,
               "created": 1, "updated": updated if updated is not None else time.time(),
               "messages": messages or []}
        (self.dir / f"{sid}.json").write_text(json.dumps(rec), encoding="utf-8")
        return rec


def user(text, mid="u1"):
    return {"mid": mid, "role": "user", "content": text}


def assistant(text, mid="a1", tools=None):
    row = {"mid": mid, "role": "assistant", "content": text}
    if tools:
        row["tools"] = tools
    return row


class TestRanking(Isolated):
    def test_a_title_outranks_the_text_inside_it(self):
        self.session("s-title", title="quantized embeddings",
                     messages=[user("nothing else here")])
        self.session("s-body", title="Random notes",
                     messages=[user("we discussed quantized embeddings once")])
        res = session_search.search("quantized embeddings")
        self.assertEqual([h["sid"] for h in res["hits"]][0], "s-title")
        self.assertEqual(res["hits"][0]["field"], "title")

    def test_what_the_person_typed_outranks_what_the_agent_said(self):
        self.session("s-user", title="a", messages=[user("the flarb widget broke")])
        self.session("s-asst", title="b", messages=[assistant("the flarb widget broke")])
        scores = {h["sid"]: h["field"] for h in session_search.search("flarb widget")["hits"]}
        self.assertEqual(scores["s-user"], "user")
        self.assertEqual(scores["s-asst"], "assistant")

    def test_tool_chatter_ranks_last(self):
        self.session("s-tool", title="t", messages=[assistant(
            "done", tools=[{"id": "c1", "name": "run_shell", "args": "{}",
                            "result": "the zompim flag was set", "is_error": False}])])
        self.session("s-said", title="s", messages=[user("the zompim flag was set")])
        hits = session_search.search("zompim")["hits"]
        self.assertEqual([h["sid"] for h in hits], ["s-said", "s-tool"])

    def test_all_bare_terms_are_required(self):
        self.session("s1", title="alpha", messages=[user("alpha only")])
        self.session("s2", title="both", messages=[user("alpha and beta together")])
        hits = session_search.search("alpha beta")["hits"]
        self.assertEqual([h["sid"] for h in hits], ["s2"])

    def test_terms_close_together_beat_terms_far_apart(self):
        self.session("near", title="n", messages=[user("zeta appears with omega right here")])
        self.session("far", title="f", messages=[user(
            "zeta at the start " + "x " * 300 + " omega at the end")])
        hits = session_search.search("zeta omega")["hits"]
        self.assertEqual(hits[0]["sid"], "near")


class TestPhrases(Isolated):
    def test_a_quoted_phrase_must_appear_verbatim(self):
        self.session("s1", title="t", messages=[user("the rollback plan for Tuesday")])
        self.session("s2", title="t", messages=[user("we may roll back the plan")])
        hits = session_search.search('"rollback plan"')["hits"]
        self.assertEqual([h["sid"] for h in hits], ["s1"])

    def test_case_does_not_matter_but_the_words_do(self):
        self.session("s1", title="T", messages=[user("ROLLBACK Plan")])
        self.assertEqual([h["sid"] for h in session_search.search('"rollback plan"')["hits"]],
                         ["s1"])

    def test_a_phrase_and_a_bare_term_combine(self):
        self.session("s1", title="t", messages=[user("the rollback plan is dead")])
        self.session("s2", title="t", messages=[user("the rollback plan is live")])
        hits = session_search.search('"rollback plan" dead')["hits"]
        self.assertEqual([h["sid"] for h in hits], ["s1"])


class TestSpans(Isolated):
    def test_the_spans_are_exact_offsets_in_the_field(self):
        text = "first line, then the flarb widget, then the end"
        self.session("s1", title="t", messages=[user(text)])
        hit = session_search.search("flarb")["hits"][0]
        start = hit["start"]
        for a, b in hit["spans"]:
            self.assertEqual(hit["snippet"][a:b], "flarb")
            # the snippet-relative span maps back onto the original row exactly
            self.assertEqual(text[start + a:start + b], "flarb")

    def test_every_occurrence_is_marked(self):
        self.session("s1", title="t", messages=[user("flarb and flarb and flarb")])
        hit = session_search.search("flarb")["hits"][0]
        self.assertEqual(len(hit["spans"]), 3)

    def test_the_rendered_answer_brackets_what_matched(self):
        self.session("s1", title="t", messages=[user("the flarb widget broke")])
        out = session_search.as_text(session_search.search("flarb"), "flarb")
        self.assertIn("[flarb]", out)


class TestTheStoreIsTheIndex(Isolated):
    def test_a_deleted_session_vanishes_from_results(self):
        self.session("gone", title="zompim", messages=[user("zompim everywhere")])
        self.assertEqual(len(session_search.search("zompim")["hits"]), 1)
        (self.dir / "gone.json").unlink()
        session_search._CACHE.clear()      # a real delete is a fresh scan
        self.assertEqual(session_search.search("zompim")["hits"], [])

    def test_an_edited_session_is_found_by_its_new_words(self):
        self.session("live", title="t", messages=[user("the original note")])
        self.assertEqual(session_search.search("quilted")["hits"], [])
        time.sleep(0.01)
        rec = json.loads((self.dir / "live.json").read_text())
        rec["messages"][0]["content"] = "the quilted note"
        (self.dir / "live.json").write_text(json.dumps(rec))
        os.utime(self.dir / "live.json", (time.time() + 1, time.time() + 1))
        hits = session_search.search("quilted")["hits"]
        self.assertEqual([h["sid"] for h in hits], ["live"])

    def test_the_index_row_is_never_searched_as_a_session(self):
        (self.dir / "index.json").write_text(json.dumps([{"id": "x", "title": "flarb"}]))
        self.assertEqual(session_search.search("flarb")["hits"], [])

    def test_a_torn_session_file_is_skipped_not_fatal(self):
        (self.dir / "bad.json").write_text("{oops", encoding="utf-8")
        self.session("good", title="flarb", messages=[user("x")])
        self.assertEqual([h["sid"] for h in session_search.search("flarb")["hits"]], ["good"])


class TestHonesty(Isolated):
    def test_an_empty_store_says_there_are_no_sessions(self):
        out = session_search.as_text(session_search.search("anything"), "anything")
        self.assertIn("no sessions stored yet", out)

    def test_a_store_with_nothing_matching_says_so_with_its_count(self):
        self.session("s1", title="t", messages=[user("hello")])
        out = session_search.as_text(session_search.search("nothere"), "nothere")
        self.assertIn("no session matches", out)
        self.assertIn("searched 1 session", out)

    def test_a_blank_query_is_refused_rather_than_returning_everything(self):
        self.session("s1", title="t", messages=[user("hello")])
        res = session_search.search("   ")
        self.assertFalse(res["ok"])
        self.assertEqual(res["hits"], [])

    def test_a_truncated_scan_names_its_bound(self):
        for i in range(4):
            self.session(f"s{i}", title="flarb", messages=[user("flarb")])
        orig = session_search.MAX_SESSIONS
        session_search.MAX_SESSIONS = 2
        self.addCleanup(setattr, session_search, "MAX_SESSIONS", orig)
        res = session_search.search("flarb")
        self.assertTrue(res["truncated"])
        self.assertEqual(res["why"], "sessions")
        self.assertIn("scan stopped early", session_search.as_text(res, "flarb"))

    def test_the_time_budget_stops_a_scan_that_runs_long(self):
        # The clock is the module's own named callable, so this advances the
        # search's time without touching the `time` module the whole process
        # shares - a test that froze that would corrupt every other one.
        self.session("s1", title="flarb", messages=[user("flarb")])
        self.session("s2", title="flarb", messages=[user("flarb")])
        ticks = iter([0.0, 0.0, 99.0, 99.0])
        orig = session_search._clock
        session_search._clock = lambda: next(ticks)
        self.addCleanup(setattr, session_search, "_clock", orig)
        res = session_search.search("flarb")
        self.assertTrue(res["ok"])
        self.assertTrue(res["truncated"])
        self.assertEqual(res["why"], "time")

    def test_the_project_filter_narrows_the_scan(self):
        self.session("a", title="flarb", project="/p/one", messages=[user("flarb")])
        self.session("b", title="flarb", project="/p/two", messages=[user("flarb")])
        hits = session_search.search("flarb", project="/p/two")["hits"]
        self.assertEqual([h["sid"] for h in hits], ["b"])


class TestLimits(Isolated):
    def test_the_limit_caps_the_hits_not_the_scan(self):
        for i in range(6):
            self.session(f"s{i}", title="flarb", messages=[user("flarb")])
        res = session_search.search("flarb", limit=2)
        self.assertEqual(len(res["hits"]), 2)
        self.assertEqual(res["scanned"], 6)

    def test_a_huge_transcript_is_bounded_per_row(self):
        self.session("big", title="t", messages=[user("flarb " + "x" * 90000)])
        hit = session_search.search("flarb")["hits"][0]
        self.assertLessEqual(len(hit["snippet"]), session_search.SNIPPET)

    def test_the_limit_is_clamped(self):
        self.session("s", title="flarb", messages=[user("flarb")])
        self.assertGreaterEqual(len(session_search.search("flarb", limit=0)["hits"]), 1)
        self.assertLessEqual(len(session_search.search("flarb", limit=10000)["hits"]), 100)


class TestSearchRoute(Isolated):
    """The sidebar box's endpoint: the same answers, for a person rather than a model."""

    def setUp(self):
        super().setUp()
        from backend.routers import api
        self.api = api

    def test_a_blank_query_returns_nothing_rather_than_everything(self):
        self.session("s1", title="t", messages=[user("hello")])
        d = self.api.sessions_search(q="   ")
        self.assertTrue(d["ok"])
        self.assertEqual(d["hits"], [])

    def test_hits_carry_the_snippet_and_spans_the_front_end_marks(self):
        text = "the flarb widget broke on Tuesday"
        self.session("s1", title="Widget trouble", messages=[user(text)])
        d = self.api.sessions_search(q="flarb")
        hit = d["hits"][0]
        self.assertEqual(hit["sid"], "s1")
        self.assertEqual(hit["title"], "Widget trouble")
        for a, b in hit["spans"]:
            self.assertEqual(hit["snippet"][a:b], "flarb")

    def test_the_limit_and_the_project_filter_travel_as_query_args(self):
        for i in range(4):
            self.session(f"s{i}", title="flarb", project="/p/a", messages=[user("flarb")])
        self.session("b1", title="flarb", project="/p/b", messages=[user("flarb")])
        self.assertEqual(len(self.api.sessions_search(q="flarb", limit=2)["hits"]), 2)
        one = self.api.sessions_search(q="flarb", project="/p/b")
        self.assertEqual([h["sid"] for h in one["hits"]], ["b1"])

    def test_a_search_needs_no_switch_of_its_own(self):
        # The person's own box is not gated: it reads this machine's files and
        # shows them to the person who wrote them. Only the agent's tool is.
        os.environ.pop("TACIT_SESSION_SEARCH", None)
        self.session("s1", title="zompim", messages=[user("zompim")])
        self.assertEqual([h["sid"] for h in self.api.sessions_search(q="zompim")["hits"]],
                         ["s1"])


class TestAgentSurface(Isolated):
    """The tool as the model meets it: gated on, honest when empty."""

    def setUp(self):
        super().setUp()
        from backend import agent
        self.agent = agent
        self._env = os.environ.get("TACIT_SESSION_SEARCH")
        self.addCleanup(self._reset)

    def _reset(self):
        if self._env is None:
            os.environ.pop("TACIT_SESSION_SEARCH", None)
        else:
            os.environ["TACIT_SESSION_SEARCH"] = self._env

    def test_off_by_default_and_named_when_on(self):
        os.environ.pop("TACIT_SESSION_SEARCH", None)
        self.assertEqual(session_search.extra_schemas(), [])
        os.environ["TACIT_SESSION_SEARCH"] = "1"
        names = [t["function"]["name"] for t in self.agent.tools_for()]
        self.assertIn("session_search", names)

    def test_the_registry_never_grows(self):
        # The published per-profile figures are measured from the registry, so an
        # appended tool must leave its length alone.
        os.environ["TACIT_SESSION_SEARCH"] = "1"
        self.assertEqual(len(self.agent.TOOLS), 24)

    def test_a_read_only_caller_keeps_the_tool(self):
        os.environ["TACIT_SESSION_SEARCH"] = "1"
        self.assertEqual(len(session_search.extra_schemas(readonly=True)), 1)

    def test_run_answers_with_marked_spans(self):
        os.environ["TACIT_SESSION_SEARCH"] = "1"
        self.session("s1", title="the flarb decision", messages=[user("why flarb?")])
        out = session_search.run({"query": "flarb"})
        self.assertIn("[flarb]", out)
        self.assertIn("s1", out)

    def test_run_is_honest_when_nothing_matches(self):
        os.environ["TACIT_SESSION_SEARCH"] = "1"
        self.session("s1", title="t", messages=[user("hello")])
        self.assertIn("no session matches", session_search.run({"query": "nothere"}))

    def test_call_tool_routes_the_name(self):
        os.environ["TACIT_SESSION_SEARCH"] = "1"
        self.session("s1", title="zompim", messages=[user("zompim")])
        out = {}
        list(self.agent.call_tool("session_search", {"query": "zompim"},
                                  {"session": "s", "project": ""}, out, {"id": "c1"}))
        self.assertIn("zompim", out["result"])

    def test_call_tool_refuses_when_switched_off(self):
        os.environ["TACIT_SESSION_SEARCH"] = "0"
        out = {}
        list(self.agent.call_tool("session_search", {"query": "x"},
                                  {"session": "s", "project": ""}, out, {"id": "c2"}))
        self.assertIn("ERROR", out["result"])

    def test_it_is_a_read_in_the_scheduler(self):
        self.assertEqual(self.agent.tool_policy("session_search"),
                         self.agent.POLICY_READONLY)


if __name__ == "__main__":
    unittest.main()
