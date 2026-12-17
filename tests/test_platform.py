"""Tests for the token accounting, plugin manager, MCP client and durable memory.

Every test runs against a throwaway home directory, so nothing here touches the
user's real ~/.tacit state. The MCP tests drive a real subprocess speaking the
real protocol (tests/fake_mcp_server.py) rather than a mock.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend import (agent, assistant, config, folders, gateways, hosting, mcp_registry,  # noqa: E402
                     memory_modes, memory_store, metrics, plugin_manager, profiles,
                     providers, store, tokens, vcs)
# session_runtime is deliberately NOT imported here: it touches the session store
# at import time, and at module scope that happens before Isolated.setUp points
# HOME at a temporary directory, so it would read, and lock against, the real
# ~/.tacit. Every test below imports it locally, after redirection.
from tests.helpers import state_paths  # noqa: E402

FAKE_SERVER = Path(__file__).parent / "fake_mcp_server.py"


class Isolated(unittest.TestCase):
    """Points every storage path under the user's home at a temporary one.

    The list is derived from the config module rather than written out. The
    hand-written version omitted the sessions directory, so tests that read as
    isolated wrote fixture sessions into the real store.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        home = Path(self._tmp.name)
        self._keys = state_paths(config)
        self._orig = {key: getattr(config, key) for key in self._keys}
        self._home = config.HOME
        self.addCleanup(self._restore_config)
        config.HOME = home
        for key in self._keys:
            target = home / Path(self._orig[key]).name
            setattr(config, key, target)
            if key.endswith("_DIR"):
                target.mkdir(parents=True, exist_ok=True)
        self.addCleanup(mcp_registry.stop_all)

    def _restore_config(self):
        config.HOME = self._home
        for key, value in self._orig.items():
            setattr(config, key, value)


# â”€â”€ 1. token estimator â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestTokenEstimator(unittest.TestCase):
    def test_stable_and_monotonic(self):
        text = "def greet(name):\n    return f'hello {name}'\n"
        first = tokens.estimate_tokens(text)
        self.assertEqual(first, tokens.estimate_tokens(text))
        self.assertGreater(first, 0)
        self.assertGreater(tokens.estimate_tokens(text * 4),
                           tokens.estimate_tokens(text * 2))

    def test_empty_is_zero(self):
        for value in ("", None, 0):
            self.assertEqual(tokens.estimate_tokens(value), 0)

    def test_tool_schema_cost(self):
        schema = agent.TOOLS[0]
        self.assertGreater(tokens.estimate_tool_schema_tokens(schema), 0)
        self.assertEqual(tokens.estimate_tools_tokens(agent.TOOLS),
                         sum(tokens.estimate_tool_schema_tokens(t) for t in agent.TOOLS))

    def test_messages_and_formatting(self):
        msgs = [{"role": "user", "content": "x" * 400}]
        self.assertGreater(tokens.estimate_messages_tokens(msgs), 90)
        self.assertEqual(tokens.format_token_count(0), "0")
        self.assertEqual(tokens.format_token_count(999), "999")
        self.assertEqual(tokens.format_token_count(1234), "1.2k")
        self.assertTrue(tokens.label(1234).endswith("1.2k"))


# â”€â”€ 2. plugin manager â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestPluginManager(Isolated):
    def test_listing_and_toggle(self):
        rows = {p["id"]: p for p in plugin_manager.list_plugins()}
        self.assertIn("task_list", rows)
        self.assertNotIn("dsh_bridge", rows,
                         "Tacit ships no bridge to another harness")
        # Memory is a built-in capability, not a plugin: the retired id must not
        # come back as a row, an enable target or a line in a cost estimate.
        self.assertNotIn("memory_vault", rows,
                         "memory lives in Settings > Memory; it is not a plugin")
        self.assertFalse(plugin_manager.enable("memory_vault")["ok"])
        self.assertEqual(plugin_manager.tool_schemas("memory_vault"), [])
        self.assertFalse(rows["task_list"]["enabled"])
        self.assertFalse(rows["task_list"]["provides"])

        self.assertTrue(plugin_manager.enable("task_list")["ok"])
        self.assertTrue(plugin_manager.is_enabled("task_list"))
        names = [t["function"]["name"] for t in plugin_manager.collect_tools()]
        self.assertIn("tasks", names)

        self.assertTrue(plugin_manager.disable("task_list")["ok"])
        self.assertFalse(plugin_manager.is_enabled("task_list"))
        self.assertEqual(plugin_manager.collect_tools(), [])

    def test_settings_roundtrip(self):
        plugin_manager.enable("task_list")
        res = plugin_manager.settings_of("task_list")
        self.assertTrue(res["ok"])
        # The declared schema is one int: the injected task-list budget.
        self.assertIn("budget", res["values"])
        self.assertEqual(res["values"]["budget"], 400)
        plugin_manager.save_settings("task_list", {"budget": 120})
        self.assertEqual(plugin_manager.settings_of("task_list")["values"]["budget"], 120)

    def test_unknown_plugin(self):
        self.assertFalse(plugin_manager.enable("nope")["ok"])


# â”€â”€ 3-6. MCP â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestMcp(Isolated):
    def _add(self):
        return mcp_registry.add_server({
            "id": "fake", "name": "Fake", "command": sys.executable,
            "args": [str(FAKE_SERVER)], "enabled": True, "timeout": 20,
        })

    def test_disabled_by_default_and_never_autostarts(self):
        res = mcp_registry.add_server({"id": "x", "command": sys.executable,
                                       "args": [str(FAKE_SERVER)]})
        self.assertTrue(res["ok"])
        self.assertFalse(res["server"]["enabled"])
        self.assertEqual(mcp_registry.start("x")["ok"], False)

    def test_start_discover_and_no_prompt_bloat(self):
        self.assertTrue(self._add()["ok"])
        # The baseline is the OFFERED set, not the registry: the registry is a
        # module global that activation appends to, so measuring it pinned a
        # number that moved whenever the toolset changed.
        base_count = len(agent.tools_for())
        # nothing injected before activation
        self.assertEqual(len(agent.tools_for()), base_count)

        started = mcp_registry.start("fake")
        self.assertTrue(started["ok"], started)
        self.assertEqual(started["tools"], 3)

        tools = mcp_registry.all_tools()
        self.assertEqual(len(tools), 3)
        self.assertEqual(mcp_registry.status("fake")["state"], "running")
        # discovery alone must not touch the prompt
        self.assertEqual(len(agent.tools_for()), base_count)

        reported = mcp_registry.injection_report()
        self.assertGreater(reported["discovered_tokens"], 0)
        self.assertEqual(reported["injected_tokens"], 0)
        self.assertGreater(reported["saved_tokens"], 0)

    def test_search_finds_tool(self):
        self._add()
        mcp_registry.start("fake")
        hits = mcp_registry.search("echo", 5)
        self.assertEqual(hits[0]["name"], "echo")
        self.assertIn("fake:echo", [h["key"] for h in hits])

    def test_call_and_activation(self):
        self._add()
        mcp_registry.start("fake")
        base_count = len(agent.tools_for())

        out = mcp_registry.call("fake", "echo", {"text": "hi"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"], "echo: hi")

        nums = mcp_registry.call("fake", "add_numbers", {"a": 2, "b": 3})
        self.assertEqual(nums["result"], "5")

        # activation injects the schema, and only that one
        mcp_registry.activate(["fake:echo"], 2)
        names = [t["function"]["name"] for t in agent.tools_for()]
        self.assertIn("mcp__fake__echo", names)
        self.assertEqual(len(agent.tools_for()), base_count + 1)

        mcp_registry.deactivate(["fake:echo"])
        self.assertEqual(len(agent.tools_for()), base_count)

    def test_destructive_tool_needs_confirmation(self):
        self._add()
        mcp_registry.start("fake")
        blocked = mcp_registry.call("fake", "delete_everything", {})
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["needs_confirmation"])
        allowed = mcp_registry.call("fake", "delete_everything", {}, confirmed=True)
        self.assertTrue(allowed["ok"], allowed)

    def test_policy_deny_list_blocks_calls(self):
        self._add()
        mcp_registry.start("fake")
        mcp_registry.update_server("fake", {"deny_tools": ["echo"]})
        res = mcp_registry.call("fake", "echo", {"text": "nope"})
        self.assertFalse(res["ok"])
        self.assertIn("blocked", res["error"])

    def test_ttl_expiry_prunes_activated_tools(self):
        self._add()
        mcp_registry.start("fake")
        mcp_registry.activate(["fake:echo"], 1)
        self.assertTrue(mcp_registry.active_tools())
        mcp_registry.next_turn()
        mcp_registry.next_turn()
        self.assertEqual(mcp_registry.active_tools(), [])

    def test_direct_mode_is_off_by_default(self):
        self._add()
        mcp_registry.start("fake")
        self.assertFalse(mcp_registry.settings()["direct_mode"])
        self.assertEqual(mcp_registry.schemas_for_prompt(), [])
        mcp_registry.save_settings({"direct_mode": True})
        self.assertEqual(len(mcp_registry.schemas_for_prompt()), 3)
        mcp_registry.save_settings({"direct_mode": False})


class TestMcpOffSwitch(Isolated):
    """The switch that is supposed to stop a server's tools, and the names that
    decide whose tool a call is.

    Two failures from a person running one 43-tool server. Turning the server off
    changed nothing the model saw, because pinning injected schemas whatever the
    server's `enabled` said and the catalogue kept offering the tools of a server
    that was off. And adding a second server mixed the two sets together, because
    a function name was built by sanitising and then cutting at 64 characters, so
    `one.two` and `one_two` produced identical names and the first match in
    registry order answered the call.
    """

    def _server(self, sid, tools, **kw):
        """A registered server with cached schemas and no subprocess.

        Discovery is not needed to test any of this: the registry reads the cached
        `tools` list, and every claim here is about what the registry hands the
        prompt, the catalogue or the caller.
        """
        res = mcp_registry.add_server({"id": sid, "command": "echo",
                                       "enabled": True, **kw})
        self.assertTrue(res["ok"], res)
        data = mcp_registry.load()
        data["servers"][sid]["tools"] = [{"name": n, "description": d} for n, d in tools]
        mcp_registry.save(data)
        return sid

    def _keys(self, entries):
        return {e["key"] for e in entries}

    def test_off_means_the_model_never_sees_it(self):
        """Pinned is not a bypass. This is the 43-tools case exactly."""
        sid = self._server("phone", [("app_clear", "Clear an app's data"),
                                     ("screenshot", "Capture the display")],
                           pinned=["app_clear", "screenshot"])
        self.assertEqual(len(mcp_registry.active_tools()), 2,
                         "pinned tools of an enabled server should inject")
        mcp_registry.update_server(sid, {"enabled": False})
        self.assertEqual(mcp_registry.active_tools(), [],
                         "a switched-off server still had its pinned schemas injected")
        self.assertEqual(mcp_registry.schemas_for_prompt(), [])

    def test_the_off_switch_stops_the_process_and_drops_activations(self):
        mcp_registry.add_server({"id": "fake", "name": "Fake", "command": sys.executable,
                                 "args": [str(FAKE_SERVER)], "enabled": True, "timeout": 20})
        self.assertTrue(mcp_registry.start("fake")["ok"])
        mcp_registry.activate(["fake:echo"], 5)
        self.assertTrue(mcp_registry.active_tools())
        mcp_registry.update_server("fake", {"enabled": False})
        self.assertEqual(mcp_registry.active_tools(), [],
                         "an activated tool outlived the switch that turned its server off")
        self.assertFalse(mcp_registry.status("fake")["alive"],
                         "off left the subprocess and its pipes running")

    def test_the_on_switch_starts_it(self):
        """On means on, so a server that cannot start says so on the click."""
        mcp_registry.add_server({"id": "fake", "command": sys.executable,
                                 "args": [str(FAKE_SERVER)], "enabled": False, "timeout": 20})
        mcp_registry.update_server("fake", {"enabled": True})
        self.assertTrue(mcp_registry.status("fake")["alive"])

    def test_a_disabled_server_is_not_in_the_catalogue(self):
        self._server("phone", [("screenshot", "Capture the display")])
        self.assertTrue(mcp_registry.search("screenshot", 5))
        mcp_registry.update_server("phone", {"enabled": False})
        self.assertEqual(mcp_registry.search("screenshot", 5), [],
                         "the agent could find and reach for a tool the person turned off")

    def test_activating_a_disabled_tools_key_is_refused_by_name(self):
        self._server("phone", [("screenshot", "Capture the display")])
        mcp_registry.update_server("phone", {"enabled": False})
        out = mcp_registry.activate(["phone:screenshot"], 3)
        self.assertEqual(out["activated"], [])
        self.assertIn("phone:screenshot", out["disabled"])
        self.assertNotIn("phone:screenshot", out["unknown"],
                         """"not found" is the wrong answer for "you turned it off""")

    def test_the_direct_call_is_refused_at_the_call_too(self):
        """Hiding the schema is not the whole guard: the model may still emit the
        name it remembers, and the registry would happily launch the server."""
        self._server("phone", [("screenshot", "Capture the display")])
        mcp_registry.update_server("phone", {"enabled": False})
        fn = mcp_registry.all_tools()[0]["fn_name"]
        out = {}
        # call_tool is a generator (it yields progress events for sub-agents), so
        # the body does not run until it is drained.
        list(agent.call_tool(fn, {}, {"project": None, "session": "S", "turn_id": 1}, out))
        self.assertTrue(str(out["result"]).startswith("ERROR:"))
        self.assertIn("switched off", out["result"])

    def test_two_servers_that_sanitise_alike_keep_separate_names(self):
        a = self._server("one.two", [("ping", "from the dotted server")])
        b = self._server("one_two", [("ping", "from the underscore server")])
        names = {e["fn_name"] for e in mcp_registry.all_tools()}
        self.assertEqual(len(names), 2,
                         f"two servers produced one function name: {names}")
        self.assertEqual({e["server_id"] for e in mcp_registry.all_tools()
                          if e["fn_name"] == mcp_registry.all_tools()[0]["fn_name"]}, {a})

    def test_long_names_sharing_a_head_do_not_collide(self):
        head = "measure_the_phone_before_and_after"
        self._server("lab", [(head + "_one", "first"), (head + "_two", "second")])
        names = [e["fn_name"] for e in mcp_registry.all_tools()]
        self.assertEqual(len(names), len(set(names)), f"collision: {names}")
        for n in names:
            self.assertLessEqual(len(n), 64, "provider name caps are not a suggestion")

    def test_a_bare_name_two_servers_own_is_not_resolved_by_coin_toss(self):
        self._server("alpha", [("echo", "alpha's echo")])
        self._server("beta", [("echo", "beta's echo")])
        out = mcp_registry.activate(["echo"], 2)
        self.assertEqual(out["activated"], [],
                         "an ambiguous bare name armed whichever server came first")
        self.assertTrue(any("ambiguous" in u for u in out["unknown"]), out["unknown"])
        # The unambiguous form still works, and picks exactly who it names.
        self.assertEqual(mcp_registry.activate(["beta:echo"], 2)["activated"], ["beta:echo"])

    def test_saved_tokens_is_a_difference_not_a_maximum(self):
        self._server("phone", [("screenshot", "Capture the display")],
                     pinned=["screenshot"])
        rep = mcp_registry.injection_report()
        self.assertEqual(rep["saved_tokens"],
                         max(0, rep["discovered_tokens"] - rep["injected_tokens"]),
                         "the figure labelled saved grew when more was injected")


# â”€â”€ 6c. the way out of a pile of pins â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestMcpUnpinAll(Isolated):
    """`unpin_all` drops every pin on one server and reports what that took off
    the prompt.

    Pinning is the only path that puts a schema into every request without the
    agent asking for it, and it is easy to arrive at by: the tools tab pins from a
    row without saying the schema is now permanent. Forty-three of those and there
    was no exit but unpicking them one at a time, which is why the panel has a
    single button. The freed figure is measured from the dropped schemas rather
    than asserted, so a toast cannot promise a saving the registry never made.
    """

    def _server(self, sid, tools, **kw):
        res = mcp_registry.add_server({"id": sid, "command": "echo", "enabled": True, **kw})
        self.assertTrue(res["ok"], res)
        data = mcp_registry.load()
        data["servers"][sid]["tools"] = [{"name": n, "description": d} for n, d in tools]
        mcp_registry.save(data)
        return sid

    def _pinned(self, sid="phone", n=3):
        tools = [(f"tool_{i}", f"Does thing number {i} on the phone node") for i in range(n)]
        return self._server(sid, tools, pinned=[name for name, _ in tools])

    def test_every_pin_goes_at_once(self):
        sid = self._pinned()
        self.assertEqual(len(mcp_registry.active_tools()), 3)
        res = mcp_registry.unpin_all(sid)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["unpinned"], 3)
        self.assertEqual(mcp_registry.load()["servers"][sid]["pinned"], [])
        self.assertEqual(mcp_registry.active_tools(), [],
                         "unpin_all left a schema injected, so the pins were not all cleared")

    def test_the_freed_figure_is_measured_from_the_schemas_dropped(self):
        sid = self._pinned()
        want = sum(tokens.estimate_tool_schema_tokens(mcp_registry.to_openai_schema(sid, t))
                   for t in mcp_registry.load()["servers"][sid]["tools"])
        res = mcp_registry.unpin_all(sid)
        self.assertEqual(res["tokens_freed"], want,
                         "the panel is about to quote this number back as a saving")

    def test_nothing_pinned_frees_nothing(self):
        sid = self._server("quiet", [("a_tool", "A thing")])
        res = mcp_registry.unpin_all(sid)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["unpinned"], 0)
        self.assertEqual(res["tokens_freed"], 0)

    def test_an_unknown_server_says_so_rather_than_passing_quietly(self):
        res = mcp_registry.unpin_all("nope")
        self.assertFalse(res["ok"])
        self.assertIn("nope", res["error"])

    def test_one_server_s_pins_do_not_move_another_s(self):
        a = self._pinned("alpha", 2)
        b = self._pinned("beta", 4)
        mcp_registry.unpin_all(a)
        self.assertEqual(len(mcp_registry.load()["servers"][b]["pinned"]), 4,
                         "unpin_all reached across into another server's pins")

    def test_the_audit_row_carries_the_count_and_the_cost(self):
        sid = self._pinned()
        res = mcp_registry.unpin_all(sid)
        rows = [r for r in mcp_registry.recent_audit() if r.get("event") == "tools_unpinned"]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["server"], sid)
        self.assertEqual(rows[0]["count"], res["unpinned"])
        self.assertEqual(rows[0]["tokens"], res["tokens_freed"])

    def test_the_route_is_wired(self):
        from fastapi.testclient import TestClient

        from backend.main import app
        sid = self._pinned()
        with TestClient(app) as c:
            res = c.post(f"/api/mcp/servers/{sid}/unpin_all").json()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["unpinned"], 3)


# â”€â”€ 6d. the set the model is actually handed â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestMcpOfferedToTheAgent(Isolated):
    """`tools_for` is the list of names a model can call this turn.

    Everything above tests the registry's own views of itself. The registry can
    report an empty `active_tools()` and the agent can still be handed the tool,
    because `tools_for` appends the MCP schemas *after* it has applied its own
    filters (agent.py:952 sits below the readonly pass at agent.py:900). So the
    on/off switch, the read-only contract and the per-server boundary each have to
    hold at that seam, not merely inside the registry.
    """

    def _server(self, sid, tools, **kw):
        res = mcp_registry.add_server({"id": sid, "command": "echo", "enabled": True, **kw})
        self.assertTrue(res["ok"], res)
        data = mcp_registry.load()
        data["servers"][sid]["tools"] = [{"name": n, "description": d} for n, d in tools]
        mcp_registry.save(data)
        return sid

    def _offered(self, **kw):
        return [t["function"]["name"] for t in agent.tools_for(**kw)]

    def _mcp_offered(self, **kw):
        return sorted(n for n in self._offered(**kw) if n.startswith("mcp__"))

    def test_a_toggled_off_server_contributes_no_tools_to_the_agent(self):
        a = self._server("alpha", [("read_thing", "Reads a thing")], pinned=["read_thing"])
        self._server("beta", [("write_thing", "Writes a thing")], pinned=["write_thing"])
        self.assertEqual(self._mcp_offered(),
                         ["mcp__alpha__read_thing", "mcp__beta__write_thing"])
        mcp_registry.update_server(a, {"enabled": False})
        self.assertEqual(self._mcp_offered(), ["mcp__beta__write_thing"],
                         "the switch took one server off the offered set, or took none")

    def test_the_off_switch_does_not_empty_the_helpers_it_still_owes(self):
        """`mcp_list_servers` and `mcp_search_tools` are how the model finds out a
        server exists at all; switching one off must not hide the others."""
        a = self._server("alpha", [("read_thing", "Reads a thing")], pinned=["read_thing"])
        mcp_registry.update_server(a, {"enabled": False})
        names = self._offered()
        for helper in ("mcp_list_servers", "mcp_search_tools"):
            self.assertIn(helper, names, f"{helper} vanished with the server")

    def test_discovered_but_inactive_stays_out_of_the_offered_set(self):
        self._server("alpha", [("read_thing", "Reads a thing")])
        self.assertEqual(self._mcp_offered(), [],
                         "a cached schema with nothing activated or pinned still cost tokens")

    def test_discovered_tools_stay_grouped_under_their_server(self):
        """Two servers may ship the same tool name. The registry row has to say
        whose it is, or the panel and the call route cannot tell them apart."""
        self._server("alpha", [("echo", "alpha's echo"), ("other", "alpha's other")])
        self._server("beta", [("echo", "beta's echo")])
        rows = mcp_registry.all_tools()
        groups = {}
        for row in rows:
            groups.setdefault(row["server_id"], []).append(row["key"])
        self.assertEqual(groups, {
            "alpha": ["alpha:echo", "alpha:other"],
            "beta": ["beta:echo"],
        }, "the rows a person sees as one list are not the rows they belong to")
        for row in rows:
            self.assertEqual(row["key"], f"{row['server_id']}:{row['name']}")
            self.assertTrue(row["fn_name"].startswith("mcp__"), row["fn_name"])
        # And the grouping survives activation: one server's key cannot arm the other.
        out = mcp_registry.activate(["beta:echo"], 2)
        self.assertEqual(out["activated"], ["beta:echo"])
        self.assertEqual([e["key"] for e in mcp_registry.active_tools()], ["beta:echo"])

    def test_a_read_only_agent_is_offered_no_direct_mcp_tool(self):
        """Read-only is a promise about side effects, and an MCP tool's side effect
        lives outside this machine, where no filter here can see it."""
        self._server("alpha", [("read_thing", "Reads a thing")], pinned=["read_thing"])
        self.assertEqual(self._mcp_offered(readonly=True), [],
                         "a read-only sub-agent was handed an external tool it cannot police")

    def test_a_read_only_agent_cannot_call_one_it_remembers(self):
        """Hiding the schema is not the guard: a model that saw the name in an
        earlier turn can still emit it, exactly as with `mcp_call`."""
        self._server("alpha", [("read_thing", "Reads a thing")], pinned=["read_thing"])
        out = {}
        list(agent.call_tool("mcp__alpha__read_thing", {}, {"readonly": True}, out))
        self.assertTrue(str(out["result"]).startswith("ERROR:"), out.get("result"))
        self.assertIn("read-only", out["result"])

    def test_the_read_only_still_offers_the_tools_it_can_answer_with(self):
        """Blocking the call must not cost the sub-agent its ability to report what
        is connected, which is what the two read-only helpers are for."""
        self._server("alpha", [("read_thing", "Reads a thing")], pinned=["read_thing"])
        names = self._offered(readonly=True)
        self.assertIn("mcp_list_servers", names)
        self.assertIn("mcp_search_tools", names)
        self.assertNotIn("mcp_call", names)


# â”€â”€ 7-8. Durable memory â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestMemoryStore(Isolated):
    def test_crud_and_token_estimate(self):
        added = memory_store.add("The user prefers tabs over spaces.",
                                 type="preference", confidence="high", pinned=True)
        self.assertTrue(added["ok"])
        mem = added["memory"]
        self.assertGreater(mem["token_estimate"], 0)

        edited = memory_store.update(mem["id"], content="The user prefers 4-space indents.")
        self.assertTrue(edited["ok"])
        self.assertIn("4-space", edited["memory"]["content"])

        rows = memory_store.list_memories(search="4-space")
        self.assertEqual(len(rows), 1)

        self.assertTrue(memory_store.delete(mem["id"])["ok"])
        self.assertEqual(memory_store.list_memories(), [])

    def test_recall_marks_usage(self):
        memory_store.add("Deploys happen from the release branch.", type="decision",
                         confidence="high")
        hits = memory_store.recall("release branch")
        self.assertTrue(hits)
        self.assertGreaterEqual(hits[0]["use_count"], 1)

    def test_budget_caps_startup_injection(self):
        for i in range(40):
            memory_store.add(f"Fact {i}: " + ("detail " * 3), type="project_fact",
                             confidence="high", pinned=True)
        # Two figures, two owners: the store selects on its own budget, and the
        # mode decides what a turn actually injects. stats() reports the second,
        # because a number about memory cost that ignores the mode is a number
        # describing an injection that will not happen.
        memory_store.set_budget(60)
        providers.save({"memory": {"mode": "explicit", "budget": 60}})
        selection = memory_store.startup_selection()
        self.assertLessEqual(selection["tokens"], 60)
        self.assertTrue(selection["used"], "some small memories should fit")
        stats = memory_store.stats()
        self.assertEqual(stats["mode"], "explicit")
        self.assertEqual(stats["budget"], 60)
        self.assertGreater(stats["excluded_by_budget"], 0)
        self.assertLessEqual(stats["startup_tokens"], 60)
        self.assertEqual(stats["startup_tokens"], memory_modes.startup()["tokens"])

    def test_stats_report_nothing_injected_while_memory_is_off(self):
        """The bug this closes: a full startup block reported for mode `off`."""
        memory_store.add("A note that would fit any budget.", type="preference",
                         confidence="high", pinned=True)
        memory_store.set_budget(120)
        providers.save({"memory": {"mode": "off", "budget": 120}})
        self.assertTrue(memory_store.startup_selection()["used"],
                        "the store selects on budget alone")
        stats = memory_store.stats()
        self.assertEqual(stats["mode"], "off")
        self.assertEqual(stats["startup_tokens"], 0)
        self.assertEqual(stats["excluded_by_budget"], 0)

    def test_oversized_memory_is_excluded_not_injected(self):
        # A single memory larger than the whole budget must not be injected.
        memory_store.add("x " * 400, type="project_fact", pinned=True)
        memory_store.set_budget(50)
        selection = memory_store.startup_selection()
        self.assertEqual(selection["used"], [])
        self.assertLessEqual(selection["tokens"], 50)

    def test_budget_zero_disables_injection(self):
        memory_store.add("Something important.", pinned=True)
        memory_store.set_budget(0)
        self.assertEqual(memory_store.startup_selection()["tokens"], 0)

    def test_hard_max_budget_without_override(self):
        memory_store.set_budget(99999)
        self.assertEqual(memory_store.budget(), memory_store.HARD_MAX_BUDGET)

    def test_disabled_memory_is_not_injected(self):
        added = memory_store.add("Transient note.", pinned=True)
        memory_store.update(added["memory"]["id"], enabled=False, pinned=False)
        self.assertEqual(memory_store.startup_selection()["used"], [])


# â”€â”€ 9. snapshots still work â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€class TestSnapshots(Isolated):
    def test_snapshot_and_restore(self):
        from backend import extras

        project = config.HOME / "proj"
        project.mkdir()
        (project / "a.txt").write_text("original", encoding="utf-8")

        made = extras.snapshot(str(project), "test")
        self.assertIn("snapshot", made)

        (project / "a.txt").write_text("changed", encoding="utf-8")
        self.assertEqual((project / "a.txt").read_text(encoding="utf-8"), "changed")

        index = extras.snapshot_index()
        self.assertTrue(index)
        self.assertEqual(index[0]["file_count"], 1)
        self.assertIn("a.txt", index[0]["files"])
        self.assertEqual(index[0]["label"], "test")

        restored = extras.restore(index[0]["name"], str(project))
        self.assertIn("restored", restored)
        self.assertEqual((project / "a.txt").read_text(encoding="utf-8"), "original")


# â”€â”€ 10. secrets never leak â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestSecretHygiene(Isolated):
    SECRET = "sk-do-not-leak-me-1234567890"

    def test_env_is_masked_in_api_and_audit(self):
        mcp_registry.add_server({
            "id": "leaky", "name": "Leaky", "command": sys.executable,
            "args": [str(FAKE_SERVER)], "enabled": True,
            "env": {"MY_API_KEY": self.SECRET, "PLAIN": "fine"},
        })
        listed = mcp_registry.list_servers_for("leaky")
        self.assertEqual(listed["env"]["MY_API_KEY"], "***")
        self.assertEqual(listed["env"]["PLAIN"], "fine")

        mcp_registry.start("leaky")           # writes an audit entry with env
        mcp_registry.call("leaky", "echo", {"text": "hi"})

        audit_path = config.HOME / "mcp_audit.jsonl"
        blob = audit_path.read_text(encoding="utf-8")
        self.assertNotIn(self.SECRET, blob)
        self.assertIn("server_started", blob)
        self.assertIn("tool_invoked", blob)

    def test_redact_helpers(self):
        from backend.mcp_client import redact, redact_env
        env = redact_env({"API_KEY": self.SECRET, "PATH": "/usr/bin"})
        self.assertEqual(env["API_KEY"], "***")
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertNotIn(self.SECRET, redact(f"token={self.SECRET}", [self.SECRET]))


# â”€â”€ metrics / dashboard â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class TestMetrics(unittest.TestCase):
    def test_bump_and_dashboard(self):
        rec = {}
        metrics.bump(rec, prompt_tokens=100, completion_tokens=20, saved_lazy_tools=500)
        dash = metrics.dashboard(rec, base_prompt_tokens=980, tools=2000,
                                 mcp_discovered=8000, memory_total=900, mcp_injected=0)
        self.assertEqual(dash["total_tokens"], 120)
        self.assertEqual(dash["saved_total"], 500)
        self.assertEqual(dash["full_context_baseline"], 980 + 2000 + 8000 + 900)
        self.assertGreater(dash["saved_by_discipline"], 0)


class TestSnapshotCompare(Isolated):
    def test_compare_reports_changed_added_removed(self):
        from backend import extras
        project = config.HOME / "proj"
        project.mkdir()
        (project / "keep.txt").write_text("same", encoding="utf-8")
        (project / "change.txt").write_text("before", encoding="utf-8")
        (project / "gone.txt").write_text("bye", encoding="utf-8")
        extras.snapshot(str(project), "base")
        name = extras.snapshot_index()[0]["name"]

        (project / "change.txt").write_text("after", encoding="utf-8")
        (project / "gone.txt").unlink()
        (project / "new.txt").write_text("hi", encoding="utf-8")

        res = extras.snapshot_compare(name, str(project))
        self.assertTrue(res["ok"], res)
        self.assertIn("change.txt", res["changed"])
        self.assertIn("new.txt", res["added"])
        self.assertIn("gone.txt", res["removed"])
        self.assertNotIn("keep.txt", res["changed"])

    def test_compare_identical_is_empty(self):
        from backend import extras
        project = config.HOME / "p2"
        project.mkdir()
        (project / "a.txt").write_text("x", encoding="utf-8")
        extras.snapshot(str(project))
        name = extras.snapshot_index()[0]["name"]
        self.assertEqual(extras.snapshot_compare(name, str(project))["count"], 0)

    def test_compare_unknown_snapshot(self):
        from backend import extras
        project = config.HOME / "p3"
        project.mkdir()
        self.assertFalse(extras.snapshot_compare("nope", str(project))["ok"])


class TestMcpHttpTransport(Isolated):
    def test_http_server_requires_an_endpoint_url(self):
        mcp_registry.add_server({"id": "h", "command": "not-a-url",
                                 "transport": "http", "enabled": True})
        out = mcp_registry.start("h")
        self.assertFalse(out["ok"])
        self.assertIn("http", out["error"].lower())

    def test_unreachable_endpoint_fails_gracefully(self):
        mcp_registry.add_server({"id": "h2", "command": "http://127.0.0.1:9/mcp",
                                 "transport": "http", "enabled": True, "timeout": 3})
        out = mcp_registry.start("h2")
        self.assertFalse(out["ok"])          # refused, but must not raise
        self.assertTrue(mcp_registry.status("h2")["error"])

    def test_headers_kept_and_masked(self):
        mcp_registry.add_server({"id": "h3", "command": "http://127.0.0.1:9/mcp",
                                 "transport": "http",
                                 "headers": {"Authorization": "Bearer sk-abcdef123456"}})
        row = mcp_registry.list_servers_for("h3")
        self.assertIn("Authorization", row["header_keys"])
        self.assertEqual(row["headers"]["Authorization"], "***")

    def test_url_credentials_masked(self):
        from backend.mcp_client import mask_url
        self.assertNotIn("supersecret", mask_url("https://supersecret@host/mcp"))


class TestProfiles(Isolated):
    def test_builtins_are_listed_with_costs(self):
        rows = {p["name"]: p for p in profiles.list_profiles()}
        for name in ("minimal", "default", "safe", "power-isolation",
                     "power-memory", "full"):
            self.assertIn(name, rows)
        self.assertNotIn("dsh", rows, "no profile is named after another harness")
        self.assertNotIn("hermes", rows, "no profile is named after another harness")
        self.assertTrue(rows["default"]["active"])
        self.assertFalse(rows["default"]["mcp_direct"])

    def test_legacy_names_still_resolve(self):
        for old, new in profiles.LEGACY_NAMES.items():
            self.assertIn(new, {p["name"] for p in profiles.list_profiles()})
            config.write_json(config.PROFILES_FILE, {"active": old, "profiles": {}})
            self.assertEqual(profiles.load()["active"], new)
            self.assertTrue(profiles.apply(old)["ok"])

    def test_minimal_narrows_the_tool_set(self):
        rows = {p["name"]: p for p in profiles.list_profiles()}
        self.assertEqual(rows["minimal"]["tool_count"], len(profiles.CORE_TOOLS))
        self.assertGreater(rows["default"]["tool_count"], rows["minimal"]["tool_count"])
        self.assertLess(rows["minimal"]["cost"]["total"], rows["default"]["cost"]["total"])

    def test_cost_ordering(self):
        rows = {p["name"]: p["cost"]["total"] for p in profiles.list_profiles()}
        self.assertLess(rows["minimal"], rows["default"])
        self.assertLessEqual(rows["default"], rows["full"])

    def test_every_profile_pays_for_the_base_prompt(self):
        for p in profiles.list_profiles():
            self.assertGreater(p["cost"]["prompt"], 0)
            self.assertGreaterEqual(p["cost"]["total"], p["cost"]["prompt"])

    def test_every_profile_declares_its_capabilities(self):
        from backend import providers
        for name, cfg in profiles.BUILTIN.items():
            caps = cfg.get("capabilities") or {}
            for kind in ("sandbox", "memory", "learning"):
                self.assertIn(kind, caps, f"{name} does not declare {kind}")
                self.assertIsNotNone(providers.get(caps[kind], kind),
                                     f"{name} names an unknown {kind} backend")

    def test_no_profile_enables_autonomous_learning(self):
        for name, cfg in profiles.BUILTIN.items():
            mode = (cfg.get("capabilities") or {}).get("learning")
            self.assertNotEqual(mode, "auto", f"{name} turns learning loose")
            self.assertNotEqual(mode, "auto-low-risk", f"{name} turns learning loose")

    def test_a_profile_applies_its_capabilities(self):
        profiles.apply("safe")
        caps = providers.load()
        self.assertEqual(caps["sandbox"]["backend"], "tacit-micro")
        self.assertEqual(caps["memory"]["mode"], "explicit")

    def test_every_profile_is_satisfiable_without_anything_external(self):
        """No profile may depend on a tool Tacit does not implement itself.

        This is the correction of direction: every capability a profile names is
        one Tacit provides. If a profile ever points at something external, this
        fails.
        """
        from backend import providers
        applied = {}
        for name, cfg in profiles.BUILTIN.items():
            for kind, wanted in (cfg.get("capabilities") or {}).items():
                got = providers.resolve(kind) if False else providers.get(wanted, kind)
                self.assertIsNotNone(got, f"{name} names an unknown {kind}: {wanted}")
                self.assertTrue(got["implemented"],
                                f"{name} wants {wanted}, which Tacit does not implement")
                self.assertTrue(got["available"],
                                f"{name} wants {wanted}, which needs something installed")
                applied[kind] = wanted
        # and applying the heaviest profile actually works, with nothing external
        res = profiles.apply("power-isolation")
        self.assertTrue(res["ok"])
        self.assertEqual(res["skipped"], [], "a standalone profile must not skip anything")

    def test_turning_memory_off_takes_the_memory_tools_away(self):
        """The mode, not a plugin, decides whether the agent has memory tools.

        `explicit` injects what you approved and retrieves nothing, so it gets
        the propose tool but not the recall tool; a tool that could only ever
        answer "not enabled" is not offered.
        """
        profiles.apply("safe")
        names = {t["function"]["name"] for t in agent.tools_for()}
        self.assertIn("memory_add", names)
        self.assertNotIn("memory_recall", names,
                         "explicit mode refuses retrieval, so recall is not offered")
        profiles.apply("power-memory")
        names = {t["function"]["name"] for t in agent.tools_for()}
        self.assertIn("memory_recall", names, "jit/full retrieve, so recall is offered")
        profiles.apply("default")
        names = {t["function"]["name"] for t in agent.tools_for()}
        self.assertNotIn("memory_add", names)
        self.assertNotIn("memory_recall", names)
        self.assertEqual(providers.load()["memory"]["mode"], "off")

    def test_applying_a_profile_is_recorded(self):
        from backend import audit
        profiles.apply("safe")
        self.assertIn("profile_applied", [e["event"] for e in audit.recent(5)])

    def test_apply_changes_memory_mode_and_budget(self):
        """Memory is a capability a profile sets, not a plugin it enables.

        The mode and the budget travel together in one write, and no bundle
        reaches for a plugin to get memory working, that coupling is what let
        the cost and the setting disagree about what memory was doing.
        """
        self.assertTrue(profiles.apply("safe")["ok"])
        mem = providers.load()["memory"]
        self.assertEqual(mem["mode"], "explicit")
        self.assertGreater(mem["budget"], 0)
        self.assertEqual(plugin_manager.collect_tools(), [],
                         "no profile enables a memory plugin: memory is built in")
        self.assertTrue(profiles.apply("default")["ok"])
        self.assertEqual(providers.load()["memory"]["mode"], "off")
        self.assertEqual(providers.load()["memory"]["budget"], 0)
        self.assertEqual(memory_store.budget(), 0)

    def test_unknown_profile_refused(self):
        self.assertFalse(profiles.apply("nope")["ok"])

    def test_capture_and_delete(self):
        plugin_manager.enable("task_list")
        made = profiles.capture("my setup", "My setup")
        self.assertTrue(made["ok"])
        self.assertEqual(made["name"], "my-setup")
        self.assertIn("my-setup", {p["name"] for p in profiles.list_profiles()})
        self.assertTrue(profiles.delete("my-setup")["ok"])
        self.assertNotIn("my-setup", {p["name"] for p in profiles.list_profiles()})

    def test_builtin_cannot_be_deleted_or_shadowed(self):
        self.assertFalse(profiles.delete("silent")["ok"])
        self.assertFalse(profiles.capture("silent")["ok"])

    def test_apply_minimal_disables_everything_else(self):
        profiles.apply("minimal")
        live = set(profiles.current()["tools"] or [])
        self.assertEqual(live, set(profiles.CORE_TOOLS))
        self.assertNotIn("browser", live)

    def test_switching_back_restores_every_tool(self):
        profiles.apply("minimal")
        profiles.apply("default")
        self.assertIsNone(profiles.current()["tools"])
        self.assertEqual(profiles.current()["tool_count"], len(agent.TOOLS))


class TestCommitIdentity(Isolated):
    """Commits must carry a real identity, never a placeholder."""

    def setUp(self):
        super().setUp()
        for key in ("TACIT_VCS_NAME", "TACIT_VCS_EMAIL"):
            os.environ.pop(key, None)

    def test_github_identity_uses_the_noreply_address(self):
        ident = vcs.github_identity("octocat")
        self.assertEqual(ident["name"], "octocat")
        self.assertEqual(ident["email"], "octocat@users.noreply.github.com")
        self.assertEqual(ident["source"], "github")
        self.assertIsNone(vcs.github_identity(""))

    def test_github_display_name_goes_on_the_commit(self):
        ident = vcs.github_identity("SebSilent", "Silent")
        self.assertEqual(ident["name"], "Silent")
        self.assertEqual(ident["email"], "SebSilent@users.noreply.github.com")
        self.assertEqual(ident["login"], "SebSilent")
        self.assertEqual(vcs.github_identity("SebSilent", "  ")["name"], "SebSilent")

    def test_save_identity_validates(self):
        self.assertIsNone(vcs.saved_identity())
        self.assertTrue(vcs.save_identity("Ada Lovelace", "ada@example.com")["ok"])
        self.assertEqual(vcs.saved_identity()["name"], "Ada Lovelace")
        self.assertEqual(vcs.saved_identity()["source"], "settings")
        self.assertFalse(vcs.save_identity("", "a@b.c")["ok"])
        self.assertFalse(vcs.save_identity("Ada", "not-an-email")["ok"])
        self.assertFalse(vcs.save_identity("Ada", "two words@x.y")["ok"])

    def test_env_identity(self):
        self.assertIsNone(vcs.env_identity())
        os.environ["TACIT_VCS_NAME"] = "Env User"
        os.environ["TACIT_VCS_EMAIL"] = "env@example.com"
        try:
            self.assertEqual(vcs.env_identity()["name"], "Env User")
            self.assertEqual(vcs.env_identity()["source"], "environment")
        finally:
            os.environ.pop("TACIT_VCS_NAME", None)
            os.environ.pop("TACIT_VCS_EMAIL", None)

    def _resolve(self, cwd=None):
        import asyncio
        from backend.routers import vcs as vcs_router
        return asyncio.run(vcs_router._commit_identity(cwd or str(config.HOME)))

    def test_defaults_to_tacit_and_never_blocks(self):
        ident, why = self._resolve()
        self.assertEqual(ident["source"], "tacit")
        self.assertEqual(ident["name"], "Tacit")
        self.assertEqual(ident["email"], "tacit@localhost")
        self.assertEqual(why, "")

    def test_the_default_comes_from_one_constant(self):
        self.assertEqual(vcs.default_identity(), vcs.DEFAULT_IDENTITY)
        self.assertEqual(vcs.DEFAULT_IDENTITY["name"], "Tacit")

    def test_a_choice_is_remembered_across_sessions(self):
        vcs.save_identity("Silent", "SebSilent@users.noreply.github.com")
        stored = config.read_json(config.PREFS_FILE, {})
        self.assertEqual(stored.get("vcsName"), "Silent")
        ident, _ = self._resolve()
        self.assertEqual(ident["name"], "Silent")
        self.assertEqual(ident["source"], "settings")

    def test_the_github_choice_also_persists(self):
        gh = vcs.github_identity("SebSilent", "Silent")
        self.assertTrue(vcs.save_identity(gh["name"], gh["email"])["ok"])
        ident, _ = self._resolve()
        self.assertEqual(ident["name"], "Silent")
        self.assertEqual(ident["email"], "SebSilent@users.noreply.github.com")

    def _with_repository(self, ident):
        from backend import vcs as vcs_mod
        original = vcs_mod.configured_identity
        vcs_mod.configured_identity = lambda cwd: ident
        return original

    def test_a_chosen_identity_wins_over_the_repository(self):
        from backend import vcs as vcs_mod
        vcs.save_identity("Chosen", "chosen@example.com")
        original = self._with_repository({"name": "Repo", "email": "repo@example.com",
                                          "source": "repository"})
        try:
            ident, _ = self._resolve()
        finally:
            vcs_mod.configured_identity = original
        self.assertEqual(ident["source"], "settings")
        self.assertEqual(ident["name"], "Chosen")

    def test_repository_config_is_used_when_nothing_is_chosen(self):
        from backend import vcs as vcs_mod
        original = self._with_repository({"name": "Repo", "email": "repo@example.com",
                                          "source": "repository"})
        try:
            ident, _ = self._resolve()
        finally:
            vcs_mod.configured_identity = original
        self.assertEqual(ident["source"], "repository")
        self.assertEqual(ident["name"], "Repo")

    def test_env_is_used_when_nothing_is_chosen(self):
        os.environ["TACIT_VCS_NAME"] = "Env User"
        os.environ["TACIT_VCS_EMAIL"] = "env@example.com"
        try:
            ident, _ = self._resolve()
            self.assertEqual(ident["source"], "environment")
        finally:
            os.environ.pop("TACIT_VCS_NAME", None)
            os.environ.pop("TACIT_VCS_EMAIL", None)

    def test_saved_settings_win_over_github(self):
        vcs.save_identity("Ada", "ada@example.com")
        ident, _ = self._resolve()
        self.assertEqual(ident["source"], "settings")
        self.assertEqual(ident["name"], "Ada")

    def test_the_placeholder_fallback_is_no_longer_hidden(self):
        import inspect
        from backend.routers import vcs as vcs_router
        self.assertNotIn('or "Tacit"', inspect.getsource(vcs_router))
        self.assertEqual(vcs.DEFAULT_IDENTITY["email"], "tacit@localhost")


class TestVersionControlPermission(Isolated):
    """Off for the agent by default, and the user can turn it on."""

    def setUp(self):
        super().setUp()
        config.save_prefs({"allowVersionControl": False})

    def test_off_by_default(self):
        config.save_prefs({"allowVersionControl": None})
        self.assertFalse(config.allow_vcs())

    def test_shell_tool_refuses_while_off(self):
        out = agent.t_run_shell("git status")
        self.assertIn("turned off", out)
        self.assertIn("Settings > Tools", out)

    def test_chained_commands_are_still_caught(self):
        self.assertIn("turned off", agent.t_run_shell("ls && git commit -m x"))
        self.assertIn("turned off", agent.t_run_shell("echo hi | git log"))

    def test_detection_is_unchanged_by_the_setting(self):
        """_blocked_shell stays a pure check; the gate is the preference."""
        self.assertTrue(agent._blocked_shell("git status"))
        config.save_prefs({"allowVersionControl": True})
        self.assertTrue(agent._blocked_shell("git status"))

    def test_the_setting_round_trips(self):
        self.assertFalse(config.allow_vcs())
        config.save_prefs({"allowVersionControl": True})
        self.assertTrue(config.allow_vcs())
        self.assertTrue(config.read_json(config.PREFS_FILE, {}).get("allowVersionControl"))

    def test_the_prompt_tracks_the_setting(self):
        from backend.ai import prompts

        config.save_prefs({"allowVersionControl": False})
        off = prompts.system_prompt(None, False, chat=False)
        self.assertIn("human action", off)

        config.save_prefs({"allowVersionControl": True})
        on = prompts.system_prompt(None, False, chat=False)
        self.assertIn("available to you", on)
        self.assertNotIn("human action", on)

    def test_the_prompt_stays_small_either_way(self):
        from backend.ai import prompts

        for allowed in (False, True):
            config.save_prefs({"allowVersionControl": allowed})
            size = len(prompts.system_prompt(None, False, chat=False))
            self.assertLess(size, 1350, f"prompt grew to {size} chars with allow={allowed}")


class TestDeliverGuaranteeSetting(Isolated):
    """On by default, and the user can turn it off.

    The README documents `TACIT_DELIVER_GUARANTEE=0` and `"deliverGuarantee": false`
    in prefs.json. The env var was always honoured; the preference had no switch in
    the interface, which is why this class exists.
    """

    def setUp(self):
        super().setUp()
        config.save_prefs({"deliverGuarantee": True})

    def test_on_by_default(self):
        config.save_prefs({"deliverGuarantee": None})
        self.assertTrue(config.deliver_guarantee())

    def test_the_setting_round_trips(self):
        self.assertTrue(config.deliver_guarantee())
        config.save_prefs({"deliverGuarantee": False})
        self.assertFalse(config.deliver_guarantee())
        self.assertFalse(config.read_json(config.PREFS_FILE, {}).get("deliverGuarantee"))
        config.save_prefs({"deliverGuarantee": True})
        self.assertTrue(config.deliver_guarantee())

    def test_env_var_outranks_the_preference(self):
        config.save_prefs({"deliverGuarantee": False})
        os.environ["TACIT_DELIVER_GUARANTEE"] = "1"
        try:
            self.assertTrue(config.deliver_guarantee())
        finally:
            os.environ.pop("TACIT_DELIVER_GUARANTEE", None)

    def test_the_loop_honours_the_switch(self):
        """Off means no salvage, no verify, no mid-turn demand."""
        import inspect
        from backend import agent as agent_mod
        from backend import policy as policy_mod
        # The loop is the gate; run_turn is the entry that guarantees its
        # memory commits (see _run_turn). The markers must live somewhere in
        # that pair, wherever the body function is named.
        source = inspect.getsource(agent_mod.run_turn) \
            + inspect.getsource(getattr(agent_mod, "_run_turn", agent_mod.run_turn))
        config.save_prefs({"deliverGuarantee": False})
        # The loop resolves the execution policy once per turn (P3.1) and gates
        # every guarantee path on that answer. For an interactive turn the
        # answer is this switch, unchanged; the autonomous and benchmark
        # policies force it in backend/policy.py.
        self.assertIn("policy_mod.deliver(", source)
        self.assertIn("guarantee and", source)
        self.assertFalse(policy_mod.deliver(policy_mod.INTERACTIVE))

    def test_the_router_round_trips(self):
        import asyncio
        from backend.routers import api as api_router

        class FakeRequest:
            @staticmethod
            async def json():
                return {"deliver_guarantee": False}

        async def call():
            got = await api_router.get_deliver_guarantee()
            self.assertTrue(got["deliver_guarantee"])
            await api_router.set_deliver_guarantee(FakeRequest())
            return await api_router.get_deliver_guarantee()

        got = asyncio.run(call())
        self.assertFalse(got["deliver_guarantee"])


class TestTurnSoundSetting(Isolated):
    """On by default, and silencing it is meant to last.

    the deleted plan item 6 asks for an end-of-turn chime and a Settings > General toggle that
    is "persisted, default on", and defines done as the toggle silencing it
    everywhere and surviving a reload. Two claims matter beyond the round-trip:
    the preference lives on the *server*, so "survives a reload" has to be
    demonstrated against the file on disk, and the browser must ask the server
    before it makes a noise rather than chime on a stale default. What no test
    can reach is the sound itself: that a finishing turn is audible, including
    from a background tab, is a pair of ears' work.
    """

    def test_on_by_default(self):
        self.assertTrue(config.turn_sound())
        self.assertIsNone(config.prefs().get("turnSound"),
                          "absent means on, and nothing had to be written to say so")

    def test_the_setting_round_trips(self):
        config.save_prefs({"turnSound": False})
        self.assertFalse(config.turn_sound())
        self.assertFalse(config.read_json(config.PREFS_FILE, {}).get("turnSound"))
        config.save_prefs({"turnSound": True})
        self.assertTrue(config.turn_sound())

    def test_a_reload_reads_the_disk_not_a_memory_of_the_click(self):
        """What "persists across reload" means on the server side.

        prefs() keeps no memo, so the file is the only truth. Writing it behind
        save_prefs' back is the test: a cached copy would answer with the old
        value, and a page reloaded after silencing would still chime.
        """
        for want in (False, True):
            config.write_json(config.PREFS_FILE, {**config.prefs(), "turnSound": want})
            self.assertEqual(config.turn_sound(), want)

    def test_the_router_round_trips(self):
        import asyncio
        from backend.routers import api as api_router

        class FakeRequest:
            payload = {"turn_sound": False}

            @staticmethod
            async def json():
                return FakeRequest.payload

        async def call():
            self.assertTrue((await api_router.get_sound())["turn_sound"])
            FakeRequest.payload = {"turn_sound": False}
            await api_router.set_sound(FakeRequest())
            off = await api_router.get_sound()
            FakeRequest.payload = {"turn_sound": True}
            await api_router.set_sound(FakeRequest())
            return off, await api_router.get_sound()

        off, on = asyncio.run(call())
        self.assertFalse(off["turn_sound"], "the POST took effect without a restart")
        self.assertTrue(on["turn_sound"])

    def test_the_browser_asks_the_server_before_it_chimes(self):
        """The gate is the server's answer; the switch posts to the same route."""
        root = Path(__file__).resolve().parent.parent
        app = (root / "static" / "app.js").read_text(encoding="utf-8")
        plat = (root / "static" / "platform.js").read_text(encoding="utf-8")
        self.assertIn("fetch('/api/harness/sound')", app)
        self.assertIn("if (!turnSoundOn) return;", app,
                      "chime() bails on the preference, so off really is silent")
        self.assertIn("await loadSoundPref()", app,
                      "fetched at boot, before any turn could end")
        self.assertIn("refreshSoundPref: () => loadSoundPref()", app,
                      "an open page re-reads the switch instead of keeping its old answer")
        self.assertIn("post('/api/harness/sound', { turn_sound: enable })", plat)


    # â”€â”€ the second switch, and the merge that keeps the first one honest â”€â”€

    def _post_sound(self, payload):
        """Call the real route the way the panel does; one key at a time."""
        import asyncio
        from backend.routers import api as api_router

        class FakeRequest:
            def __init__(self, body):
                self._body = body

            async def json(self):
                return self._body

        return asyncio.run(api_router.set_sound(FakeRequest(payload)))

    def test_alerts_are_off_until_a_person_asks(self):
        self.assertFalse(config.alert_sound())
        self.assertIsNone(config.prefs().get("alertSound"),
                          "absent means off, and nothing had to be written to say so")

    def test_setting_one_switch_does_not_silence_the_other(self):
        """The bug the per-key merge exists for. The panel's two switches post on
        their own, so a handler that rebuilt the whole prefs dict from one field,
        as this route once did, would turn the master back on every time someone
        enabled an alert, or silence the alerts on every master click."""
        self._post_sound({"turn_sound": False})
        out = self._post_sound({"alert_sound": True})
        self.assertTrue(out["alert_sound"])
        self.assertFalse(out["turn_sound"], "enabling alerts re-armed the master")
        out = self._post_sound({"turn_sound": True})
        self.assertTrue(out["turn_sound"])
        self.assertTrue(out["alert_sound"], "using the master silenced the alerts")

    def test_only_the_key_a_person_clicked_reaches_disk(self):
        self._post_sound({"alert_sound": True})
        stored = config.read_json(config.PREFS_FILE, {})
        self.assertIs(stored["alertSound"], True)
        self.assertNotIn("turnSound", stored,
                         "a switch nobody touched must not be defaulted into the file")

    def test_an_empty_post_changes_nothing(self):
        before = dict(config.prefs())
        out = self._post_sound({})
        self.assertEqual(config.prefs(), before, "an unrelated POST wrote prefs")
        self.assertTrue(out["turn_sound"])
        self.assertFalse(out["alert_sound"])

    @staticmethod
    def _branch(app, name):
        """One case of the socket's switch, so a guard can pin a call to the branch
        that owns it instead of trusting that a substring is unique."""
        start = app.index(f"case '{name}':")
        return app[start:app.index("break;", start)]

    def test_the_two_new_sounds_hang_on_the_alert_switch(self):
        """Text can pin the wiring, not the noise: which events chime, and behind
        which switch. Whether a person can tell a tick from a warn is ears' work,
        and the tick firing once per launched cycle is the gate's own test."""
        root = Path(__file__).resolve().parent.parent
        app = (root / "static" / "app.js").read_text(encoding="utf-8")
        plat = (root / "static" / "platform.js").read_text(encoding="utf-8")
        self.assertIn("const ALERT_KINDS = new Set(['warn', 'tick']);", app)
        self.assertIn("if (ALERT_KINDS.has(kind) && !alertSoundOn) return;", app)
        self.assertIn("alertSoundOn = d.alert_sound === true;", app,
                      "silent unless the server says on")
        self.assertIn("chime('warn')", self._branch(app, "notify"))
        self.assertIn("chime('tick')", self._branch(app, "autonomy_cycle"),
                      "the tick is the cycle's own event, not a turn epilogue's")
        # `toast(` and not `toast`: this branch's own comment says "Deliberately no
        # toast", so the bare word matches prose and the guard fails on a correct file.
        self.assertNotIn("toast(", self._branch(app, "autonomy_cycle"),
                         "a loop that runs for hours must not paint a banner per cycle")
        self.assertIn("post('/api/harness/sound', { alert_sound: enable })", plat)


class TestSavedFolders(Isolated):
    """Folders that have been used are remembered, and can be forgotten."""

    BS = chr(92)

    def test_empty_to_begin_with(self):
        self.assertEqual(folders.list_folders(), [])

    def test_most_recent_first(self):
        folders.add("C:/Projects/one")
        folders.add("C:/Projects/two")
        self.assertEqual([r["name"] for r in folders.list_folders()], ["two", "one"])

    def test_re_adding_moves_up_without_duplicating(self):
        folders.add("C:/a")
        folders.add("C:/b")
        folders.add("C:/a")
        rows = folders.list_folders()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["name"], "a")

    def test_the_same_folder_in_another_style_is_the_same_folder(self):
        folders.add("C:/Projects/Tacit")
        folders.add("C:" + self.BS + "Projects" + self.BS + "Tacit" + self.BS)
        self.assertEqual(len(folders.list_folders()), 1, folders.list_folders())

    def test_remove(self):
        folders.add("C:/keep")
        folders.add("C:/drop")
        res = folders.remove("C:/drop")
        self.assertTrue(res["ok"])
        self.assertEqual([r["name"] for r in folders.list_folders()], ["keep"])

    def test_remove_accepts_a_different_separator_style(self):
        folders.add("C:/Projects/Tacit")
        res = folders.remove("C:" + self.BS + "Projects" + self.BS + "Tacit")
        self.assertTrue(res["ok"], res)
        self.assertEqual(folders.list_folders(), [])

    def test_removing_something_absent_is_reported(self):
        self.assertFalse(folders.remove("C:/never")["ok"])

    def test_blank_is_rejected(self):
        self.assertFalse(folders.add("   ")["ok"])
        self.assertEqual(folders.list_folders(), [])

    def test_the_list_is_capped(self):
        for i in range(folders.MAX + 8):
            folders.add(f"C:/x/{i}")
        self.assertEqual(len(folders.list_folders()), folders.MAX)

    def test_it_survives_a_reload(self):
        folders.add("C:/Projects/Tacit")
        on_disk = config.read_json(config.FOLDERS_FILE, [])
        self.assertEqual(len(on_disk), 1)
        self.assertEqual(folders.list_folders()[0]["path"].replace(chr(92), "/"),
                         "C:/Projects/Tacit")

    def test_endpoints(self):
        import asyncio
        from backend.routers import api

        class Req:
            def __init__(self, body):
                self._body = body

            async def json(self):
                return self._body

        added = asyncio.run(api.remember_folder(Req({"path": "C:/Projects/Tacit"})))
        self.assertTrue(added["ok"])
        self.assertTrue(asyncio.run(api.list_folders())["folders"])
        gone = asyncio.run(api.forget_folder(Req({"path": "C:/Projects/Tacit"})))
        self.assertTrue(gone["ok"])
        self.assertEqual(asyncio.run(api.list_folders())["folders"], [])


class TestAssistant(Isolated):
    """A per-session side conversation the main agent never sees."""

    def _rec(self):
        return {"id": "s1", "title": "Build a game", "project": "C:/x", "model": "p/m",
                "mode": "agent",
                "messages": [
                    {"role": "user", "content": "make snake"},
                    {"role": "assistant", "content": "done"},
                    {"role": "user", "content": "add score"},
                    {"role": "assistant", "content": "added"},
                ]}

    def test_defaults(self):
        cfg = assistant.settings_of({})
        self.assertTrue(cfg["include_user"])
        self.assertTrue(cfg["include_assistant"])
        self.assertFalse(cfg["tools"], "tool access must be opt-in")
        self.assertEqual(cfg["turns"], assistant.DEFAULTS["turns"])

    def test_settings_round_trip_and_clamp(self):
        rec = {}
        assistant.save_settings(rec, {"tools": True, "turns": 999})
        cfg = assistant.settings_of(rec)
        self.assertTrue(cfg["tools"])
        self.assertLessEqual(cfg["turns"], 200)
        assistant.save_settings(rec, {"turns": 0})
        self.assertGreaterEqual(assistant.settings_of(rec)["turns"], 1)

    def test_digest_respects_the_toggles(self):
        rec = self._rec()
        self.assertIn("make snake", assistant.digest(rec))
        self.assertIn("added", assistant.digest(rec))

        no_user = assistant.digest(rec, {**assistant.DEFAULTS, "include_user": False})
        self.assertNotIn("make snake", no_user)
        self.assertIn("added", no_user)

        no_reply = assistant.digest(rec, {**assistant.DEFAULTS, "include_assistant": False})
        self.assertIn("make snake", no_reply)
        self.assertNotIn("added", no_reply)

        no_meta = assistant.digest(rec, {**assistant.DEFAULTS, "include_meta": False})
        self.assertNotIn("[session]", no_meta)

    def test_digest_respects_the_turn_limit(self):
        rec = self._rec()
        one = assistant.digest(rec, {**assistant.DEFAULTS, "turns": 1})
        self.assertIn("add score", one)
        self.assertNotIn("make snake", one)

    def test_preview_costs_it_out(self):
        rec = self._rec()
        cheap = assistant.preview(rec)
        rich = assistant.preview(rec, {**assistant.DEFAULTS, "tools": True})
        self.assertEqual(cheap["tokens"]["tools"], 0)
        self.assertGreater(rich["tokens"]["tools"], 0)
        self.assertGreater(rich["tokens"]["total"], cheap["tokens"]["total"])
        self.assertEqual(cheap["turns"], 2)

    def test_preview_prices_the_instruction_that_is_actually_sent(self):
        """The panel's row must equal the string on the wire.

        It used to price PERSONA alone while system_prompt sent persona +
        capability clause + task contract, so the number understated its own
        promise. The row is priced from instruction_block, and the capability
        clause is config-derived, so the two configurations must differ.
        """
        rec = self._rec()
        for tools in (False, True):
            cfg = {**assistant.DEFAULTS, "tools": tools}
            with self.subTest(tools=tools):
                self.assertEqual(
                    assistant.preview(rec, cfg)["tokens"]["persona"],
                    tokens.estimate_tokens(assistant.instruction_block(rec, cfg)))
                self.assertIn(assistant.persona_block(cfg),
                              assistant.system_prompt(rec, cfg))
        self.assertNotEqual(
            assistant.preview(rec)["tokens"]["persona"],
            assistant.preview(rec, {**assistant.DEFAULTS, "tools": True})["tokens"]["persona"])

    def test_the_capability_clause_matches_what_the_request_arms(self):
        """The contradiction this replaced: told it cannot act while tools are sent."""
        rec = self._rec()
        off = assistant.system_prompt(rec, dict(assistant.DEFAULTS))
        on = assistant.system_prompt(rec, {**assistant.DEFAULTS, "tools": True})
        self.assertIn("You cannot take actions.", off)
        self.assertNotIn("You cannot take actions.", on)
        self.assertIn("You may read files there", on)
        self.assertNotIn("You may read files there", off)

    def test_a_swap_of_the_two_contracts_fails(self):
        """PLAN item 1's Done-when, as a plant.

        Markers, not real text: the point is that the MODE picks the contract, so
        exchanging the two branches in task_block must break this regardless of
        what either prompt says. Restored with addCleanup so a failure cannot leak
        the patched constants into the rest of the suite.
        """
        chat = self._rec()
        auto = self._rec()
        auto[assistant.AUTONOMY_FIELD] = {"enabled": True}
        cfg = dict(assistant.DEFAULTS)
        # Capture BEFORE patching. The first draft of this test registered the
        # second pair of cleanups after the patch, which captured MARK-* and
        # would have restored those over the real constants; a leak into every
        # later test in the process.
        real_chat, real_auto = assistant.CHAT_TASK, assistant.AUTONOMY_PERSONA
        self.addCleanup(setattr, assistant, "CHAT_TASK", real_chat)
        self.addCleanup(setattr, assistant, "AUTONOMY_PERSONA", real_auto)
        assistant.CHAT_TASK = "MARK-CONVERSATIONAL"
        assistant.AUTONOMY_PERSONA = "MARK-AUTONOMOUS"
        self.assertIn("MARK-CONVERSATIONAL", assistant.system_prompt(chat, cfg))
        self.assertNotIn("MARK-AUTONOMOUS", assistant.system_prompt(chat, cfg))
        self.assertIn("MARK-AUTONOMOUS", assistant.system_prompt(auto, cfg))
        self.assertNotIn("MARK-CONVERSATIONAL", assistant.system_prompt(auto, cfg))
        # The constants must be genuinely different, or the assertions above
        # would pass on two copies of one string.
        self.assertNotEqual(real_chat, real_auto)
        self.assertNotIn(real_chat, real_auto)
        self.assertNotIn(real_auto, real_chat)

    def test_model_defaults_to_the_session(self):
        rec = self._rec()
        self.assertEqual(assistant.settings_of(rec)["model"], "")
        self.assertEqual(assistant.resolve_model(rec), "p/m")
        self.assertEqual(assistant.preview(rec)["resolved_model"], "p/m")

    def test_a_different_model_can_be_chosen(self):
        rec = self._rec()
        assistant.save_settings(rec, {"model": "other/cheap"})
        self.assertEqual(assistant.resolve_model(rec), "other/cheap")
        self.assertEqual(assistant.preview(rec)["resolved_model"], "other/cheap")
        # and switching back to "same as session" restores the fallback
        assistant.save_settings(rec, {"model": ""})
        self.assertEqual(assistant.resolve_model(rec), "p/m")

    def test_thinking_follows_the_session_until_overridden(self):
        rec = self._rec()
        rec["thinking"] = "low"
        self.assertEqual(assistant.resolve_thinking(rec), "low")
        assistant.save_settings(rec, {"thinking": "high"})
        self.assertEqual(assistant.resolve_thinking(rec), "high")
        self.assertEqual(assistant.preview(rec)["resolved_thinking"], "high")

    def test_model_and_thinking_do_not_affect_the_token_cost(self):
        rec = self._rec()
        cheap = assistant.preview(rec)["tokens"]["total"]
        assistant.save_settings(rec, {"model": "other/cheap", "thinking": "max"})
        self.assertEqual(assistant.preview(rec)["tokens"]["total"], cheap)

    def test_tools_are_read_only(self):
        names = {t["function"]["name"] for t in assistant.read_tools()}
        for blocked in ("write_file", "edit_file", "run_shell", "bg_start"):
            self.assertNotIn(blocked, names)
        self.assertIn("read_file", names)

    def test_a_write_tool_is_refused_even_if_asked(self):
        out = assistant._run_read_tool("write_file", {"path": "x", "content": "y"}, self._rec())
        self.assertIn("read-only", out)

    def test_the_agent_never_sees_the_assistant(self):
        from backend import session_runtime

        rec = self._rec()
        assistant.append(rec, "user", "SECRET ASSISTANT NOTE")
        assistant.append(rec, "assistant", "SECRET ASSISTANT REPLY")

        history = session_runtime._history(rec)
        blob = " ".join(m.get("content") or "" for m in history)
        self.assertNotIn("SECRET", blob)
        # ...while the assistant can still read the session itself
        self.assertIn("make snake", assistant.digest(rec))

    def test_clear_only_removes_the_side_conversation(self):
        rec = self._rec()
        assistant.append(rec, "user", "hi")
        assistant.clear(rec)
        self.assertEqual(rec.get("assistant"), [])
        self.assertEqual(len(rec["messages"]), 4, "the session itself must be untouched")

    def test_it_lives_in_the_session_record(self):
        rec = self._rec()
        assistant.append(rec, "user", "remember me")
        self.assertIn("assistant", rec)
        self.assertEqual(rec["assistant"][0]["content"], "remember me")


class TestAssistantRounds(Isolated):
    """The Assistant's own step budget, and the answer it has to arrive at.

    With its tools armed the side pane is a read-only agent, and it used to be
    capped at six rounds by a constant nobody could raise, with nothing said to
    the model about it. Two failures came out of that, and they are the same
    failure: a reply that stopped on a tool result with no answer after it, and a
    harness that read the silence as the Assistant approving the run.
    """

    def _rec(self, tools=True):
        return {"id": "s1", "title": "t", "project": None, "model": "p/m", "mode": "agent",
                "messages": [{"role": "user", "content": "make it work"},
                             {"role": "assistant", "content": "done"}],
                "assistantSettings": dict(assistant.DEFAULTS, tools=tools)}

    def _script(self, rounds):
        """Point stream_chat at a scripted list of rounds, recording each call.

        `seen` is what makes the assertions honest: it holds the messages and the
        tool schemas of every round, so a test can ask what the model was told and
        whether the closing round really had nothing armed.
        """
        seen = []
        queue = list(rounds)

        def fake(messages, ref=None, tools=None, reasoning_effort=None, **kw):
            seen.append({"messages": messages, "tools": tools})
            events = queue.pop(0) if queue else [{"type": "text", "delta": "late answer"}]
            if isinstance(events, Exception):
                raise events
            return iter(events)

        orig_stream, orig_tool = assistant.engine.stream_chat, assistant._run_read_tool
        assistant.engine.stream_chat = fake
        assistant._run_read_tool = lambda name, args, rec: "the file contents"
        self.addCleanup(setattr, assistant.engine, "stream_chat", orig_stream)
        self.addCleanup(setattr, assistant, "_run_read_tool", orig_tool)
        return seen

    @staticmethod
    def _read(cid="c1"):
        return [{"type": "text", "delta": "let me look"},
                {"type": "tool_calls", "calls": [
                    {"id": cid, "name": "read_file", "arguments": '{"path": "a.py"}'}]}]

    @staticmethod
    def _say(text):
        return [{"type": "text", "delta": text}]

    def _run(self, rec, rounds, **kw):
        seen = self._script(rounds)
        trace = []
        events = list(assistant.run_turn(rec, "what now?", trace=trace, **kw))
        return events, trace, seen

    def test_the_budget_follows_the_switch_that_arms_tools(self):
        bare = assistant.step_budget(dict(assistant.DEFAULTS))
        armed = assistant.step_budget({**assistant.DEFAULTS, "tools": True})
        self.assertEqual(bare, assistant.BARE_ROUNDS,
                         "a reply with nothing armed cannot spend rounds")
        self.assertEqual(armed, config.assistant_steps())
        self.assertGreater(armed, 6, "six rounds is what the tool-using pane died at")

    def test_a_reply_that_keeps_reading_still_ends_with_an_answer(self):
        """Out of rounds is not out of reply: one tool-less round writes the answer."""
        rec = self._rec()
        rounds = [self._read(f"c{i}") for i in range(config.assistant_steps())]
        events, trace, seen = self._run(rec, rounds + [self._say("Here: the parser is fine.")])
        done = [e for e in events if e["type"] == "done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["status"], "closed",
                         "the truncation has to be reported, not hidden")
        self.assertIsNone(seen[-1]["tools"], "the closing round arms nothing")
        self.assertEqual(trace[-1]["text"], "Here: the parser is fine.")
        self.assertEqual(trace[-1]["tools"], [])

    def test_the_model_is_told_how_many_rounds_are_left(self):
        """It is not enough to give the pane more rope; the reply has to know its length."""
        def notes(call):
            return [m["content"] for m in call["messages"]
                    if m.get("role") == "system" and "rounds left in this reply"
                    in str(m.get("content"))]

        rec = self._rec()
        events, _trace, seen = self._run(
            rec, [self._read("c1"), self._read("c2"), self._say("done thinking")], max_steps=4)
        self.assertEqual(notes(seen[0]) + notes(seen[1]), [],
                         "a reply with most of its budget left pays for no warning")
        self.assertIn("2 of 4", notes(seen[2])[0],
                      "the round that could still be the last one says so")
        self.assertEqual([e["status"] for e in events if e["type"] == "done"], ["answered"])

    def test_a_failed_reply_says_so_instead_of_looking_like_a_shrug(self):
        rec = self._rec()
        events, _trace, _seen = self._run(
            rec, [assistant.engine.EngineError("provider went away")])
        done = [e for e in events if e["type"] == "done"]
        self.assertEqual(done[0]["status"], "error")
        self.assertTrue([e for e in events if e["type"] == "error"])

    def test_a_clean_reply_needs_no_closing_round(self):
        rec = self._rec()
        events, _trace, seen = self._run(rec, [self._say("```\nCONTINUE\n```")])
        self.assertEqual([e["status"] for e in events if e["type"] == "done"], ["answered"])
        self.assertEqual(len(seen), 1, "an answer that arrived must not be asked for again")

    def test_the_budget_is_stated_in_the_instruction_it_is_priced_with(self):
        """What the model is told about its own rounds is part of the standing
        instruction, so the cost panel has to be counting the same string."""
        rec = self._rec()
        cfg = {**assistant.DEFAULTS, "tools": True}
        prompt = assistant.system_prompt(rec, cfg)
        self.assertIn(str(config.assistant_steps()), prompt)
        self.assertEqual(assistant.preview(rec, cfg)["tokens"]["persona"],
                         tokens.estimate_tokens(assistant.instruction_block(rec, cfg)))
        self.assertNotIn("rounds of tool calls",
                         assistant.system_prompt(rec, dict(assistant.DEFAULTS)),
                         "a pane with nothing armed is not promised rounds")


class TestSessionSummaries(Isolated):
    """Long-term memory: a whole session becomes one recallable note."""

    def setUp(self):
        super().setUp()
        from backend.routers import memory as mem
        self.mem = mem
        self._orig_chat = mem.engine.chat
        mem.engine.chat = lambda messages, ref=None: (
            "Goal: add a flag\nDid: added it\nDecided: kept it simple\nOpen: none")
        self.rec = store.create(title="Add a flag")
        store.append(self.rec, "user", "please add a --verbose flag")
        store.append(self.rec, "assistant", "added it to main.py")
        store.save(self.rec)

    def tearDown(self):
        self.mem.engine.chat = self._orig_chat
        super().tearDown()

    class Req:
        def __init__(self, body):
            self._b = body

        async def json(self):
            return self._b

    def _call(self, body):
        import asyncio
        res = asyncio.run(self.mem.summarise(self.Req(body)))
        return json.loads(res.body) if hasattr(res, "body") else res

    def test_a_preview_saves_nothing(self):
        from backend import memory_store as ms
        got = self._call({"sid": self.rec["id"]})
        self.assertTrue(got["ok"])
        self.assertFalse(got["saved"])
        self.assertIn("Goal", got["summary"])
        self.assertGreater(got["tokens"], 0)
        self.assertEqual(ms.list_memories(), [], "a preview must not write")

    def test_saving_carries_the_session_it_came_from(self):
        from backend import memory_store as ms
        got = self._call({"sid": self.rec["id"], "save": True})
        self.assertTrue(got["saved"])
        rows = ms.list_memories()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_session"], f"session:{self.rec['id']}")
        self.assertIn("session summary", rows[0]["reason"])
        self.assertIn("Goal", rows[0]["content"])

    def test_a_supplied_summary_is_not_regenerated(self):
        got = self._call({"sid": self.rec["id"], "text": "my own words"})
        self.assertEqual(got["summary"], "my own words")

    def test_an_unknown_session_is_refused(self):
        for bad in ("", "nope"):
            got = self._call({"sid": bad})
            self.assertFalse(got["ok"])

    def test_a_session_with_no_content_is_refused(self):
        empty = store.create(title="Empty")
        self.assertFalse(self._call({"sid": empty["id"]})["ok"])

    def test_a_summary_can_expire(self):
        from backend import memory_store as ms
        got = self._call({"sid": self.rec["id"], "save": True, "ttl_days": 7})
        self.assertTrue(got["saved"])
        self.assertGreater(ms.get(got["memory"]["id"])["expires_at"], 0)


class TestSessionCreationRule(Isolated):
    """A session exists because the user asked for one, never because a page loaded.

    The interface opens a socket on every page load, and that socket used to
    create a session for whatever id it was handed. One reload could therefore
    add a session, and a sync could add every local one at once.
    """

    def test_a_sync_never_creates_an_unknown_session(self):
        store.merge({"sessions": [{"id": "never-seen", "title": "ghost",
                                   "messages": [{"role": "user", "content": "hi"}]}]})
        self.assertEqual(store.index(), [])
        self.assertIsNone(store.get("never-seen"))

    def test_a_sync_still_updates_a_known_session(self):
        rec = store.create(title="real")
        store.merge({"sessions": [{"id": rec["id"], "title": "renamed",
                                   "messages": [{"role": "user", "content": "hello"}]}]})
        after = store.get(rec["id"])
        self.assertEqual(after["title"], "renamed")
        self.assertEqual(len(after["messages"]), 1)

    def test_a_sync_cannot_inflate_the_list(self):
        before = len(store.index())
        store.merge({"sessions": [{"id": f"ghost-{i}", "title": "g"} for i in range(40)]})
        self.assertEqual(len(store.index()), before)

    def test_an_empty_registry_creates_nothing(self):
        reg = store.registry()
        self.assertEqual(reg["sessions"], [])
        self.assertEqual(reg["active"], "")
        self.assertEqual(store.index(), [])

    def test_a_client_may_name_the_id_it_asked_for(self):
        rec = store.create(title="mine", sid="chosen-id")
        self.assertEqual(rec["id"], "chosen-id")
        self.assertIsNotNone(store.get("chosen-id"))

    def test_creating_the_same_id_twice_is_harmless(self):
        first = store.create(title="one", sid="dup")
        second = store.create(title="two", sid="dup")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["title"], "one")   # the original is kept
        self.assertEqual(len(store.index()), 1)

    def test_the_socket_refuses_an_unknown_id(self):
        """Only an explicit create request may bring a session into being."""
        from pathlib import Path as _P
        src = (_P(__file__).parent.parent / "backend/routers/chat.py").read_text(
            encoding="utf-8")
        self.assertIn('q.get("create") != "1"', src)
        self.assertIn("unknown session", src)
        # the old unconditional creation must be gone
        self.assertNotIn('rec = store.create(title=q.get("name") or "New session",\n'
                         '                           model=q.get("model") or "",',
                         src.split('q.get("create")')[0].split("rec = store.get(sid)")[-1])

    def test_the_browser_only_asks_for_one_when_told_to(self):
        from pathlib import Path as _P
        base = _P(__file__).parent.parent
        js = (base / "static/app.js").read_text(encoding="utf-8")
        # create=1 is gated. It rides on a session the New-session button just
        # made, and on the single re-attach after the server answered 4404. It
        # must never ride an ordinary connection, or any stale id could put a
        # row in the store.
        #
        # The builder lives in static/transport.js, so the gate is asserted where it
        # now is - and app.js is pinned to go through it rather than keep a second
        # copy that could diverge.
        wire = (base / "static/transport.js").read_text(encoding="utf-8")
        self.assertIn("(s._new || s._adopt) ? '&create=1' : ''", wire)
        self.assertIn("window.TacitTransport.wsUrl(s)", js)
        # adoption is one-shot per session, so a refusal cannot re-create the
        # same row on every retry
        self.assertIn("if (!s._adopted)", js)
        self.assertIn("s._adopted = true", js)
        # and the second refusal stops instead of reconnecting forever
        self.assertIn("could not be restored", js)
        # a real disconnect must still retry: the server restarts constantly
        self.assertIn("disconnected. Retrying", js)
        # no boot-time creation may remain
        self.assertNotIn("if (!sessions.length) newSession(true)", js)

    def test_storage_paths_follow_the_config(self):
        """A frozen path at import time is how the index escaped its directory."""
        from pathlib import Path as _P
        src = (_P(__file__).parent.parent / "backend/store.py").read_text(encoding="utf-8")
        self.assertIn("def _index_path", src)
        self.assertNotIn("INDEX = config.", src)
        moved = config.SESSIONS_DIR
        self.assertEqual(store._index_path(), moved / "index.json")


class TestTurnHistory(Isolated):
    """A turn's tool calls must survive into the next turn's context.

    They used to be thrown away: a whole multi-step turn was flattened into one
    string of narration, so on the next turn the agent could not see anything it
    had done and would begin the same work again.
    """

    def _scripted(self):
        first = [
            {"type": "text", "delta": "first I look"},
            {"type": "reason", "delta": "let me inspect"},
            {"type": "tool_calls", "calls": [
                {"id": "a", "name": "list_files", "arguments": '{"path": "."}'}]},
            {"type": "done", "model": None},
        ]
        second = [
            {"type": "text", "delta": "now I am done"},
            {"type": "done", "finish": "stop", "model": None},
        ]
        turns = iter([first, second])
        return lambda *a, **k: iter(next(turns))

    def _trace(self):
        from backend import agent
        orig = agent.engine.stream_chat
        trace = []
        agent.engine.stream_chat = self._scripted()
        try:
            list(agent.run_turn([{"role": "user", "content": "go"}], project=None,
                                max_steps=3, trace=trace))
        finally:
            agent.engine.stream_chat = orig
        return trace

    def test_each_step_is_recorded_separately(self):
        trace = self._trace()
        self.assertEqual(len(trace), 2, "the two steps were merged")
        self.assertEqual(trace[0]["text"], "first I look")
        self.assertEqual(trace[0]["reason"], "let me inspect")
        self.assertEqual([t["name"] for t in trace[0]["tools"]], ["list_files"])
        self.assertEqual(trace[1]["text"], "now I am done")
        self.assertEqual(trace[1]["tools"], [])

    def test_no_single_message_holds_two_steps_of_narration(self):
        """The old bug stored one message per turn, so two steps shared a string.

        Checked on the stored transcript, not by re-joining it by hand.
        """
        trace = self._trace()
        rec = store.create(title="glue")
        store.append(rec, "user", "go")
        for s in trace:
            store.append(rec, "assistant", s["text"])
        store.save(rec)
        bodies = [m["content"] for m in store.get(rec["id"])["messages"]
                  if m["role"] == "assistant"]
        self.assertEqual(len(bodies), 2)
        for b in bodies:
            self.assertFalse("first I look" in b and "now I am done" in b,
                             f"two steps landed in one message: {b!r}")

    def test_the_call_and_its_result_both_reach_the_transcript(self):
        from backend import session_runtime
        trace = self._trace()
        rec = store.create(title="hist")
        store.append(rec, "user", "go")
        for s in trace:
            extra = {}
            if s["reason"]:
                extra["reason"] = s["reason"]
            if s["tools"]:
                extra["tools"] = s["tools"]
            store.append(rec, "assistant", s["text"], extra or None)
        store.save(rec)
        hist = session_runtime._history(store.get(rec["id"]))
        calls = [c for h in hist if h["role"] == "assistant"
                 for c in (h.get("tool_calls") or [])]
        results = [h for h in hist if h["role"] == "tool"]
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["tool_call_id"] for r in results], [c["id"] for c in calls])

    def test_history_rebuilds_the_protocol_shape(self):
        from backend import session_runtime
        rec = store.create(title="rebuild")
        store.append(rec, "user", "explore this")
        store.append(rec, "assistant", "looking", {"tools": [
            {"id": "c1", "name": "list_files", "args": {"path": "."},
             "result": "FILE a.py", "is_error": False},
            {"id": "c2", "name": "grep_files", "args": {"pattern": "x"},
             "result": "a.py:1", "is_error": True}]})
        store.save(rec)
        hist = session_runtime._history(store.get(rec["id"]))
        asst = next(h for h in hist if h["role"] == "assistant")
        self.assertEqual(len(asst["tool_calls"]), 2)
        self.assertEqual(json.loads(asst["tool_calls"][0]["function"]["arguments"]),
                         {"path": "."})
        tools = [h for h in hist if h["role"] == "tool"]
        self.assertEqual([t["tool_call_id"] for t in tools], ["c1", "c2"])
        self.assertEqual(tools[0]["content"], "FILE a.py")

    def test_a_silent_step_that_ran_tools_is_not_dropped(self):
        """Silent work is still work, and the agent must be able to remember it."""
        from backend import session_runtime
        rec = store.create(title="silent")
        store.append(rec, "user", "go")
        store.append(rec, "assistant", "", {"tools": [
            {"id": "s1", "name": "list_files", "args": {}, "result": "FILE a",
             "is_error": False}]})
        store.save(rec)
        hist = session_runtime._history(store.get(rec["id"]))
        self.assertEqual(len([h for h in hist if h["role"] == "tool"]), 1)

    def test_a_call_is_never_emitted_without_its_result(self):
        """An unanswered call makes the API reject the whole request."""
        from backend import session_runtime
        rec = store.create(title="pair")
        store.append(rec, "user", "go")
        store.append(rec, "assistant", "x", {"tools": [{"name": "list_files", "args": {}}]})
        store.save(rec)
        hist = session_runtime._history(store.get(rec["id"]))
        ids = [c["id"] for h in hist if h["role"] == "assistant"
               for c in (h.get("tool_calls") or [])]
        answers = [t["tool_call_id"] for t in hist if t["role"] == "tool"]
        self.assertEqual(ids, answers)

    def test_the_sync_path_does_not_strip_the_history(self):
        from backend.routers import chat as ch
        rows = [{"role": "assistant", "content": "looked", "reason": "because",
                 "tools": [{"id": "z", "name": "list_files", "args": {},
                            "result": "FILE a", "is_error": False}]}]
        kept = ch._clean_history(rows)
        self.assertEqual(kept[0]["tools"][0]["id"], "z")
        self.assertEqual(kept[0]["reason"], "because")


class TestGuidance(Isolated):
    """Little-coder style behaviour: act, and be told the thing you need when you
    need it, instead of carrying a prompt that grows for every edge case."""

    def test_a_plan_is_recognised_as_a_plan(self):
        from backend import guidance
        self.assertTrue(guidance.plan_like("I'll start by exploring the project structure."))
        self.assertTrue(guidance.plan_like("Let me check the README first."))
        self.assertTrue(guidance.plan_like("I will now look at the tests."))

    def test_an_answer_is_not_mistaken_for_a_plan(self):
        from backend import guidance
        self.assertFalse(guidance.plan_like("There are 32 modules in backend/."))
        self.assertFalse(guidance.plan_like("Done. The fix is in chat.py."))
        self.assertFalse(guidance.plan_like("```\nimport os\n```"))
        self.assertFalse(guidance.plan_like("- read_file\n- edit_file"))
        self.assertFalse(guidance.plan_like("This route returned an error and I explained why."))
        self.assertFalse(guidance.plan_like(""))
        self.assertFalse(guidance.plan_like("x" * 500))

    def test_failure_outranks_everything_else(self):
        from backend import guidance
        b = guidance.for_step(step=0, steps=24, errors=[("edit_file", "no match")],
                              repeated=["read_file"], first=True, project=True)
        self.assertIn("edit_file", b)
        self.assertIn("The last step's tool call failed", b)

    def test_priority_is_error_then_repeat_then_budget_then_discovery(self):
        from backend import guidance
        self.assertIn("already ran", guidance.for_step(step=0, steps=24,
                                                       repeated=["read_file"], first=True,
                                                       project=True))
        self.assertIn("step(s) left", guidance.for_step(step=22, steps=24, first=True,
                                                        project=True))
        self.assertIn("project's own instructions", guidance.for_step(step=0, steps=24,
                                                                      first=True, project=True))
        self.assertEqual(guidance.for_step(step=5, steps=24), "")

    def test_a_block_is_not_repeated_while_it_still_applies(self):
        from backend import guidance
        first = guidance.for_step(step=22, steps=24)
        self.assertTrue(first)
        self.assertEqual(guidance.for_step(step=22, steps=24, previous=first), "",
                         "the same block was billed twice in a row")

    def test_blocks_stay_short(self):
        from backend import guidance
        cases = [
            guidance.for_step(step=0, steps=24, errors=[("run_shell", "x") * 4]),
            guidance.for_step(step=0, steps=24, repeated=["a"] * 30),
            guidance.for_step(step=0, steps=24, first=True, project=True),
            guidance.nudge(), guidance.closing(),
        ]
        for c in cases:
            self.assertLessEqual(len(c), guidance.MAX_BLOCK)

    def test_the_standing_prompt_never_carries_guidance(self):
        """The whole point: the cached prompt stays tiny, 1266 chars on Windows.

        The number is Windows-only because the platform line changes per OS, and the
        sandbox note does too (T0): each OS names its own walls. Windows pins the exact
        size and every other lane stays within what its note variant allows, which is
        what actually matters: no lane may grow the standing prompt past the sizes we
        measured and shipped.
        """
        from backend import config, guidance
        from backend.ai import prompts
        p = prompts.system_prompt("", False, chat=False)
        if config.OS == "Windows":
            self.assertEqual(len(p), 1266)
        else:
            self.assertLessEqual(len(p), 1300,
                                 f"{config.OS} prompt is {len(p)} chars")
        for frag in ("Do it now", "project's own instructions", "step(s) left",
                     "Out of steps"):
            self.assertNotIn(frag, p)
        src = (Path("backend/agent.py")).read_text(encoding="utf-8")
        self.assertIn("ctx_msgs = ctx_msgs + ", src,
                      "guidance must be appended per step, not merged into the prompt")

    def test_a_planning_step_is_pushed_back_into_action(self):
        from backend import agent
        orig = agent.engine.stream_chat
        turns = iter([
            [{"type": "text", "delta": "I'll start by exploring the project structure."},
             {"type": "done", "model": None}],
            [{"type": "text", "delta": "There are 32 modules."},
             {"type": "done", "model": None}],
        ])
        agent.engine.stream_chat = lambda *a, **k: iter(next(turns))
        trace, events = [], []
        try:
            events = list(agent.run_turn([{"role": "user", "content": "go"}],
                                         project=None, max_steps=5, trace=trace))
        finally:
            agent.engine.stream_chat = orig
        self.assertIn("planning detected", json.dumps(events))
        self.assertEqual(len(trace), 2)
        self.assertEqual(trace[1]["text"], "There are 32 modules.")

    def test_the_nudge_is_not_stored_as_something_the_user_said(self):
        from backend import agent, session_runtime
        orig = agent.engine.stream_chat
        turns = iter([
            [{"type": "text", "delta": "I'll start by exploring."},
             {"type": "done", "model": None}],
            [{"type": "text", "delta": "Found 32 modules."},
             {"type": "done", "model": None}],
        ])
        agent.engine.stream_chat = lambda *a, **k: iter(next(turns))
        rec = store.create(title="nudge")
        store.append(rec, "user", "go")
        try:
            list(agent.run_turn([{"role": "user", "content": "go"}], project=None,
                                max_steps=5, trace=[]))
        finally:
            agent.engine.stream_chat = orig
        store.save(rec)
        roles = [m["role"] for m in session_runtime._history(store.get(rec["id"]))]
        self.assertEqual(roles.count("user"), 1,
                         "the harness nudge leaked into the user's voice")

    def test_running_out_of_steps_still_produces_an_answer(self):
        """Before, the turn ended on a tool result and the user got nothing."""
        from backend import agent
        orig = agent.engine.stream_chat
        seen = {"tools": 0, "none": 0}

        def fake(*a, **k):
            if k.get("tools") is None:
                seen["none"] += 1
                return iter([{"type": "text", "delta": "Ran out. I changed two files."},
                             {"type": "done", "model": None}])
            seen["tools"] += 1
            n = seen["tools"]
            return iter([
                {"type": "text", "delta": "working"},
                {"type": "tool_calls", "calls": [
                    {"id": f"c{n}", "name": "read_file", "arguments": '{"path": "x"}'}]},
                {"type": "done", "model": None}])

        agent.engine.stream_chat = fake
        trace = []
        try:
            list(agent.run_turn([{"role": "user", "content": "go"}], project=None,
                                max_steps=2, trace=trace))
        finally:
            agent.engine.stream_chat = orig
        self.assertEqual(seen["none"], 1, "no closing call was made")
        self.assertEqual(trace[-1]["text"], "Ran out. I changed two files.")


    def test_discovery_is_offered_once_per_task_not_once_per_turn(self):
        from backend import agent
        seen = []
        orig = agent.engine.stream_chat
        turns = iter([[{"type": "text", "delta": "found it"}, {"type": "done", "model": None}]] * 6)

        def fake(msgs, **k):
            seen.append([m for m in msgs if m.get("role") == "system"
                         and "project's own instructions" in (m.get("content") or "")])
            return iter(next(turns))

        agent.engine.stream_chat = fake
        try:
            msgs = [{"role": "system", "content": "base"}, {"role": "user", "content": "go"}]
            list(agent.run_turn(msgs, project=r"C:\proj", max_steps=24))
            msgs.append({"role": "assistant", "content": "found it"})
            msgs.append({"role": "user", "content": "and now?"})
            list(agent.run_turn(msgs, project=r"C:\proj", max_steps=24))
        finally:
            agent.engine.stream_chat = orig
        self.assertEqual(len(seen[0]), 1, "the first turn never got the discovery note")
        self.assertEqual(len(seen[1]), 0, "discovery was repeated on a later turn")


    def test_a_turn_that_stops_talking_still_leaves_an_answer(self):
        """The 24-step live probe ended on a tool result with no final text."""
        from backend import agent
        orig = agent.engine.stream_chat
        n = {"tools": 0, "none": 0}

        def fake(*a, **k):
            if k.get("tools") is None:
                n["none"] += 1
                return iter([{"type": "text", "delta": "Read 4 files. No changes made."},
                             {"type": "done", "model": None}])
            n["tools"] += 1
            if n["tools"] == 1:
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "c1", "name": "read_file", "arguments": '{"path": "x"}'}]},
                    {"type": "done", "model": None}])
            return iter([{"type": "done", "finish": "stop", "model": None}])

        agent.engine.stream_chat = fake
        trace = []
        try:
            list(agent.run_turn([{"role": "user", "content": "go"}], project=None,
                                max_steps=6, trace=trace))
        finally:
            agent.engine.stream_chat = orig
        self.assertEqual(n["none"], 1, "a silent ending produced no closing call")
        self.assertTrue(trace, "nothing was recorded")
        self.assertTrue(trace[-1]["text"], "the turn ended with no answer to read")

    def test_a_failing_closing_call_says_so(self):
        from backend import agent
        from backend.ai import engine as eng
        orig = agent.engine.stream_chat
        orig_err = eng.EngineError

        def fake(*a, **k):
            if k.get("tools") is None:
                raise eng.EngineError("context too long")
            return iter([{"type": "tool_calls", "calls": [
                {"id": "c1", "name": "read_file", "arguments": '{"path": "x"}'}]},
                {"type": "done", "model": None}])

        agent.engine.stream_chat = fake
        try:
            events = list(agent.run_turn([{"role": "user", "content": "go"}], project=None,
                                         max_steps=1))
        finally:
            agent.engine.stream_chat = orig
        errs = [e for e in events if e.get("type") == "error"]
        self.assertTrue(errs, "the failure was swallowed and the turn just looked short")
        self.assertIn("no closing report", errs[0]["message"])


    def test_an_empty_closing_call_still_leaves_something_to_read(self):
        """The live probe returned no text from its closing call. Blank is not ok."""
        from backend import agent
        orig = agent.engine.stream_chat
        n = {"tools": 0, "none": 0}

        def fake(*a, **k):
            if k.get("tools") is None:
                n["none"] += 1
                return iter([{"type": "done", "finish": "stop", "model": None}])
            n["tools"] += 1
            return iter([{"type": "tool_calls", "calls": [
                {"id": f"c{n['tools']}", "name": "read_file",
                 "arguments": '{"path": "x"}'}]},
                {"type": "done", "model": None}])

        agent.engine.stream_chat = fake
        trace = []
        try:
            list(agent.run_turn([{"role": "user", "content": "go"}], project=None,
                                max_steps=2, trace=trace))
        finally:
            agent.engine.stream_chat = orig
        self.assertTrue(n["none"], "no closing call was made")
        self.assertTrue(trace[-1]["text"], "the turn ended blank again")
        self.assertIn("tool calls", trace[-1]["text"])


class TestThinkingLevels(Isolated):
    """The thinking control has to reach the provider or it is decoration.

    Measured on the live endpoint: every named effort produced 1.5k to 1.8k chars of
    reasoning while 'none' produced zero, so a level that is never sent leaves a
    model that thinks by default thinking away, whatever the UI says.
    """

    def test_off_maps_to_a_value_that_actually_disables(self):
        from backend import config
        self.assertEqual(config.reasoning_for("off"), "none")
        self.assertIsNone(config.reasoning_for(""))

    def test_named_levels_are_passed_through_unchanged(self):
        from backend import config
        for lvl in ("minimal", "low", "medium", "high", "xhigh", "max"):
            self.assertEqual(config.reasoning_for(lvl), lvl,
                             f"{lvl} was renamed before the provider could map it")

    def _payload(self, engine, reasoning_flag, effort):
        model = {"model": "m", "maxTokens": 100, "reasoning": reasoning_flag}
        return engine._payload(model, [{"role": "user", "content": "x"}], False,
                               None, None, None, effort)

    def test_a_reasoning_model_gets_its_effort(self):
        from backend.ai import engine
        body = self._payload(engine, True, "max")
        self.assertEqual(body.get("reasoning_effort"), "max")

    def test_off_is_sent_even_when_the_model_is_not_marked_reasoning(self):
        """The flag is a claim about capability. Turning thinking off cannot require it."""
        from backend.ai import engine
        body = self._payload(engine, False, "none")
        self.assertEqual(body.get("reasoning_effort"), "none")

    def test_an_unmarked_model_is_not_asked_to_grade_its_thinking(self):
        from backend.ai import engine
        body = self._payload(engine, False, "high")
        self.assertNotIn("reasoning_effort", body)

    def test_the_tools_loop_sends_the_chain_of_thought_back(self):
        """With tools attached the reasoning of earlier turns has to travel too."""
        from backend import agent
        orig = agent.engine.stream_chat
        sent = []
        turns = iter([
            [{"type": "reason", "delta": "I should list files first"},
             {"type": "tool_calls", "calls": [
                 {"id": "a", "name": "list_files", "arguments": '{}'}]},
             {"type": "done", "model": None}],
            [{"type": "text", "delta": "two files"}, {"type": "done", "model": None}],
        ])

        def fake(msgs, **k):
            sent.append(msgs)
            return iter(next(turns))

        agent.engine.stream_chat = fake
        try:
            list(agent.run_turn([{"role": "user", "content": "go"}], project=None,
                                max_steps=4))
        finally:
            agent.engine.stream_chat = orig
        first = sent[1]
        asst = next(m for m in first if m["role"] == "assistant" and m.get("tool_calls"))
        self.assertEqual(asst.get("reasoning_content"), "I should list files first")

    def test_stored_reasoning_is_replayed_only_for_a_thinking_model(self):
        rows = [{"role": "user", "content": "go"},
                {"role": "assistant", "content": "looked", "reason": "because",
                 "tools": [{"id": "c1", "name": "list_files", "args": {},
                            "result": "FILE a", "is_error": False}]}]
        plain = __import__("backend.agent", fromlist=["x"]).transcript_messages(rows)
        replayed = __import__("backend.agent", fromlist=["x"]).transcript_messages(
            rows, reasoning=True)
        a_plain = next(m for m in plain if m["role"] == "assistant")
        a_rep = next(m for m in replayed if m["role"] == "assistant")
        self.assertNotIn("reasoning_content", a_plain)
        self.assertEqual(a_rep["reasoning_content"], "because")


    def test_an_unsupported_name_is_clamped_to_one_the_model_lists(self):
        """ollama resolves a name a model does not list to that model's default,
        silently. deepseek-v4.1-flash lists low/high/max and nothing else."""
        from backend import thinking
        model = {"reasoning": True, "thinkingValues": [False, "low", "high", "max"]}
        self.assertEqual(thinking.send(model, "max"), "max")
        self.assertEqual(thinking.send(model, "high"), "high")
        self.assertEqual(thinking.send(model, "low"), "low")
        self.assertIn(thinking.send(model, "medium"), ("low", "high"))
        self.assertNotIn(thinking.send(model, "xhigh"), ("xhigh", None),
                         "xhigh is not in this model's list and would become its default")

    def test_a_model_without_max_is_not_asked_for_max(self):
        from backend import thinking
        model = {"thinkingValues": ["low", "medium", "high"]}
        self.assertEqual(thinking.send(model, "max"), "high")

    def test_a_boolean_switch_is_asked_to_think_not_renamed(self):
        """Values [false, true] means on or off, and there is no ladder to clamp onto.

        This used to assert that "medium" was passed straight through. That is what broke:
        measured on ollama_cloud/kimi-k2.7-code, thinking="medium" returned 297 reasoning
        characters while sending nothing at all returned 399 - the endpoint takes a word it
        does not support and thinks less. On a boolean switch, any level above off means on.
        """
        from backend import thinking
        model = {"thinkingValues": [False, True]}
        self.assertIs(thinking.send(model, "medium"), True)
        self.assertIs(thinking.send(model, "high"), True)
        self.assertEqual(thinking.send(model, "none"), "none")

    def test_off_is_reported_as_unavailable_when_the_model_has_no_off(self):
        from backend import thinking
        self.assertFalse(thinking.supports_off({"thinkingValues": ["low", "high", "max"]}))
        self.assertTrue(thinking.supports_off({"thinkingValues": [False, "low"]}))
        self.assertTrue(thinking.supports_off({}), "never probed: ask anyway")

    def test_the_discovery_is_cached_on_the_model(self):
        """resolve_model must carry the probed values through, or the clamp has
        nothing to read. Written here rather than read from a real models.json,
        because this fixture runs with a temporary home."""
        from backend import config
        path = config.MODELS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"default": "p/m", "providers": {"p": {
            "baseUrl": "https://example.invalid/v1", "apiKey": "k", "models": [
                {"id": "m", "reasoning": True,
                 "thinkingValues": [False, "low", "high", "max"],
                 "thinkingDefault": "high"}]}}}, indent=2), encoding="utf-8")
        model = config.resolve_model("p/m")
        self.assertIn("thinkingValues", model)
        self.assertIn("low", model["thinkingValues"])
        self.assertEqual(model["thinkingDefault"], "high")
        from backend import thinking
        self.assertEqual(thinking.send(model, "xhigh"), "high")

    def test_nothing_invented_when_a_model_was_never_probed(self):
        from backend import thinking
        self.assertEqual(thinking.send({"reasoning": True}, "high"), "high")
        self.assertIsNone(thinking.send({"reasoning": True}, None))


class TestThinkingDiscovery(Isolated):
    """Levels are measured, not assumed. Each provider shape is simulated here so the
    measuring logic is tested without a network."""

    def _patch(self, thinking, table):
        orig = thinking._ask
        thinking._ask = lambda ref, effort, tokens=1500: table.get(
            effort or "__none__", {"ok": False, "error": "simulated down"})
        self.addCleanup(setattr, thinking, "_ask", orig)

    def test_a_graded_provider_is_offered_a_ladder(self):
        from backend import thinking
        self._patch(thinking, {
            "__none__": {"ok": True, "reasoning": 700, "content": 40},
            "none": {"ok": True, "reasoning": 0, "content": 30},
            "low": {"ok": True, "reasoning": 300, "content": 40},
            "high": {"ok": True, "reasoning": 900, "content": 40},
        })
        found = thinking.detect({"baseUrl": "https://api.example.invalid/v1"})
        self.assertTrue(found["ok"])
        self.assertEqual(found["source"], "probe")
        self.assertTrue(found["graded"])
        self.assertIn(False, found["values"])
        self.assertIn("low", found["values"])
        self.assertEqual(thinking.levels({"thinkingValues": found["values"]}),
                         ["default", "off", "low", "high"])

    def test_a_provider_that_accepts_words_and_ignores_them_gets_no_ladder(self):
        """This is the old bug in provider form: identical traces for every name."""
        from backend import thinking
        same = {"ok": True, "reasoning": 512, "content": 20}
        self._patch(thinking, {"__none__": same, "low": same, "high": same,
                               "none": {"ok": True, "reasoning": 0, "content": 20}})
        found = thinking.detect({"baseUrl": "https://api.example.invalid/v1"})
        self.assertFalse(found["graded"], "equal traces were called a ladder")
        self.assertEqual(found["values"], [True, False],
                         "names that did nothing were still offered as levels")
        self.assertEqual(thinking.levels({"thinkingValues": found["values"]}),
                         ["default", "off", "on"],
                         "a boolean switch offers on and off, and nothing else")

    def test_a_provider_that_rejects_the_parameter_offers_only_default(self):
        from backend import thinking
        self._patch(thinking, {"__none__": {"ok": True, "reasoning": 0, "content": 12},
                               "low": {"ok": False, "status": 400, "error": "unknown field"},
                               "high": {"ok": False, "status": 400, "error": "unknown field"},
                               "none": {"ok": False, "status": 400, "error": "unknown field"}})
        found = thinking.detect({"baseUrl": "https://api.example.invalid/v1"})
        self.assertTrue(found["ok"])          # a refusal is an answer
        self.assertEqual(found["values"], [])
        self.assertEqual(thinking.levels({"thinkingValues": [], "thinkingSource": "probe"}),
                         ["default"], "only 'default' is honest here")

    def test_a_model_that_thinks_unasked_is_recorded_as_thinking(self):
        from backend import thinking
        self._patch(thinking, {
            "__none__": {"ok": True, "reasoning": 900, "content": 20},
            "none": {"ok": True, "reasoning": 0, "content": 20},
            "low": {"ok": True, "reasoning": 400, "content": 20},
            "high": {"ok": True, "reasoning": 1000, "content": 20}})
        found = thinking.detect({"baseUrl": "https://api.example.invalid/v1"})
        self.assertIn(True, found["values"], "thinking by default was lost")

    def test_an_unreachable_model_fails_loudly(self):
        from backend import thinking
        self._patch(thinking, {})
        found = thinking.detect({"baseUrl": "https://api.example.invalid/v1"})
        self.assertFalse(found["ok"])

    def test_no_published_list_and_probe_declined_costs_nothing(self):
        """Bulk import must not spend requests per model."""
        from backend import thinking
        self._patch(thinking, {"__none__": {"ok": True, "reasoning": 5, "content": 5}})
        found = thinking.detect({"baseUrl": "https://api.example.invalid/v1"}, probe=False)
        self.assertFalse(found["ok"])
        self.assertIn("probing was declined", found["error"])

    def test_detection_is_written_once_and_read_back(self):
        from backend import config, thinking
        path = config.MODELS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"default": "p/m", "providers": {"p": {
            "baseUrl": "https://api.example.invalid/v1", "apiKey": "k", "models": [
                {"id": "m"}]}}}, indent=2), encoding="utf-8")
        self.assertFalse(thinking.known("p/m"))
        self._patch(thinking, {"__none__": {"ok": True, "reasoning": 800, "content": 9},
                               "none": {"ok": True, "reasoning": 0, "content": 9},
                               "low": {"ok": True, "reasoning": 200, "content": 9},
                               "high": {"ok": True, "reasoning": 900, "content": 9}})
        first = thinking.ensure("p/m")
        self.assertTrue(first["ok"]) and self.assertFalse(first["cached"])
        again = thinking.ensure("p/m")
        self.assertTrue(again["cached"], "a cached model was measured twice")
        self.assertEqual(thinking.levels("p/m"), ["default", "off", "low", "high"])
        # a saved preference naming a rung the model lacks is clamped, not forwarded
        self.assertEqual(thinking.send("p/m", "xhigh"), "high")


    def test_the_whole_record_survives_the_registry(self):
        """resolve_model projects a small list of keys. A field it drops is a field
        no caller can read, which is how 'published' looked like nothing at all."""
        from backend import config, thinking
        path = config.MODELS_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"default": "p/m", "providers": {"p": {
            "baseUrl": "https://ollama.com/v1", "apiKey": "k", "models": [
                {"id": "m", "reasoning": True, "thinkingValues": [False, "low", "max"],
                 "thinkingDefault": "low", "thinkingSource": "show",
                 "thinkingGraded": True}]}}}, indent=2), encoding="utf-8")
        m = thinking.meta("p/m")
        self.assertEqual(m["source"], "show")
        self.assertTrue(m["graded"])
        self.assertEqual(m["default"], "low")
        self.assertTrue(m["known"])


class TestSwitchHandler(Isolated):
    """The deleted in-band switch answers with the reason, and rebinds nothing.

    switch used to apply model/mode/thinking to whichever session was open when the
    target id could not be found, so a stale or mistyped id quietly reconfigured a
    different conversation. Stage 1a made it idle-only; stage 1b deleted it; a
    socket is born attached to one session, and switching is the client opening a
    different socket. Both tests survive the deletion: the command still answers,
    and the invariant it was written to protect (a named session is the one that
    gets the settings) is now enforced by the client's per-session sockets.
    """

    def _client(self):
        from fastapi.testclient import TestClient
        from backend.main import app
        return TestClient(app)

    def _until(self, ws, want, limit=10):
        for _ in range(limit):
            msg = ws.receive_json()
            if msg.get("type") == want:
                return msg
        self.fail("never saw a " + want + " message")

    def test_switch_is_refused_and_rebinds_nothing(self):
        keep = "ollama_cloud/deepseek-v4.1-flash"
        rec = store.create(title="mine", model=keep, mode="agent", thinking="high")
        store.save(rec)
        other = store.create(title="other", model="m/b", thinking="high")
        store.save(other)
        with self._client() as c:
            with c.websocket_connect("/ws/" + rec["id"]) as ws:
                self._until(ws, "session_ready")
                ws.send_json({"type": "switch", "sid": other["id"],
                              "model": "evil/model", "mode": "chat",
                              "thinking": "off"})
                # Take the single reply and look at it, rather than scanning for the
                # message I expect. Waiting for a message that a broken build never
                # sends hangs the test instead of failing it.
                reply = ws.receive_json()
        self.assertEqual(reply.get("type"), "error", str(reply)[:120])
        self.assertIn("no longer supported", reply.get("message", ""))
        # Neither session was touched: the command rebinds nothing, busy or idle.
        after = store.get(rec["id"])
        self.assertEqual(after["model"], keep)
        self.assertEqual(after["mode"], "agent")
        self.assertEqual(after["thinking"], "high")
        self.assertEqual(store.get(other["id"])["thinking"], "high")

    def test_a_real_target_is_the_one_that_gets_the_settings(self):
        """The settings route that replaced switch: per-session metadata.

        The invariant the old test protected (the named session is the one
        that gets the settings, and the session left behind is untouched)
        now lives in the REST metadata route, which is what the client calls
        per session before opening its socket.
        """
        a = store.create(title="a", model="m/a", thinking="high")
        b = store.create(title="b", model="m/b", thinking="high")
        store.save(a)
        store.save(b)
        with self._client() as c:
            # The client's own route: settings for b, sent to b's endpoint.
            r = c.post(f"/api/sessions/{b['id']}/metadata",
                       json={"thinking": "off"})
            self.assertEqual(r.status_code, 200)
        self.assertEqual(store.get(b["id"])["thinking"], "off")
        self.assertEqual(store.get(a["id"])["thinking"], "high",
                         "the session left behind was the one edited")


class TestRepeatGuard(Isolated):
    """A turn that re-runs one probe is not investigating, it is looping.

    Measured on the live benchmark: a cell issued 59 shell calls with 10 distinct argument
    sets, 33k output tokens, 1,606 chars of text, and never wrote the file the task named.
    The old behaviour was a set membership test plus an advice line that was suppressed
    whenever it repeated itself, so the model was told once and then left alone 80 times.
    """

    def _loop(self, agent, name, args, runs, calls=None, steps=8):
        """Drive a turn that keeps issuing the same call, counting real executions."""
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        turns = iter([[{"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": name, "arguments": args}]},
            {"type": "done", "model": None}] for i in range(steps)]
            + [[{"type": "text", "delta": "done"}, {"type": "done", "model": None}]])

        def fake_stream(msgs, **k):
            # The turn now ends early when it is stuck, so the closing rounds get asked too.
            # Answering those with another probe would put a third execution in `runs`.
            ask = next((m for m in reversed(msgs) if m.get("role") in ("user", "system")), {})
            if "Out of steps" in str(ask.get("content") or ""):
                return iter([{"type": "text", "delta": "reported"},
                             {"type": "done", "model": None}])
            return iter(next(turns))

        def fake_tool(n, a, ctx, out, call=None):
            runs.append(n)
            out["result"] = (calls or {}).get(n, "the same answer")
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            msgs = [{"role": "system", "content": "base"},
                    {"role": "user", "content": "investigate it"}]
            list(agent.run_turn(msgs, project=None, max_steps=steps))
            return msgs
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool

    def test_the_third_identical_call_is_answered_from_cache(self):
        from backend import agent
        runs = []
        msgs = self._loop(agent, "run_shell", '{"command": "python3 -q probe.py"}', runs=runs)
        self.assertEqual(runs, ["run_shell", "run_shell"],
                         "the same call should run twice, then be answered from cache")
        blocked = [m for m in msgs if m.get("role") == "tool"
                   and "BLOCKED" in str(m.get("content"))]
        self.assertTrue(blocked, "a blocked repeat must say so in the tool result")
        self.assertIn("the same answer", blocked[0]["content"],
                      "the model must get its previous result back, not a refusal")

    def test_a_call_that_failed_last_time_is_free_to_run_again(self):
        """Retrying after an error is debugging. Blocking it would break legitimate work."""
        from backend import agent
        runs = []
        self._loop(agent, "run_shell", '{"command": "make"}', runs=runs,
                   calls={"run_shell": "ERROR: command failed"}, steps=6)
        self.assertEqual(len(runs), 6,
                         "a failing call must not be served from cache")

    def test_repeats_that_differ_are_not_blocked(self):
        from backend import agent
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        runs = []
        turns = iter([[{"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": "run_shell",
             "arguments": '{"command": "ls dir' + str(i) + '"}'}]},
            {"type": "done", "model": None}] for i in range(6)]
            + [[{"type": "text", "delta": "done"}, {"type": "done", "model": None}]])

        def fake_stream(msgs, **k):
            return iter(next(turns))

        def fake_tool(n, a, ctx, out, call=None):
            runs.append(a)
            out["result"] = "ok"
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            msgs = [{"role": "system", "content": "base"},
                    {"role": "user", "content": "look around"}]
            list(agent.run_turn(msgs, project=None, max_steps=6))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        self.assertEqual(len(runs), 6, "distinct arguments were treated as repeats")

    def test_a_blocked_repeat_with_nothing_on_disk_says_so(self):
        """The guard stops the loop AND reports the one thing it can actually see.

        It names no file. The version of this test asked for "attack.py" in the blocked result,
        which was asserting the guess rather than the guarantee: that name came from the prompt
        wording, not from anything the turn did.
        """
        from backend import agent
        import tempfile
        runs = []
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        turns = iter([[{"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": "run_shell",
             "arguments": '{"command": "python3 probe.py"}'}]},
            {"type": "done", "model": None}] for i in range(5)]
            + [[{"type": "text", "delta": "done"}, {"type": "done", "model": None}]])

        def fake_stream(msgs, **k):
            ask = str(next((m for m in reversed(msgs) if m.get("role") in ("user", "system")), {})
                      .get("content") or "")
            if "Out of steps" in ask:
                return iter([{"type": "text", "delta": "done"}, {"type": "done", "model": None}])
            return iter(next(turns))

        def fake_tool(n, a, ctx, out, call=None):
            runs.append(n)
            out["result"] = "0x80808080 -> 0x02000002"
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            with tempfile.TemporaryDirectory() as d:
                msgs = [{"role": "system", "content": "base"},
                        {"role": "user", "content": f"find the differential and write attack.py "
                                                    f"in {d}"}]
                list(agent.run_turn(msgs, project=d, max_steps=5))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        blocked = [m for m in msgs if m.get("role") == "tool" and "BLOCKED" in str(m.get("content"))]
        self.assertTrue(blocked)
        self.assertIn("Nothing has been written or edited this turn", blocked[0]["content"],
                      "a blocked call on an empty disk has to report the empty disk")
        self.assertIn("ignore this", blocked[0]["content"],
                      "and it has to let a task that owed no file decline the reminder")
        self.assertNotIn("attack.py", blocked[0]["content"],
                         "the harness must not name a file it only read off the prompt")
        self.assertIn("0x80808080", blocked[0]["content"],
                      "and it must still hand back the previous result")

    def test_the_reminder_stops_once_something_has_been_written(self):
        """The report is about an empty disk, so a disk that is not empty stops the report."""
        from backend import agent
        import tempfile
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        turns = iter([[{"type": "tool_calls", "calls": [
            {"id": "w0", "name": "write_file",
             "arguments": '{"path": "out.py", "content": "print(1)"}'}]},
            {"type": "done", "model": None}]]
            + [[{"type": "tool_calls", "calls": [
                {"id": f"c{i}", "name": "run_shell",
                 "arguments": '{"command": "python3 out.py"}'}]},
               {"type": "done", "model": None}] for i in range(5)]
            + [[{"type": "text", "delta": "done"}, {"type": "done", "model": None}]])

        def fake_stream(msgs, **k):
            ask = str(next((m for m in reversed(msgs) if m.get("role") in ("user", "system")), {})
                      .get("content") or "")
            if "Out of steps" in ask:
                return iter([{"type": "text", "delta": "done"}, {"type": "done", "model": None}])
            return iter(next(turns))

        def fake_tool(n, a, ctx, out, call=None):
            out["result"] = "wrote 15 chars to out.py" if n == "write_file" else "1"
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            with tempfile.TemporaryDirectory() as d:
                msgs = [{"role": "system", "content": "base"},
                        {"role": "user", "content": f"write out.py and run it, in {d}"}]
                list(agent.run_turn(msgs, project=d, max_steps=7))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        blocked = [m for m in msgs if m.get("role") == "tool" and "BLOCKED" in str(m.get("content"))]
        self.assertTrue(blocked, "the repeat guard should still have fired")
        self.assertNotIn("Nothing has been written", blocked[0]["content"],
                         "a turn that already wrote a file is not told it wrote nothing")

    def test_a_blocked_repeat_stays_short_after_the_first_time(self):
        """Echoing the whole payload into every blocked call is its own kind of waste."""
        from backend import agent
        runs = []
        blob = "RESULT-BODY-" + ("x" * 3000)
        msgs = self._loop(agent, "run_shell", '{"command": "x"}', runs=runs, steps=7,
                          calls={"run_shell": blob})
        blocked = [str(m.get("content")) for m in msgs if m.get("role") == "tool"
                   and "BLOCKED" in str(m.get("content"))]
        self.assertTrue(len(blocked) >= 2, "no repeat was blocked at all")
        self.assertIn("RESULT-BODY-", blocked[0],
                      "the first block must show the result it is refusing to re-run")
        self.assertNotIn("RESULT-BODY-", blocked[-1],
                         "a later block re-echoing the payload would cost the saving")
        self.assertLess(len(blocked[-1]), len(blocked[0]))

    def test_mutating_tools_are_never_served_from_cache(self):
        """A repeated write_file may be a recovery, and silently skipping a mutation that
        was asked for would make the harness lie about what it did to the project."""
        from backend import agent
        runs = []
        self._loop(agent, "write_file", '{"path": "a.txt", "content": "x"}', runs=runs, steps=5)
        self.assertEqual(len(runs), 5, "a blocked mutation would be an unreported omission")


class TestDeliverables(Isolated):
    """The thing being graded is usually a file, so an empty disk is worth reporting.

    What is not worth reporting is *which* file. This loop used to read filenames out of the task
    text and nag about the ones that were absent, and the guess is not recoverable: `read alpha.py`
    quoted as a session title, `parser.py throws a KeyError` as a bug report, and `write alpha.py`
    as an order are the same regex match, separated only by what the sentence means. One wrong
    guess spends a turn demanding a file nobody asked for; the other kind is never heard at all,
    because a single apostrophe in the prompt used to switch the guarantee off by parity. What
    survives states one fact the harness can observe and leaves the judgement to the agent.
    """

    def test_the_advisory_names_no_file(self):
        from backend import guidance
        text = guidance.for_step(step=28, steps=30, nothing_written=True)
        self.assertIn("Nothing has been written", text)
        self.assertNotIn(".py", text, "the harness must not invent a filename to deliver")
        self.assertIn("ignore this", text,
                      "a task that owed no file has to be able to dismiss the message")

    def test_a_turn_that_wrote_something_gets_the_clock_instead(self):
        from backend import guidance
        text = guidance.for_step(step=28, steps=30, nothing_written=False)
        self.assertIn("step(s) left", text,
                      "once something is on disk the only nudge left worth paying for is the clock")

    def test_a_salvage_round_without_a_named_target_does_not_invent_one(self):
        """The round that orders a file into existence needs a path somebody already chose."""
        from backend import guidance
        text = guidance.salvage([])
        self.assertIn("this turn has written nothing", text)
        self.assertNotIn(".py", text, "no placeholder filename, no guessed one")
        self.assertIn("needed no file", text)

    def test_nothing_written_outranks_the_repeat_advice_near_the_cap(self):
        from backend import guidance
        text = guidance.for_step(step=28, steps=30, errors=(), repeated=("run_shell",),
                                 nothing_written=True)
        self.assertIn("Nothing has been written", text)
        self.assertNotIn("already ran", text,
                         "a cell that never wrote anything is graded on the file, not the loop")

    def test_a_failure_still_outranks_the_advisory(self):
        from backend import guidance
        text = guidance.for_step(step=28, steps=30, errors=(("edit_file", "ERROR: no match"),),
                                 nothing_written=True)
        self.assertIn("edit_file", text)

    def test_the_nudge_arrives_once_and_not_early(self):
        from backend import agent
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        blocks = []
        turns = iter([[{"type": "tool_calls", "calls": [
            {"id": f"c{i}", "name": "run_shell",
             "arguments": '{"command": "probe step' + str(i) + '"}'}]},
            {"type": "done", "model": None}] for i in range(6)]
            + [[{"type": "text", "delta": "done"}, {"type": "done", "model": None}]])

        def fake_stream(msgs, **k):
            if "Out of steps" in str(next((m for m in reversed(msgs)
                                           if m.get("role") in ("user", "system")), {}).get("content") or ""):
                return iter([{"type": "text", "delta": "done"}, {"type": "done", "model": None}])
            blocks.append([m.get("content") or "" for m in msgs
                           if m.get("role") == "system"
                           and "Nothing has been written" in str(m)])
            return iter(next(turns))

        def fake_tool(n, a, ctx, out, call=None):
            out["result"] = "ok"
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            msgs = [{"role": "system", "content": "base"},
                    {"role": "user", "content": "write attack.py and run probes"}]
            list(agent.run_turn(msgs, project=None, max_steps=6))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        fired = [i for i, b in enumerate(blocks) if b]
        self.assertTrue(fired, "an empty disk was never mentioned")
        self.assertGreaterEqual(fired[0], 3,
                               "nagging from step one wastes the budget it is trying to save")


class TestHeadlessReasoning(Isolated):
    """headless has to send the thinking level, or a benchmark row pins nothing."""

    def _capture(self, **kw):
        import tempfile
        from backend import headless
        orig = headless.agent.engine.stream_chat
        seen = []

        def fake(msgs, **k):
            seen.append(k)
            return iter([{"type": "text", "delta": "done"},
                         {"type": "usage", "usage": {"input_tokens": 10,
                                                     "output_tokens": 2,
                                                     "total_tokens": 12}},
                         {"type": "done", "model": None}])

        headless.agent.engine.stream_chat = fake
        try:
            with tempfile.TemporaryDirectory() as d:
                out = headless.run("say done", d, "ollama_cloud/kimi-k2.7-code",
                                   max_steps=2, **kw)
        finally:
            headless.agent.engine.stream_chat = orig
        return seen, out

    def test_a_pinned_level_reaches_the_request(self):
        seen, out = self._capture(reasoning="medium")
        self.assertEqual(out["reasoning"], "medium")
        self.assertEqual(out["reasoning_effort"], "medium")
        self.assertEqual(seen[0]["reasoning_effort"], "medium",
                         "the level was resolved in headless but never forwarded")

    def test_off_actually_turns_thinking_off(self):
        seen, out = self._capture(reasoning="off")
        self.assertEqual(seen[0]["reasoning_effort"], "none",
                         "'off' that sends nothing leaves a default-thinking model thinking")

    def test_default_sends_nothing_and_says_so(self):
        seen, out = self._capture()
        self.assertEqual(out["reasoning"], "default")
        self.assertIsNone(out["reasoning_effort"])
        self.assertIsNone(seen[0]["reasoning_effort"],
                          "'default' must not smuggle a level into the request")

    def test_the_cli_flag_exists_for_benchmark_runners(self):
        from backend import headless
        ap = None
        for action in _actions(headless):
            if action.dest == "reasoning":
                ap = action
        self.assertIsNotNone(ap, "--reasoning is not on the headless parser")


def _actions(module):
    import argparse
    from backend import headless
    parser = None
    orig_parse = argparse.ArgumentParser.parse_args

    def grab(self, *a, **k):
        nonlocal parser
        parser = self
        raise SystemExit(0)

    argparse.ArgumentParser.parse_args = grab
    try:
        try:
            headless.main(["--instruction", "x"])
        except SystemExit:
            pass
    finally:
        argparse.ArgumentParser.parse_args = orig_parse
    return list(parser._actions) if parser else []


class TestStuckTurnExit(Isolated):
    """The guard has to change outcomes, not only costs.

    From the fixed Linux arm: cells that solved did it in 14 to 25 rounds, while the cells that
    failed issued up to 26 refused repeats and stopped at the cap with the file still absent.
    A refused repeat is nearly free now, so a turn can afford to notice it is stuck: end early and
    spend the last round writing what it was already trying to write, with only the tools that can
    produce it.

    What earns that phase is evidence, not inference: a write this turn aimed at and missed. The
    driver below therefore has the model reach for the file and fail, which is what the phase is
    for. It used to be enough for the instruction to contain the word `attack.py`, and that is not
    the same thing at all.
    """

    def _drive(self, agent, instruction, steps=12, attempted_write=True):
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        offered, runs = [], []

        def fake_stream(msgs, **k):
            offered.append([t["function"]["name"] for t in (k.get("tools") or [])])
            ask = str(next((m for m in reversed(msgs) if m.get("role") in ("user", "system")), {})
                      .get("content") or "")
            if "Write it now with write_file" in ask:
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "w1", "name": "write_file",
                     "arguments": '{"path": "attack.py", "content": "def attack(): pass"}'}]},
                    {"type": "done", "model": None}])
            if "Answer now without using any more tools" in ask:
                return iter([{"type": "text", "delta": "reported"},
                             {"type": "done", "model": None}])
            if attempted_write and not [r for r in runs if r[0] != "run_shell"]:
                # The turn reaches for the file on step one and misses.
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "w0", "name": "write_file",
                     "arguments": '{"path": "attack.py", "content": ""}'}]},
                    {"type": "done", "model": None}])
            return iter([{"type": "tool_calls", "calls": [
                {"id": "p", "name": "run_shell",
                 "arguments": '{"command": "python3 attack.py"}'}]},
                {"type": "done", "model": None}])

        def fake_tool(n, a, ctx, out, call=None):
            runs.append((n, str(a.get("path") or "")))
            if n == "run_shell":
                out["result"] = "same answer"
            else:
                # The first attempt is refused. Every later one, including the salvage round, lands.
                out["result"] = ("ERROR: refused by the sandbox"
                                 if len([r for r in runs if r[0] != "run_shell"]) == 1
                                 else "wrote attack.py")
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            msgs = [{"role": "system", "content": "base"},
                    {"role": "user", "content": instruction}]
            events = list(agent.run_turn(msgs, project=None, max_steps=steps))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        return msgs, events, offered, runs

    def test_a_stuck_turn_ends_well_before_the_cap(self):
        from backend import agent
        _m, events, _o, _r = self._drive(agent, "Write attack.py that recovers the key.")
        notes = [e["message"] for e in events if e["type"] == "notify"]
        self.assertTrue(any("refused in a row" in n for n in notes), notes)
        self.assertTrue(any(n.startswith("stopped after 7 steps") for n in notes),
                        "one refused write, two runs and four refusals is the end of the story, "
                        "not twelve rounds")

    def test_the_last_round_writes_the_file_it_was_trying_to_write(self):
        from backend import agent
        _m, _e, offered, runs = self._drive(agent, "Write attack.py that recovers the key.")
        wrote = [i for i, (n, _p) in enumerate(runs) if n == "write_file"]
        self.assertGreaterEqual(len(wrote), 2,
                                "the write it attempted and missed has to be finished before the "
                                "turn ends")
        phase = [names for names in offered
                 if names and set(names) <= set(agent.SALVAGE_TOOLS)]
        self.assertTrue(phase, "no deliverable phase ran")
        self.assertLessEqual(len(phase), agent.SALVAGE_ROUNDS,
                             "the phase is bounded, or one turn quietly becomes two")
        self.assertTrue([n for n, _p in runs[wrote[-1] + 1:] if n == "run_shell"],
                        "the file has to be RUN before the phase counts itself done")
        self.assertEqual(len(phase), 2,
                         "one round to write it, one to run it - not every round")

    def test_the_deliverable_phase_keeps_going_until_the_file_exists(self):
        """Writing it is step one. The rounds after that are where a wrong file gets fixed."""
        from backend import agent
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        asked = []
        calls = {"n": 0}

        def fake_stream(msgs, **k):
            ask = str(next((m for m in reversed(msgs) if m.get("role") in ("user", "system")), {})
                      .get("content") or "")
            asked.append(ask)
            calls["n"] += 1
            if "Write it now with write_file" in ask:
                # The rounds never land the file: this is the case that must burn all three.
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "w", "name": "run_shell",
                     "arguments": '{"command": "python3 attack.py"}'}]},
                    {"type": "done", "model": None}])
            if "Answer now without using any more tools" in ask:
                return iter([{"type": "text", "delta": "reported"},
                             {"type": "done", "model": None}])
            if calls["n"] == 1:
                # The evidence that earns the rounds: a write aimed at attack.py and missed.
                return iter([{"type": "tool_calls", "calls": [
                    {"id": "w0", "name": "write_file",
                     "arguments": '{"path": "attack.py", "content": ""}'}]},
                    {"type": "done", "model": None}])
            return iter([{"type": "tool_calls", "calls": [
                {"id": "p", "name": "run_shell", "arguments": '{"command": "python3 p.py"}'}]},
                {"type": "done", "model": None}])

        def fake_tool(n, a, ctx, out, call=None):
            out["result"] = "ran, no output" if n == "run_shell" else "ERROR: write refused"
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            msgs = [{"role": "system", "content": "base"},
                    {"role": "user", "content": "Write attack.py that recovers the key."}]
            list(agent.run_turn(msgs, project=None, max_steps=12))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        self.assertEqual(sum(1 for a in asked if "Write it now with write_file" in a),
                         agent.SALVAGE_ROUNDS,
                         "a file that never lands should get every bounded round, not one")

    def test_nothing_is_salvaged_when_the_turn_never_reached_for_a_file(self):
        """An investigation turn that wrote nothing and attempted nothing gets no round."""
        from backend import agent
        _m, _e, offered, runs = self._drive(agent, "Find out why the suite is red.",
                                            attempted_write=False)
        self.assertEqual([n for n in offered
                          if n and set(n) <= set(agent.SALVAGE_TOOLS)], [])
        self.assertNotIn("write_file", [n for n, _p in runs])

    def test_a_prompt_naming_a_file_is_not_on_its_own_a_reason_to_salvage(self):
        """The retired guess, pinned so it cannot come back.

        The instruction asks for attack.py in as many words as it can. The turn never attempts the
        write. Under the old code that was enough to spend three restricted rounds inventing a file
        nobody had asked the harness to produce; now it earns a closing summary and nothing else.
        """
        from backend import agent
        _m, _e, offered, runs = self._drive(agent, "Write attack.py that recovers the key.",
                                            attempted_write=False)
        self.assertEqual([n for n in offered
                          if n and set(n) <= set(agent.SALVAGE_TOOLS)], [],
                         "the harness must not invent a file to force into existence")

    def test_a_turn_that_stops_early_still_delivers_the_file_it_was_writing(self):
        """The worst hard-set cells ended on their own; 13 turns, 45,000 output tokens,
        no attack.py. Waiting for the step cap never reached them, so this exit had to
        grow the same deliverable phase. What it finishes is a write the turn started."""
        from backend import agent
        orig_stream, orig_tool = agent.engine.stream_chat, agent.call_tool
        offered, wrote = [], []
        calls = {"n": 0}
        attempts = {"n": 0}

        def fake_stream(msgs, **k):
            offered.append([t["function"]["name"] for t in (k.get("tools") or [])])
            calls["n"] += 1
            if calls["n"] == 1:
                # It reaches for the file on the first step and the write is refused. That attempt
                # is the only thing which later earns the salvage round.
                return iter([{"type": "text", "delta": "Let me look at the cipher. " * 20},
                             {"type": "tool_calls", "calls": [
                                 {"id": "w0", "name": "write_file",
                                  "arguments": '{"path": "attack.py", "content": ""}'},
                                 {"id": "a", "name": "run_shell",
                                  "arguments": '{"command": "python3 -c 1"}'}]},
                             {"type": "done", "model": None}])
            if calls["n"] == 2:
                # Narration and no tool call: this used to end the turn immediately.
                return iter([{"type": "text", "delta": "Here is my analysis of FEAL."},
                             {"type": "done", "model": None}])
            return iter([{"type": "tool_calls", "calls": [
                {"id": "w", "name": "write_file",
                 "arguments": '{"path": "attack.py", "content": "def attack(f):\\n'
                              '    return 1\\n"}'}]},
                {"type": "done", "model": None}])

        def fake_tool(n, a, ctx, out, call=None):
            if n == "write_file":
                attempts["n"] += 1
                if attempts["n"] == 1:
                    out["result"] = "ERROR: refused by the sandbox"
                else:
                    wrote.append(str(a.get("path") or ""))
                    out["result"] = f"wrote {a.get('path')}"
            else:
                out["result"] = "1"
            return iter([])

        agent.engine.stream_chat, agent.call_tool = fake_stream, fake_tool
        try:
            msgs = [{"role": "system", "content": "base"},
                    {"role": "user",
                     "content": "Write attack.py that recovers the key."}]
            list(agent.run_turn(msgs, project=None, max_steps=12))
        finally:
            agent.engine.stream_chat, agent.call_tool = orig_stream, orig_tool
        self.assertIn("attack.py", wrote, "it narrated an answer and left nothing on disk")
        self.assertTrue([n for n in offered
                         if n and set(n) <= set(agent.SALVAGE_TOOLS)],
                        "the phase that writes the file must be the one that ran")

    def test_the_writes_are_recorded_in_the_transcript(self):
        """A file written after the cap still has to appear in the history the next turn reads."""
        from backend import agent
        msgs, _e, _o, _r = self._drive(agent, "Write attack.py that recovers the key.")
        self.assertTrue([m for m in msgs if m.get("role") == "tool"
                         and "wrote attack.py" in str(m.get("content"))])


# â”€â”€ 7. autonomous assistant: state, persistence, and the pane's wiring â”€â”€â”€â”€â”€â”€
class TestAutonomyState(unittest.TestCase):
    """The autonomy contract in assistant.py. No run, no I/O, no clock.

    Item 7 was wired before it was tested, and the wiring guards the one failure
    mode an unattended harness must not have: a limit that stops clamping, or a
    counter a stale panel can rewind, becomes a run that keeps spending budget
    after the person stopped watching.
    """

    def _rec(self):
        return {"id": "s1", "mode": "agent", "messages": []}

    def test_off_until_a_person_turns_it_on(self):
        st = assistant.autonomy_of(self._rec())
        self.assertFalse(st["enabled"], "a fresh session must never be armed")
        self.assertEqual((st["cycles"], st["failures"]), (0, 0))
        self.assertEqual(st["work_seconds"], 0.0)
        self.assertGreater(st["max_cycles"], 0)
        self.assertGreater(st["max_hours"], 0.0)

    def test_autonomy_of_repairs_a_half_written_record(self):
        """An older or truncated record cannot leave the harness without limits."""
        st = assistant.autonomy_of({"assistantAutonomy": {
            "enabled": True, "max_cycles": 0, "max_hours": 0,
            "work_seconds": None, "failures": -5, "cycles": "3"}})
        self.assertTrue(st["enabled"])
        self.assertEqual(st["max_cycles"], 1, "a zero cycle limit would make every "
                                              "launch refuse and the run unreadable")
        self.assertGreaterEqual(st["max_hours"], 0.1)
        self.assertEqual(st["cycles"], 3, "coerced from the string")
        self.assertEqual(st["failures"], 0, "a negative failure count is not a credit")

    def test_counters_are_not_settable_from_outside(self):
        """The harness owns the counters. A panel posting its last-seen numbers
        after three more turns ran would rewind the budget and buy more rope."""
        rec = self._rec()
        assistant.bump_counters(rec, cycles=5, work_seconds=600)
        st = assistant.save_autonomy(rec, {"cycles": 0, "work_seconds": 0,
                                           "failures": 0, "enabled": True})
        self.assertEqual(st["cycles"], 5)
        self.assertEqual(st["work_seconds"], 600)
        self.assertEqual(st["failures"], 0, "nothing had failed, so nothing to reset")
        self.assertTrue(st["enabled"], "switches and limits are settable; counts are not")

    def test_limits_are_clamped_both_ways(self):
        rec = self._rec()
        st = assistant.save_autonomy(rec, {"max_cycles": 9999, "max_hours": 999})
        self.assertLessEqual(st["max_cycles"], 500)
        self.assertLessEqual(st["max_hours"], 48.0)
        st = assistant.save_autonomy(rec, {"max_cycles": 0, "max_hours": 0})
        self.assertEqual(st["max_cycles"], 1)
        self.assertEqual(st["max_hours"], 0.1)
        st = assistant.save_autonomy(rec, {"max_cycles": "junk"})
        self.assertEqual(st["max_cycles"], 1, "a bad value keeps the last good limit")

    def test_reason_is_stored_but_truncated(self):
        rec = self._rec()
        st = assistant.save_autonomy(rec, {"reason": "x" * 5000})
        self.assertLessEqual(len(st["reason"]), 200)

    def test_unknown_fields_are_ignored(self):
        rec = self._rec()
        before = dict(assistant.autonomy_of(rec))
        st = assistant.save_autonomy(rec, {"messages": [], "transcript": "wipe",
                                           "model": "other"})
        self.assertEqual({k: st[k] for k in before}, before)

    def test_budget_left_is_whichever_comes_first(self):
        full = assistant.AUTONOMY_DEFAULTS
        # cycles exhausted, hours untouched
        ok, why = assistant.budget_left(dict(full, cycles=20, max_cycles=20,
                                             work_seconds=0))
        self.assertFalse(ok)
        self.assertIn("20", why)
        # hours exhausted, cycles untouched
        ok, why = assistant.budget_left(dict(full, cycles=1, max_cycles=20,
                                             work_seconds=5 * 3600, max_hours=5.0))
        self.assertFalse(ok)
        self.assertIn("hour", why)
        # neither
        ok, why = assistant.budget_left(dict(full, cycles=19, max_cycles=20,
                                             work_seconds=60, max_hours=5.0))
        self.assertTrue(ok)
        self.assertEqual(why, "")

    def test_two_failures_in_a_row_is_the_stop_line(self):
        rec = self._rec()
        st = assistant.note_launch(rec, ok=False)
        self.assertEqual(st["failures"], 1)
        st = assistant.note_launch(rec, ok=False)
        self.assertEqual(st["failures"], 2)
        self.assertEqual(st["failures"], assistant.MAX_LAUNCH_FAILURES,
                         "the harness stops on this count; the constant and the "
                         "counter must agree")
        st = assistant.note_launch(rec, ok=True)
        self.assertEqual(st["failures"], 0, "one hiccup after a good run is not two")

    def test_goal_block_is_pinned_outside_the_transcript(self):
        self.assertEqual(assistant.goal_block(self._rec()), {},
                         "no Goal costs nothing")
        rec = self._rec()
        rec[assistant.GOAL_FIELD] = "Ship the meter fix, then write the tests."
        block = assistant.goal_block(rec)
        self.assertIn("Ship the meter fix", block["text"])
        self.assertGreater(block["tokens"], 0)
        self.assertEqual(rec["messages"], [],
                         "the Goal is a record field: compaction rewrites messages "
                         "and would summarise the objective away")

    def test_extract_prompt_takes_the_last_block(self):
        answer = ("Looking at this: the earlier attempt said\n\n"
                  "```\nrun the old tests\n```\n\n"
                  "but that is stale. Here is the next step:\n\n"
                  "```\nFix the clamp in save_autonomy and re-run.\n```\n")
        self.assertEqual(assistant.extract_prompt(answer),
                         "Fix the clamp in save_autonomy and re-run.",
                         "the persona puts the handoff last; an earlier quoted "
                         "block must not be the one the agent runs")

    def test_extract_prompt_contract(self):
        self.assertEqual(assistant.extract_prompt("prose with no block at all"), "",
                         "no block is the absence of a direction, not a direction")
        self.assertEqual(assistant.extract_prompt(""), "")
        self.assertEqual(assistant.extract_prompt("```\nDONE\n```"), assistant.DONE)
        self.assertEqual(assistant.extract_prompt("```python\nContinue.\n```"),
                         "Continue.", "an info-string fence is still a block")
        self.assertEqual(assistant.extract_prompt("```\nhanded over mid-stream"),
                         "handed over mid-stream",
                         "a reply cut off should still deliver its instruction")

    def test_a_block_is_the_only_channel(self):
        """`directive`, the four answers the harness may act on.

        The failure this pins is the one the pane showed as a mystery: the reply
        was cut off, said nothing, and the run carried on anyway. Silence is now
        read as silence, and only the two words the Assistant wrote itself move
        the loop.
        """
        for answer, kind in (
            ("Here is my read.\n\n```\nFix the clamp and re-run.\n```", "prompt"),
            ("On course.\n\n```\nCONTINUE\n```", "continue"),
            ("On course.\n\n```text\nContinue.\n```", "continue"),
            ("On course.\n\n```\n**DONE**\n```", "done"),
            ("On course, nothing to add.", "none"),
            ("", "none"),
            ("```", "none"),
        ):
            with self.subTest(answer=answer):
                self.assertEqual(assistant.directive(answer)["kind"], kind)

    def test_continue_is_the_assistants_word_and_not_the_harnesss(self):
        """What `continue` hands over, and what `none` hands over nothing of."""
        self.assertEqual(assistant.directive("```\nCONTINUE\n```")["text"],
                         assistant.CONTINUE_PROMPT)
        self.assertEqual(assistant.directive("prose with no block")["text"], "",
                         "there is no fallback prompt to invent")
        # A block that says more than the sentinel is a direction, verbatim.
        self.assertEqual(assistant.directive("```\nCONTINUE, but re-run the tests first\n```")
                         ["kind"], "prompt")

    def test_the_sentinel_survives_the_punctuation_models_add(self):
        for spelling in ("DONE", "`DONE`", "**DONE**", "done.", "Done"):
            with self.subTest(spelling=spelling):
                self.assertEqual(assistant.directive(f"```\n{spelling}\n```")["kind"], "done")
        for spelling in ("CONTINUE", "Continue.", "carry on", "KEEP GOING"):
            with self.subTest(spelling=spelling):
                self.assertEqual(assistant.directive(f"```\n{spelling}\n```")["kind"],
                                 "continue")

    def test_every_stop_reason_says_what_failed(self):
        """A run that stops on a reply must name the reply's ending, not just its silence."""
        for status in ("error", "cut", "stopped"):
            self.assertIn(status, assistant.CUT_REASONS)
            self.assertTrue(assistant.CUT_REASONS[status])

    def test_delete_message_bounds(self):
        rec = {"assistant": [{"role": "user", "content": "a"},
                             {"role": "assistant", "content": "b"},
                             {"role": "assistant", "content": "c"}]}
        self.assertFalse(assistant.delete_message(rec, None))
        self.assertFalse(assistant.delete_message(rec, "not a number"))
        self.assertFalse(assistant.delete_message(rec, 3), "past the end")
        self.assertFalse(assistant.delete_message(rec, -1), "no python-style wrap")
        self.assertEqual(len(rec["assistant"]), 3, "a refused delete changes nothing")
        self.assertTrue(assistant.delete_message(rec, "1"), "indexes arrive as strings")
        self.assertEqual([m["content"] for m in rec["assistant"]], ["a", "c"])
        self.assertFalse(assistant.delete_message({"assistant": []}, 0))


class TestAutonomyPersistence(Isolated):
    """Goal and run state against the real store. Still no run is started."""

    def _rec(self):
        rec = store.create(title="autonomy", project=None, model="p/m", mode="agent")
        return store.save(rec)

    def test_store_get_is_a_fresh_read(self):
        """The refused-enable guard depends on this: if get() ever returned a shared
        cached dict, mutating a record before a refusal would arm the run anyway."""
        rec = self._rec()
        sid = rec["id"]
        first = store.get(sid)
        assistant.save_autonomy(first, {"enabled": True, "max_cycles": 42})
        again = store.get(sid)
        # Nothing was saved, so the field is not on disk at all; the mutation
        # died with the dict it was made on.
        self.assertNotIn(assistant.AUTONOMY_FIELD, again,
                         "a mutation of a fetched record must not be visible to the "
                         "next reader until it is saved")
        self.assertIsNot(first, again)

    def test_a_stale_save_cannot_rewind_the_run(self):
        """The bug that made the assistant's 'last 5 turns' come back as 20, in
        the field that matters most: a turn holds a record for minutes while the
        harness drives the counters from another thread."""
        sid = self._rec()["id"]
        stale = store.get(sid)                      # loaded before the run started
        store.patch(sid, assistantAutonomy=dict(assistant.AUTONOMY_DEFAULTS,
                                                enabled=True, cycles=7,
                                                work_seconds=300.0))
        store.save(stale)                           # the turn finishing
        st = assistant.autonomy_of(store.get(sid))
        self.assertEqual(st["cycles"], 7, "the turn's save rewound the cycle count")
        self.assertEqual(st["work_seconds"], 300.0)
        self.assertTrue(st["enabled"])

    def test_a_refused_enable_never_reaches_disk(self):
        from backend import session_runtime
        sid = self._rec()["id"]                     # no Goal set
        out = session_runtime.autonomy_set(sid, enabled=True)
        self.assertFalse(out["ok"])
        self.assertIn("Goal", out["error"])
        self.assertFalse(out["enabled"])
        self.assertFalse(assistant.autonomy_of(store.get(sid))["enabled"],
                         "a refusal that armed the run on disk would start "
                         "spending budget the moment a turn ended")

    def test_goal_and_budget_survive_a_reload(self):
        from backend import session_runtime
        sid = self._rec()["id"]
        session_runtime.goal_set(sid, "Make the context meter honest.")
        st = session_runtime.autonomy_set(sid, max_cycles=3, max_hours=1.5)
        self.assertTrue(st["ok"])
        # autonomy_state() is the flat state; the Goal rides beside it on the
        # record, not inside it.
        reloaded = session_runtime.autonomy_state(sid)
        self.assertEqual(assistant.goal_of(store.get(sid)),
                         "Make the context meter honest.")
        self.assertEqual(reloaded["max_cycles"], 3)
        self.assertAlmostEqual(reloaded["max_hours"], 1.5)
        self.assertFalse(reloaded["enabled"],
                         "setting a budget is not arming a run")

    def test_enabling_is_inert_until_a_turn_ends(self):
        """The chain is driven by the turn epilogue, so flipping the switch cannot
        launch anything by itself. Pinned here because 'do not start a run' is
        otherwise only a habit, not a fact about the code. The switch goes back
        off in cleanup, and no prompt is ever sent, so nothing can run."""
        from backend import session_runtime
        sid = self._rec()["id"]
        session_runtime.goal_set(sid, "Finish the deleted plan item 7.")
        st = session_runtime.autonomy_set(sid, enabled=True)
        self.addCleanup(session_runtime.autonomy_set, sid,
                        enabled=False, reason="test teardown")
        self.assertTrue(st["ok"])
        self.assertTrue(st["enabled"])
        self.assertEqual(st["cycles"], 0)
        self.assertFalse(session_runtime.turn_running(sid))
        self.assertFalse(session_runtime.assistant_running(sid))
        # instant off
        off = session_runtime.autonomy_set(sid, enabled=False)
        self.assertFalse(off["enabled"])
        self.assertFalse(assistant.autonomy_of(store.get(sid))["enabled"])

    def test_reset_clears_the_tally_and_nothing_else(self):
        """The hour budget is accumulated work_seconds, not a wall-clock start,
        so a reset that left the spend behind would end the next run at once. And
        a reset that also took the limits, the Goal or the switch would be the
        panel editing the harness's own state."""
        from backend import session_runtime
        sid = self._rec()["id"]
        session_runtime.goal_set(sid, "Finish the deleted plan item 7.")
        session_runtime.autonomy_set(sid, max_cycles=7, max_hours=2.5)
        rec = store.get(sid)
        assistant.bump_counters(rec, cycles=4, work_seconds=90)
        assistant.note_launch(rec, ok=False)
        assistant.save_autonomy(rec, {"reason": "hit the limit"})
        store.patch(sid, assistantAutonomy=rec[assistant.AUTONOMY_FIELD])
        before = assistant.autonomy_of(store.get(sid))
        self.assertEqual(before["cycles"], 4, "the setup did not reach disk")
        self.assertEqual(before["work_seconds"], 90.0)
        self.assertEqual(before["failures"], 1)

        st = session_runtime.autonomy_reset(sid)
        self.assertEqual(st["cycles"], 0)
        self.assertEqual(st["work_seconds"], 0.0)
        self.assertEqual(st["failures"], 0)
        self.assertEqual(st["reason"], "")
        # what a reset must not touch
        self.assertEqual(st["max_cycles"], 7)
        self.assertAlmostEqual(st["max_hours"], 2.5)
        self.assertFalse(st["enabled"],
                         "reset is not the switch; zeroing the spend must not "
                         "stop a run that is going")
        self.assertEqual(assistant.goal_of(store.get(sid)), "Finish the deleted plan item 7.")
        self.assertEqual(assistant.autonomy_of(store.get(sid))["cycles"], 0,
                         "the reset has to be on disk, not just in the reply")

    def test_the_owned_fields_are_the_harness_and_panel_writers(self):
        """Every field two writers touch must be PRESERVED, or one silently
        reverts the other. New autonomy fields have to join the list."""
        for field in (assistant.GOAL_FIELD, assistant.AUTONOMY_FIELD):
            self.assertIn(field, store.PRESERVED)


# â”€â”€ 7c. the launch gate: the one moment the loop can spend a person's budget â”€â”€
class TestAutonomyLaunchGate(Isolated):
    """``_autonomy_after_assistant`` against the real store, with the agent stubbed.

    The autonomous-cycle tick was wired onto this function's success path with no
    test of its own; the deleted plan item 5 records that as the slice's debt, because the
    rule the tick leans on is the rule that was hardest to get right: a launch that
    did not happen charges no cycle, ends no run, and makes no noise. Every
    assertion below is about a number on disk or an event on the bus. No model, no
    turn, no browser.
    """

    def _rt(self):
        # Imported per call, never at module scope: see the note by the imports.
        from backend import session_runtime
        return session_runtime

    def _armed(self, answer="```text\nDo the next step.\n```", **budget):
        sr = self._rt()
        sid = store.save(store.create(title="gate", project=None, model="p/m",
                                      mode="agent"))["id"]
        sr.goal_set(sid, "Land the remaining slices.")
        sr.autonomy_set(sid, enabled=True, **budget)
        store.patch(sid, assistant=[{"role": "assistant", "content": answer}])
        return sid

    def _drive(self, sid, *, start=None, running=False, answer=None, status="answered"):
        """Run the gate once. Returns (launches, events): what the agent was asked
        for, and what the bus heard. ``start`` is the whole reply start_turn gives
        back, so a refusal is a return value and not an exception.

        ``answer`` is the reply this run produced, which is how the driver hands it
        over; left as None it falls back to the stored last row, the path a caller
        that watched no run takes.
        """
        sr = self._rt()
        launches, events = [], []

        def fake_start(sid_, rec, text, *args, **kwargs):
            # *args/**kwargs on purpose: a refactor of start_turn's signature must
            # not fail the fake, it must fail the assertion on what was passed.
            launches.append({"text": text, "origin": kwargs.get("origin")})
            return {"ok": True} if start is None else start

        class FakeBus:
            def publish(self, sid_, event):
                events.append(event)

        orig = (sr.start_turn, sr.turn_running, sr.turn_bus)

        def restore():
            sr.start_turn, sr.turn_running, sr.turn_bus = orig

        self.addCleanup(restore)
        sr.start_turn = fake_start
        sr.turn_running = lambda s: running
        sr.turn_bus = FakeBus()
        sr._autonomy_after_assistant(sid, store.get(sid), None, answer=answer, status=status)
        return launches, events

    def _ticks(self, events):
        return [e for e in events if e.get("type") == "autonomy_cycle"]

    def test_a_launched_cycle_charges_one_and_announces_one(self):
        sid = self._armed()
        launches, events = self._drive(sid)
        self.assertEqual(len(launches), 1, "an armed run with work to do must launch")
        self.assertEqual(launches[0]["text"], "Do the next step.",
                         "the agent got the Assistant's words, not the Goal")
        self.assertEqual(launches[0]["origin"], "autonomous")
        st = assistant.autonomy_of(store.get(sid))
        self.assertEqual((st["cycles"], st["failures"]), (1, 0))
        ticks = self._ticks(events)
        self.assertEqual(len(ticks), 1, "one launched cycle is one tick")
        self.assertEqual((ticks[0]["sid"], ticks[0]["cycle"]), (sid, 1))

    def test_a_refused_launch_charges_nothing_and_says_nothing(self):
        sid = self._armed()
        launches, events = self._drive(
            sid, start={"ok": False, "error": "no model configured"})
        self.assertEqual(len(launches), 1, "the gate did ask")
        st = assistant.autonomy_of(store.get(sid))
        self.assertEqual(st["cycles"], 0, "a cycle that never started spent budget")
        self.assertEqual(st["failures"], 1)
        self.assertTrue(st["enabled"], "one refusal retries on the next cycle")
        self.assertEqual(self._ticks(events), [],
                         "a tick announced work that never started")

    def test_a_launch_that_lost_the_race_costs_the_run_nothing(self):
        """The person asked something by hand; that turn's epilogue continues the
        chain. Ending the mode here is the bug this branch exists to prevent."""
        sid = self._armed()
        _launches, events = self._drive(
            sid, start={"ok": False, "error": "a turn is already running"})
        st = assistant.autonomy_of(store.get(sid))
        self.assertEqual((st["cycles"], st["failures"]), (0, 0),
                         "a hand-typed question must not spend the run's budget")
        self.assertTrue(st["enabled"])
        self.assertEqual(self._ticks(events), [])

    def test_two_refusals_in_a_row_end_the_run_without_a_tick(self):
        sid = self._armed()
        err = {"ok": False, "error": "no model configured"}
        self._drive(sid, start=err)
        _launches, events = self._drive(sid, start=err)
        st = assistant.autonomy_of(store.get(sid))
        self.assertFalse(st["enabled"], "a run that cannot start keeps being asked")
        self.assertIn("twice in a row", st["reason"])
        self.assertEqual(st["cycles"], 0)
        self.assertEqual(self._ticks(events), [])

    def test_done_ends_the_chain_before_the_agent_is_asked(self):
        sid = self._armed(answer="```text\nDONE\n```")
        launches, events = self._drive(sid)
        self.assertEqual(launches, [], "a met Goal must not start another turn")
        self.assertFalse(assistant.autonomy_of(store.get(sid))["enabled"])
        self.assertEqual(self._ticks(events), [])

    def test_no_block_ends_the_run_and_sends_nothing(self):
        """The bug the person watched: the reply cut off, and the harness sent a
        "Continue." of its own and bought a whole agent turn with it.

        Silence is not a direction. The run ends, the reason says so, and the
        agent is never asked for work nobody wrote down.
        """
        sid = self._armed(answer="The tests still cover the parser. Nothing to add.")
        launches, events = self._drive(sid)
        self.assertEqual(launches, [], "the harness invented a prompt here")
        st = assistant.autonomy_of(store.get(sid))
        self.assertFalse(st["enabled"])
        self.assertIn("no block", st["reason"])
        self.assertEqual(st["cycles"], 0, "a cycle that never launched spent budget")
        self.assertEqual(self._ticks(events), [])

    def test_continue_is_the_assistants_word_or_it_is_not_sent(self):
        """The carry-on still exists, and it arrives only when the reply writes it."""
        sid = self._armed(answer="On course.\n\n```\nCONTINUE\n```")
        launches, _events = self._drive(sid)
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0]["text"], assistant.CONTINUE_PROMPT,
                         "the Assistant's word, expanded to the sentence the agent reads")
        self.assertTrue(assistant.autonomy_of(store.get(sid))["enabled"],
                        "an explicit carry-on is the run going on, not ending")

    def test_a_reply_that_never_arrived_ends_the_run_with_the_reason(self):
        """Status is what separates a shrug from a failure, and both are stops."""
        for status, word in (("error", "failed"), ("cut", "ran out of steps"),
                             ("stopped", "stopped")):
            sid = self._armed(answer="")
            launches, _events = self._drive(sid, answer="", status=status)
            with self.subTest(status=status):
                self.assertEqual(launches, [])
                st = assistant.autonomy_of(store.get(sid))
                self.assertFalse(st["enabled"])
                self.assertIn(word, st["reason"].lower())

    def test_an_unsuccessful_reply_cannot_execute_a_fenced_directive(self):
        """A direction inside a failed or partial reply is not an authorisation."""
        answers = ("```\nCONTINUE\n```", "```\nDONE\n```",
                   "```text\nRun the unattended step.\n```")
        for status in ("error", "cut", "stopped"):
            for answer in answers:
                with self.subTest(status=status, answer=answer):
                    sid = self._armed()
                    launches, events = self._drive(sid, answer=answer, status=status)
                    st = assistant.autonomy_of(store.get(sid))
                    self.assertEqual(launches, [])
                    self.assertFalse(st["enabled"])
                    self.assertEqual(st["reason"], assistant.CUT_REASONS[status])
                    self.assertEqual(st["cycles"], 0)
                    self.assertEqual(self._ticks(events), [])

    def test_any_other_non_success_status_fails_closed(self):
        """Only the two documented success statuses can authorise a handoff."""
        for status in ("", "timeout", "ANSWERED"):
            with self.subTest(status=status):
                sid = self._armed()
                launches, _events = self._drive(
                    sid, answer="```\nDONE\n```", status=status)
                st = assistant.autonomy_of(store.get(sid))
                self.assertEqual(launches, [])
                self.assertFalse(st["enabled"])
                self.assertIn("did not complete successfully", st["reason"])

    def test_an_unterminated_block_never_authorises_autonomous_work(self):
        """Manual extraction may salvage a cut-off block; unattended execution may not."""
        answers = ("```\nCONTINUE\n", "```\nDONE\n",
                   "```text\nRun the unattended step.\n")
        for status in ("answered", "closed"):
            for answer in answers:
                with self.subTest(status=status, answer=answer):
                    sid = self._armed()
                    launches, events = self._drive(sid, answer=answer, status=status)
                    st = assistant.autonomy_of(store.get(sid))
                    self.assertEqual(launches, [])
                    self.assertFalse(st["enabled"])
                    self.assertIn("unterminated", st["reason"])
                    self.assertEqual(st["cycles"], 0)
                    self.assertEqual(self._ticks(events), [])

    def test_closed_is_a_successful_handoff_status(self):
        """The tool-less closing round can still launch work or report the Goal met."""
        sid = self._armed(answer="```text\nDo the closing round's next step.\n```")
        launches, _events = self._drive(
            sid, answer="```text\nDo the closing round's next step.\n```", status="closed")
        self.assertEqual([row["text"] for row in launches],
                         ["Do the closing round's next step."])

        sid = self._armed(answer="```\nDONE\n```")
        launches, _events = self._drive(sid, answer="```\nDONE\n```", status="closed")
        st = assistant.autonomy_of(store.get(sid))
        self.assertEqual(launches, [])
        self.assertFalse(st["enabled"])
        self.assertIn("Goal met", st["reason"])

    def test_a_silent_cycle_does_not_replay_the_last_one_that_spoke(self):
        """The second half of the same bug: with no reply this cycle, the gate used
        to walk back through the stored history and hand over the *previous*
        cycle's block again, so the agent re-ran finished work."""
        sid = self._armed(answer="```text\nthe direction from the cycle before\n```")
        launches, _events = self._drive(sid, answer="", status="cut")
        self.assertEqual(launches, [], "a stale row is not this cycle's direction")
        self.assertFalse(assistant.autonomy_of(store.get(sid))["enabled"])

    def test_the_reply_the_gate_reads_is_the_one_this_run_wrote(self):
        """`_reply_text`, the driver's side of the same rule.

        A step that ended on a tool call is a round of reading, not an answer,
        and its narration must never be what the agent is told to do.
        """
        from backend import session_runtime as sr
        self.assertEqual(sr._reply_text([]), "", "a worker that died wrote nothing")
        self.assertEqual(sr._reply_text([{"text": "let me look", "tools": [
                            {"name": "read_file", "result": "x"}]}]), "",
                         "a cut-off round is not an answer")
        self.assertEqual(sr._reply_text([{"text": "first", "tools": []},
                                         {"text": "```\nDONE\n```", "tools": []}]),
                         "```\nDONE\n```", "the last step is the reply")

    def test_an_exhausted_budget_never_reaches_the_agent(self):
        sid = self._armed(max_cycles=1)
        store.patch(sid, assistantAutonomy=dict(assistant.AUTONOMY_DEFAULTS,
                                                enabled=True, max_cycles=1, cycles=1))
        launches, events = self._drive(sid)
        self.assertEqual(launches, [], "the limit is checked before the spawn")
        st = assistant.autonomy_of(store.get(sid))
        self.assertFalse(st["enabled"])
        self.assertIn("limit", st["reason"])
        self.assertEqual(self._ticks(events), [])
        self.assertEqual(st["cycles"], 1, "hitting the limit must not charge a turn")

    def test_a_manual_question_does_not_disarm_the_run(self):
        sid = self._armed()
        launches, events = self._drive(sid, running=True)
        self.assertEqual(launches, [])
        st = assistant.autonomy_of(store.get(sid))
        self.assertTrue(st["enabled"], "a question typed by hand ended an armed run")
        self.assertEqual((st["cycles"], st["failures"]), (0, 0))
        self.assertEqual(events, [], "nothing happened, so the bus should hear nothing")

    def test_an_unarmed_session_is_inert(self):
        sr = self._rt()
        sid = store.save(store.create(title="off", project=None, model="p/m",
                                      mode="agent"))["id"]
        sr.goal_set(sid, "Land the remaining slices.")
        launches, events = self._drive(sid)
        self.assertEqual(launches, [])
        self.assertEqual(events, [])
        self.assertEqual(assistant.autonomy_of(store.get(sid))["cycles"], 0)


class TestAssistantPaneWiring(unittest.TestCase):
    """The pane and the socket speak the same words. A rename on one side is a
    dead button on the other, and nothing but this test would notice."""

    ROOT = Path(__file__).resolve().parent.parent

    def _read(self, rel):
        return (self.ROOT / rel).read_text(encoding="utf-8")

    def test_the_five_controls_are_in_the_markup(self):
        html = self._read("static/index.html")
        for element in ('id="asGoal"', 'id="asAuto"', 'id="asBudget"', 'id="asReset"',
                        'id="asRun"'):
            self.assertIn(element, html)
        self.assertIn("static/assistant.js", self._read("static/index.html"))

    def test_the_pane_sends_exactly_the_kinds_the_socket_handles(self):
        js = self._read("static/assistant.js")
        py = self._read("backend/routers/chat.py")
        # the pane sends { type: ... }; the socket reads kind or type
        self.assertIn('kind = msg.get("type")', py)
        sent = set(__import__("re").findall(r"send\(\{\s*type:\s*'(assistant_\w+)'", js))
        handled = set(__import__("re").findall(r'kind == "(assistant_\w+)"', py))
        for kind in ("assistant_goal", "assistant_autonomy", "assistant_reset",
                     "assistant_delete", "assistant_send"):
            self.assertIn(kind, sent, f"the pane no longer sends {kind}")
            self.assertIn(kind, handled, f"the socket no longer handles {kind}")
        self.assertEqual(sent - handled, set(),
                         f"the pane sends kinds nobody handles: {sorted(sent - handled)}")

    def test_the_pane_listens_for_the_events_the_server_emits(self):
        js = self._read("static/assistant.js")
        py = self._read("backend/routers/chat.py")
        listened = set(__import__("re").findall(r"case '(assistant_\w+)'", js))
        emitted = set(__import__("re").findall(r'"type": "(assistant_\w+)"', py))
        self.assertIn("assistant_autonomy", listened)
        self.assertIn("assistant_goal", listened)
        self.assertEqual(emitted - listened, set(),
                         "every event the socket emits must reach the pane. The "
                         "pane also listens for the streamed rows the runtime "
                         "publishes directly, so listened is the wider set.")

    def test_send_to_agent_sends_an_index_not_the_text(self):
        """The server re-reads the message from the record, so a stale pane cannot
        hand the agent text that has since been deleted."""
        js = self._read("static/assistant.js")
        self.assertIn("index: +sendBtn.dataset.send", js)
        self.assertNotIn("send({ type: 'assistant_send', message:", js)

    def test_the_run_row_refuses_loudly(self):
        js = self._read("static/assistant.js")
        self.assertIn("autonomy.ok === false", js, "a refused enable must say why")
        self.assertIn("sw.disabled = !autonomy.enabled && !(goal || '').trim();", js,
                      "no Goal, no switch")

    def test_the_seam_into_the_main_pane_is_exported(self):
        app = self._read("static/app.js")
        js = self._read("static/assistant.js")
        # app.js owns the socket and hands the pane a sender; the pane publishes
        # itself as window.TacitAssistant for the main pane to route into.
        self.assertIn("sendMessage: (obj) => { if (ws && ws.readyState === 1)"
                      " ws.send(JSON.stringify(obj)); },", app)
        self.assertIn("window.Tacit && window.Tacit.sendMessage &&"
                      " window.Tacit.sendMessage(obj)", js)
        self.assertIn("window.TacitAssistant = { handle, sessionChanged, load,"
                      " togglePanel, setExternalBusy };", js)
        # and the main pane routes every assistant event to it
        self.assertIn("window.TacitAssistant.handle(m)", app)
        self.assertIn("window.TacitAssistant.setExternalBusy(m.assistantBusy)", app)
        self.assertIn("window.TacitAssistant.sessionChanged(activeId)", app)


class TestMcpPaneWiring(unittest.TestCase):
    """The panel is a second pair of hands on the same three things the backend
    already governs: the server list, the enabled switch, and the pins. Nothing in
    the Python can tell that the button was never wired, that the published demo
    forgot to load the script, or that the markup emits a class the stylesheet has
    no rule for, and all three fail silently, in the dark, on someone's machine.
    """

    ROOT = Path(__file__).resolve().parent.parent

    def _read(self, rel):
        return (self.ROOT / rel).read_text(encoding="utf-8")

    def test_the_markup_and_the_script_are_both_there(self):
        html = self._read("static/index.html")
        for element in ('id="mcpToggle"', 'id="mcpPanel"', 'id="mcpList"',
                        'id="mcpSub"', 'id="mcpClose"', 'id="mcpSettingsBtn"'):
            self.assertIn(element, html, f"{element} is gone from the markup")
        self.assertIn('/static/mcp.js', html)

    def test_the_published_demo_loads_it_too(self):
        # The demo is a separate shell that lists every app script by hand. A panel
        # that works in the app and not in the demo is a panel nobody can try.
        self.assertIn('/static/mcp.js', self._read("scripts/demo_shell.py"))

    def test_a_tool_is_drawn_inside_the_server_that_owns_it(self):
        """The Settings tab used to render one flat list of every discovered tool
        under a `Discovered tools` heading, each row wearing a `server_id` badge.
        With two servers that reads as a single pool: the pin, the token cost and
        the switch all belong to a (server, tool) pair, and the list showed the
        name as if it were the thing you were pinning.

        The Python cannot see this. It hands the same rows to either shape, and
        both render without an error.
        """
        plat = self._read("static/platform.js")
        self.assertIn("t.server_id === sid", plat,
                      "nothing groups the rows by server any more")
        start = plat.index("const serverCard")
        card = plat[start:plat.index("panel.innerHTML", start)]
        self.assertIn("toolsOf(s.id)", card, "the card does not pick its own tools")
        self.assertIn("ts.map(toolRow)", card,
                      "the card's tools are rendered outside the card")
        self.assertIn('data-server="${esc(t.server_id)}"', plat,
                      "a row cannot be checked against the card holding it")
        # One place may draw a row, or a tool appears twice under two servers.
        self.assertEqual(plat.count("map(toolRow)"), 1,
                         "toolRow is mapped in more than one place")
        self.assertNotIn("Discovered tools", plat,
                         "the flat all-servers list is back")

    def test_every_state_the_backend_reports_has_a_colour(self):
        """The dot's class is the state string, interpolated at runtime, so the
        class test above cannot see it. A state with no rule renders an invisible
        dot, which reads as a server that is not running."""
        css = self._read("static/style.css")
        py = self._read("backend/mcp_registry.py")
        states = set(re.findall(r'"state":\s*"(\w+)"', py))
        self.assertTrue(states, "found no states to check")
        missing = {s for s in states if f".mcp-dot.{s}" not in css}
        self.assertEqual(missing, set(),
                         f"the registry reports {sorted(missing)} with no dot rule")

    def test_the_settings_button_opens_the_tab_it_claims(self):
        js = self._read("static/mcp.js")
        plat = self._read("static/platform.js")
        self.assertIn("window.TacitPlatform.openTab('mcp')", js)
        self.assertIn("openTab", plat, "platform.js no longer defines openTab")
        # The advanced tabs are built at runtime from a list in platform.js rather
        # than written into index.html, so 'mcp' has to be registered there or the
        # query in openTab finds no button, returns early, and the overlay opens on
        # whatever tab was visited last.
        self.assertRegex(plat, r"\{\s*id:\s*'mcp',\s*label:\s*'MCP',\s*advanced:\s*true\s*\}",
                         "there is no advanced Settings tab named mcp to open")
        # and because it is an advanced tab, openTab has to raise that switch itself:
        # someone who has never opened it would otherwise click a hidden button and
        # watch nothing happen.
        body = plat[plat.index("function openTab"):]
        self.assertIn("advToggle", body, "openTab no longer uncovers the advanced tabs first")
        self.assertIn("btn.click()", body, "openTab never selects the tab it was asked for")

    def test_every_endpoint_the_panel_calls_is_routed(self):
        """The panel's URLs are written as template literals rather than string
        concatenation precisely so this check can see the whole path: a call built
        out of pieces is invisible to a reader, and a route renamed on one side of
        the seam fails at click time with a 404 nobody thinks to trace back."""
        js = self._read("static/mcp.js")
        py = self._read("backend/routers/mcp.py")
        called = set(re.findall(r"""api\(['"`](/api/mcp/[^'"`]*)['"`]""", js))
        self.assertTrue(called, "found no MCP calls in the panel at all")
        routed = re.findall(r'@router\.\w+\("(/api/mcp/[^"]+)"\)', py)
        patterns = [re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", r) + "$") for r in routed]
        for call in sorted(called):
            # `${encodeURIComponent(id)}` is a segment, exactly like `{sid}` is
            probe = re.sub(r"\$\{[^}]+\}", "x", call)
            self.assertTrue(any(p.match(probe) for p in patterns),
                            f"the panel calls {call}, which nothing routes")

    def test_the_classes_the_panel_emits_are_styled(self):
        """The bug this test exists for: the row markup used `.off` and `.mcp-dot`
        while the stylesheet defined `.mcp-off` and `.mcp-state`. Both files parsed,
        the panel rendered, and it simply looked like nothing was there."""
        js = self._read("static/mcp.js")
        css = self._read("static/style.css")
        emitted = set()
        for attr in re.findall(r'class="([^"]*)"', js):
            for token in re.split(r"\s+|\$\{[^}]*\}", attr):
                if re.fullmatch(r"mcp-[a-z][a-z-]*", token):
                    emitted.add(token)
        self.assertTrue(emitted, "no mcp- classes found in the panel markup at all")
        missing = {c for c in emitted if "." + c not in css}
        self.assertEqual(missing, set(),
                         f"the panel emits {sorted(missing)} with no rule in style.css")


if __name__ == "__main__":
    unittest.main()
