"""The language-server layer, against a server this repo ships for the test.

Tacit installs no language server, so every live path here runs against
`tests/fake_lsp_server.py`: a stdio process that speaks the framing, pushes
diagnostics it was told to push, and goes silent when a document says QUIET.
The properties worth pinning are the ones the harness cannot infer from a
response code: silence must stay silence, a write must mark a file owed, the
gate must say nothing when there is nothing to say, and none of it may be
reachable at all unless a server is named and the switch is on.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import agent, config, lsp, profiles  # noqa: E402
from backend.lsp import manager, protocol, tools  # noqa: E402
from tests.helpers import state_paths  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SERVER = [sys.executable, str(ROOT / "tests" / "fake_lsp_server.py")]


class Isolated(unittest.TestCase):
    """A temporary home, the switch on, and one fake server configured."""

    configure_server = True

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
        self.root = home / "proj"
        self.root.mkdir(parents=True, exist_ok=True)
        self._env = {k: os.environ.get(k) for k in
                     ("TACIT_LSP", "TACIT_LSP_WAIT", "FAKE_LSP_DELAY", "FAKE_LSP_EXIT")}
        self.addCleanup(self._reset_env)
        os.environ.pop("FAKE_LSP_DELAY", None)
        os.environ.pop("FAKE_LSP_EXIT", None)
        os.environ["TACIT_LSP"] = "1"
        os.environ["TACIT_LSP_WAIT"] = "3"
        if self.configure_server:
            config.write_json(config.LSP_FILE, {"servers": {
                "python": {"command": SERVER, "extensions": [".py"],
                           "languageId": "python"}}})
        manager.shutdown_all()
        self.addCleanup(manager.shutdown_all)

    def _restore(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)

    def _reset_env(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _file(self, name: str, text: str) -> str:
        p = self.root / name
        p.write_text(text, encoding="utf-8")
        return str(p)


class TestFraming(unittest.TestCase):
    def test_a_message_round_trips(self):
        buf = io.BytesIO(protocol.encode({"jsonrpc": "2.0", "id": 7,
                                         "method": "x", "params": {"t": "é"}}))
        self.assertEqual(protocol.read_message(buf)["params"]["t"], "é")

    def test_the_length_counts_bytes_not_characters(self):
        body = json.dumps({"a": "é"}).encode("utf-8")
        framed = b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        self.assertEqual(protocol.read_message(io.BytesIO(framed)), {"a": "é"})

    def test_garbage_and_eof_are_no_message(self):
        self.assertIsNone(protocol.read_message(io.BytesIO(b"")))
        self.assertIsNone(protocol.read_message(io.BytesIO(b"nonsense\n\n")))
        # a header with no body
        self.assertIsNone(protocol.read_message(io.BytesIO(b"Content-Length: 9\r\n\r\nshort")))

    def test_ids_increase(self):
        ids = protocol.RequestIds()
        self.assertEqual([ids.next(), ids.next()], [1, 2])


class TestUriCasing(unittest.TestCase):
    def test_a_windows_drive_letter_round_trips_in_its_own_case(self):
        # The bug this exists for: a server that does not recognise the URI it
        # was sent reports nothing at all, and silence reads as a clean file.
        for s in ("C:/Users/dev/Proj/x.py", "c:/mixed case dir/y.py", "D:/a b/c.py"):
            u = manager.path_to_uri(s)
            self.assertIn("%3A", u)
            back = manager.from_uri(u).replace("\\", "/")
            self.assertEqual(back, s)
            self.assertEqual(back[0], s[0], "the drive letter's case must survive")

    def test_a_posix_path_round_trips(self):
        u = manager.path_to_uri("/tmp/a b/c.py")
        self.assertEqual(u, "file:///tmp/a%20b/c.py")
        self.assertEqual(manager.from_uri(u), "/tmp/a b/c.py")


class TestConfiguration(Isolated):
    configure_server = False

    def test_no_config_file_means_no_server_and_no_schema(self):
        self.assertFalse(manager.configured())
        self.assertFalse(tools.available())
        self.assertEqual(tools.extra_schemas(False), [])
        self.assertEqual(tools.extra_schemas(True), [])

    def test_the_gate_needs_both_the_switch_and_a_named_server(self):
        config.write_json(config.LSP_FILE, {"servers": {
            "python": {"command": SERVER, "extensions": [".py"]}}})
        os.environ["TACIT_LSP"] = "0"
        self.assertFalse(tools.available())          # server named, switch off
        os.environ["TACIT_LSP"] = "1"
        self.assertTrue(tools.available())           # both hold

    def test_a_broken_config_file_is_no_config(self):
        config.LSP_FILE.write_text("{ not json", encoding="utf-8")
        self.assertEqual(manager.servers(), {})
        self.assertFalse(tools.available())

    def test_entries_without_a_command_are_skipped(self):
        config.write_json(config.LSP_FILE, {"servers": {
            "python": {"extensions": [".py"]},          # no command
            "empty": {"command": []},
            "go": {"command": ["gopls"], "extensions": ["go"]}}})
        got = manager.servers()
        self.assertEqual(list(got), ["go"])
        self.assertEqual(got["go"]["extensions"], [".go"], "a bare extension gains its dot")
        self.assertEqual(manager.language_for("a.GO"), "go")
        self.assertEqual(manager.language_for("a.py"), "")

    def test_a_tool_call_with_nothing_configured_refuses_in_words(self):
        out = {}
        list(agent.call_tool("lsp_diagnostics", {"path": "x.py"},
                             {"project": str(self.root), "session": "s"}, out, {"id": "c"}))
        self.assertIn("not available", out["result"])


class TestRegistryGate(Isolated):
    def test_the_schemas_are_appended_only_when_available(self):
        names = [t["function"]["name"] for t in agent.tools_for()]
        self.assertIn("lsp_diagnostics", names)
        # The registry itself never grows: the published per-profile figures are
        # measured from it, and an unconfigured install must pay nothing.
        self.assertEqual(len(agent.TOOLS), 24)
        self.assertEqual(profiles.cost_of(profiles.BUILTIN["default"])["tool_count"], 22)
        os.environ["TACIT_LSP"] = "0"
        off = [t["function"]["name"] for t in agent.tools_for()]
        self.assertNotIn("lsp_hover", off)

    def test_the_four_tools_are_schedulable_as_reads(self):
        for name in tools.LSP_TOOL_NAMES:
            self.assertEqual(agent.tool_policy(name), agent.POLICY_READONLY)


class TestLiveServer(Isolated):
    def test_broken_source_gets_an_error_verdict(self):
        path = self._file("bad.py", "x = 1\nBROKEN here\ny = 2\n")
        res = manager.diagnostics(path, root=str(self.root))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["state"], "reported")
        self.assertEqual([d["severity"] for d in res["items"]], ["error"])
        self.assertEqual(res["items"][0]["line"], 2)

    def test_clean_source_gets_a_verdict_that_is_empty(self):
        path = self._file("good.py", "x = 1\ny = 2\n")
        res = manager.diagnostics(path, root=str(self.root))
        self.assertEqual(res["state"], "reported")
        self.assertEqual(res["items"], [])

    def test_silence_is_reported_as_silence_and_never_as_clean(self):
        path = self._file("quiet.py", "QUIET\nx = 1\n")
        res = manager.diagnostics(path, wait=0.2, root=str(self.root))
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "silent")
        # and the tool's own wording refuses the cheerful reading
        text = tools.run("lsp_diagnostics", {"path": path}, {"project": str(self.root)})
        self.assertIn("not evidence the file is clean", text)

    def test_definition_references_and_hover_come_back_as_paths(self):
        path = self._file("sym.py", "def example():\n    return example\n")
        d = tools.run("lsp_definition", {"path": path, "line": 1, "character": 5},
                      {"project": str(self.root)})
        self.assertIn("sym.py:4:7", d)
        r = tools.run("lsp_references", {"path": path, "line": 2, "character": 12},
                      {"project": str(self.root)})
        self.assertEqual(len(r.splitlines()), 2)
        h = tools.run("lsp_hover", {"path": path, "line": 1, "character": 5},
                      {"project": str(self.root)})
        self.assertIn("def example() -> int", h)

    def test_1_based_lines_reach_a_0_based_protocol(self):
        # The tool takes the numbers read_file shows; the server's diagnostic for
        # the second line must come back as line 2, not 1.
        path = self._file("off.py", "ok\nBROKEN\n")
        res = manager.diagnostics(path, root=str(self.root))
        self.assertEqual(res["items"][0]["line"], 2)

    def test_a_dead_server_reports_the_failure_instead_of_a_pass(self):
        os.environ["FAKE_LSP_EXIT"] = "1"
        path = self._file("dead.py", "x = 1\n")
        res = manager.diagnostics(path, root=str(self.root))
        self.assertFalse(res["ok"])
        self.assertTrue(res["error"])
        # and the tool surfaces it as an ERROR the loop marks failed
        text = tools.run("lsp_diagnostics", {"path": path}, {"project": str(self.root)})
        self.assertTrue(text.startswith("ERROR"), text)

    def test_a_slow_server_times_out_inside_its_budget(self):
        # The wait is the bound: a server that answers after it must not be able
        # to hold a turn open, and the answer it eventually gives is reported as
        # the missing verdict it is.
        import time as _t
        os.environ["FAKE_LSP_DELAY"] = "1.5"
        path = self._file("slow.py", "BROKEN\n")
        started = _t.monotonic()
        res = manager.diagnostics(path, wait=0.1, root=str(self.root))
        elapsed = _t.monotonic() - started
        self.assertEqual(res["state"], "silent")
        self.assertLess(elapsed, 1.0, f"the wait was not honoured: {elapsed:.2f}s")


class TestStopGate(Isolated):
    def test_a_write_marks_the_file_owed_and_the_gate_names_the_error(self):
        path = self._file("gate.py", "x = 1\nBROKEN now\n")
        self.assertTrue(tools.note_write(path, str(self.root)))
        note = tools.gate([path], str(self.root))
        self.assertIn("gate.py", note)
        self.assertIn("error", note)
        self.assertIn("Fix what you can", note)

    def test_a_clean_write_produces_no_note(self):
        path = self._file("fine.py", "x = 1\n")
        tools.note_write(path, str(self.root))
        self.assertEqual(tools.gate([path], str(self.root)), "")

    def test_files_no_server_owns_are_never_gated(self):
        path = self._file("notes.md", "BROKEN in markdown is fine\n")
        self.assertFalse(tools.note_write(path, str(self.root)))
        self.assertEqual(tools.gate([path], str(self.root)), "")

    def test_the_gate_survives_a_server_that_died_mid_turn(self):
        path = self._file("die.py", "BROKEN\n")
        tools.note_write(path, str(self.root))
        os.environ["FAKE_LSP_EXIT"] = "1"
        manager.shutdown_all()
        os.environ.pop("FAKE_LSP_EXIT", None)
        # A gate that cannot reach a server says nothing rather than raising:
        # the turn still gets its closing call.
        self.assertIsInstance(tools.gate([path], str(self.root)), str)


if __name__ == "__main__":
    unittest.main()
