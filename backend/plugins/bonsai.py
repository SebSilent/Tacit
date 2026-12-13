"""Bonsai: a standalone harness for the 16k Bonsai model, served at /bonsai.

This plugin is deliberately inert with respect to the main Tacit agent. Enabling
it does exactly two things and nothing else:

  1. mounts the Bonsai harness sub-app at /bonsai (backend/bonsai_harness.py),
     a self-contained UI that reuses Tacit's engine/store/session_memory and
     runs every turn with session-episodic memory always on; and
  2. surfaces an "Open /bonsai" button in the Plugins panel (the parent reads the
     mount list from plugin_manager.collect_mounts()).

It contributes NO tools to the main agent, NO profile, and NO prompt changes -
so main Tacit behaves exactly as if this plugin did not exist. The harness owns
its own memory API; it does not need the main agent to carry a `memory` or
`bonsai` tool. That isolation is the whole point: Bonsai is a separate harness,
not a mode of the main agent.
"""

from __future__ import annotations

PLUGIN = {
    "id": "bonsai",
    "name": "Bonsai Harness",
    "description": "A standalone /bonsai web harness for the 16k Bonsai model with "
                   "persistent session memory. Inert to the main agent: enabling it "
                   "only mounts /bonsai and adds an Open button - no tools, profile "
                   "or prompt changes to main Tacit.",
    "version": "2.0",
    "permissions": ["model", "filesystem", "storage"],
    "token_budget": 0,
    "settings": [],
}


def mount():
    """Serve the Bonsai harness as a sub-app at /bonsai on the parent server.

    Same process, same Tacit modules - the harness reuses the engine, the session
    store and session_memory, and always runs with memory on. Returns the mount
    contract (prefix, asgi_app) that plugin_manager.collect_mounts() picks up.
    """
    from backend import bonsai_harness
    return "/bonsai", bonsai_harness.build_app()
