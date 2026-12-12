"""Profiles: named bundles of the optional capabilities.

Tacit's cost is made of parts you choose: which plugins are on, how much memory
is allowed into the prompt, and whether MCP tools are injected eagerly. A profile
is those choices captured under a name, so switching between "as small as
possible" and "everything on" is one action with a known price.

Stored in ``~/.tacit/profiles.json``. The token cost of every profile is computed
before you apply it, using the same estimator as the dashboard.
"""

from __future__ import annotations

import copy

from . import audit, config, mcp_registry, memory_store, plugin_manager, providers, session_memory, tokens

# The seven tools a bare harness ships with: read, write, edit, shell, grep,
# list, glob. A profile can restrict the tool set to exactly these.
CORE_TOOLS = ("read_file", "write_file", "edit_file", "run_shell",
              "grep_files", "list_files", "glob_files")

BUILTIN = {
    "minimal": {
        "label": "Minimal",
        "description": "Seven core tools, nothing else. The smallest fixed prompt available.",
        "plugins": [],
        "memory_budget": 0,
        "mcp_direct": False,
        "tools": list(CORE_TOOLS),
        "capabilities": {"sandbox": "none", "memory": "off", "learning": "learn-off"},
    },
    "default": {
        "label": "Default",
        "description": "All tools, no memory, no sandbox, nothing learned. The default.",
        "plugins": [],
        "memory_budget": 0,
        "mcp_direct": False,
        "tools": None,
        "capabilities": {"sandbox": "none", "memory": "off", "learning": "learn-off"},
    },
    "safe": {
        "label": "Safe",
        "description": "Micro sandbox, memory limited to what you wrote or approved.",
        "plugins": [],
        "memory_budget": memory_store.DEFAULT_BUDGET,
        "mcp_direct": False,
        "tools": None,
        "capabilities": {"sandbox": "tacit-micro", "memory": "explicit",
                         "learning": "learn-off"},
    },
    "power-isolation": {
        "label": "Power isolation",
        "description": "The strongest isolation Tacit can provide on this OS, plus "
                       "explicit memory. Nothing external is required.",
        "plugins": [],
        "memory_budget": memory_store.DEFAULT_BUDGET,
        "mcp_direct": False,
        "tools": None,
        "capabilities": {"sandbox": "tacit-micro", "memory": "explicit",
                         "learning": "learn-off"},
    },
    "power-memory": {
        "label": "Power memory",
        "description": "Every memory feature Tacit implements: explicit notes plus "
                       "just-in-time retrieval. Sandbox left to you.",
        "plugins": [],
        "memory_budget": memory_store.DEFAULT_BUDGET,
        "mcp_direct": False,
        "tools": None,
        "capabilities": {"sandbox": "none", "memory": "full", "learning": "learn-off"},
    },
    "full": {
        "label": "Full",
        "description": "Isolation, every memory feature. All of it implemented "
                       "inside Tacit.",
        "plugins": [],
        "memory_budget": memory_store.DEFAULT_BUDGET,
        "mcp_direct": False,
        "tools": None,
        "capabilities": {"sandbox": "tacit-micro", "memory": "full", "learning": "learn-off"},
    },
}

DEFAULT_PROFILE = "default"

# Bonsai is a conditional built-in, not an always-visible profile: its tiny
# prompt and bundled tool are useful only while that plugin is enabled. It keeps
# `tools=None`, the complete default registry. "Tiny" refers to the standing
# instructions, not a false claim that twenty-one schemas cost less than
# Minimal's seven.
CONDITIONAL = {
    "bonsai": {
        "label": "Bonsai",
        "description": "Tiny standing prompt, every default tool, and the Bonsai file-at-a-time "
                       "workflow. Visible while the Bonsai plugin is enabled.",
        "plugins": ["bonsai"],
        "memory_budget": 0,
        "session_memory": True,   # 16k window = throughput, not memory (session_memory)
        "mcp_direct": False,
        "tools": None,
        "capabilities": {"sandbox": "none", "memory": "off", "learning": "learn-off"},
        "prompt": "bonsai",
        "compact": True,
    },
}

# The Bonsai workflow is file-at-a-time through the `bonsai` tool plus the core
# file/shell tools. The profile advertises compact schemas for exactly those,
# while every default tool stays enabled and callable (nothing is disabled the
# way Minimal disables tools). These are the extra bonsai arguments a compact
# schema must keep so the model can still drive the workflow.
BONSAI_EXTRA = ("path", "prompt", "goal", "files", "conventions")

# Names from earlier builds, so an existing profiles.json keeps working. "silent" was the name
# the default profile carried before it took its current name; "default" itself needs no entry
# because it is the canonical name now.
LEGACY_NAMES = {"lean": "default", "silent": "default", "assisted": "safe",
                "everything": "full", "dsh": "power-isolation",
                "hermes": "power-memory"}


def load() -> dict:
    data = config.read_json(config.PROFILES_FILE, {})
    if not isinstance(data, dict):
        data = {}
    custom = data.get("profiles")
    if not isinstance(custom, dict):
        custom = {}
    active = data.get("active") or DEFAULT_PROFILE
    active = LEGACY_NAMES.get(active, active)
    return {"active": active, "profiles": custom}


def save(data: dict) -> None:
    config.write_json(config.PROFILES_FILE, data)


def _all() -> dict:
    """Built-ins plus any the user saved. Custom names may shadow nothing."""
    data = load()
    out = {name: dict(cfg, builtin=True) for name, cfg in BUILTIN.items()}
    for name, cfg in CONDITIONAL.items():
        # The profile is offered only while its owning plugin is enabled. A
        # stale active name is harmless: active_variant then resolves standard.
        if plugin_manager.is_enabled(name):
            out[name] = dict(cfg, builtin=True)
    for name, cfg in data["profiles"].items():
        if name not in out:
            out[name] = dict(cfg, builtin=False)
    return out


def _plugin_tool_tokens(plugin_id: str) -> int:
    """The real schema cost of a plugin's tools, not its declared budget."""
    return tokens.estimate_tools_tokens(plugin_manager.tool_schemas(plugin_id))


def _tool_set(cfg: dict) -> list[dict]:
    """The tool schemas a profile leaves enabled."""
    from . import agent

    by_name = {t["function"]["name"]: t for t in agent.TOOLS}
    wanted = cfg.get("tools")
    names = list(by_name) if wanted is None else [n for n in wanted if n in by_name]
    # The memory schemas are not part of the base set: cost_of prices them in
    # the memory bucket, from the mode that offers them. Counting them here as
    # well billed them twice and made a memory-off profile look like it carried
    # the memory tools it does not actually offer.
    from . import agent as _agent
    # The archive reader rides its own switch, off by default: billing it to a
    # profile that does not offer it is the same double-count the memory
    # schemas got above, so it is priced only where the switch is on.
    if not config.archive_tool():
        names = [n for n in names if n != _agent.ARCHIVE_TOOL]
    return [by_name[n] for n in names if n not in _agent.MEMORY_TOOL_NAMES]


def _tool_names() -> set[str]:
    from . import agent

    return {t["function"]["name"] for t in agent.TOOLS}


def _strip_desc(node) -> None:
    if isinstance(node, dict):
        node.pop("description", None)
        for value in node.values():
            _strip_desc(value)
    elif isinstance(node, list):
        for value in node:
            _strip_desc(value)


def compact_tool_schema(tool: dict, keep_extra=()) -> dict:
    """A terse schema: name-as-description, required params only, no prose.

    The dispatch boundary is unchanged — every argument a tool accepts still
    works — so this only shrinks what the model is *shown*, not what it may call.
    `keep_extra` retains named optional parameters a workflow needs (Bonsai's
    path/prompt/goal/files), which a required-only reduction would otherwise drop.
    """
    out = copy.deepcopy(tool)
    fn = out["function"]
    fn["description"] = fn["name"].replace("_", " ")
    params = fn.get("parameters") or {}
    props = params.get("properties") or {}
    required = list(params.get("required") or [])
    keep_names = list(required) + [k for k in keep_extra if k in props and k not in required]
    kept = {}
    for key in keep_names:
        spec = copy.deepcopy(props.get(key) or {"type": "string"})
        _strip_desc(spec)
        kept[key] = spec
    if kept:
        new_params = {"type": "object", "properties": kept}
        if required:
            new_params["required"] = required
        fn["parameters"] = new_params
    else:
        fn.pop("parameters", None)
    return out


def bonsai_advertised(full_rows: list[dict]) -> list[dict]:
    """The compact schemas the Bonsai profile puts in front of the model.

    Core file/shell tools plus the Bonsai tool, each compacted. Every other
    enabled tool remains callable; it is simply not advertised, which is what
    keeps the standing cost near Minimal while the tool set stays default-wide.
    """
    out = []
    for tool in full_rows:
        name = tool["function"]["name"]
        if name in CORE_TOOLS:
            out.append(compact_tool_schema(tool))
        elif name == "bonsai":
            out.append(compact_tool_schema(tool, keep_extra=BONSAI_EXTRA))
    return out


def cost_of(cfg: dict) -> dict:
    """Estimated fixed prompt cost of a profile, split by source.

    This is the whole standing cost: the base prompt, the tool schemas the
    profile leaves enabled, and any extras (plugins, memory, eager MCP).
    """
    try:
        from .ai import prompts

        prompt_tokens = tokens.estimate_tokens(prompts.system_prompt(
            None, False, chat=False, variant=str(cfg.get("prompt") or "") or None))
    except Exception:  # noqa: BLE001
        prompt_tokens = 0

    enabled = list(cfg.get("plugins") or [])
    compact_plugin_count = 0
    if cfg.get("compact"):
        # Bonsai advertises compact core schemas plus the compact Bonsai tool.
        # The price follows what the model is shown, not the full registry that
        # stays callable underneath.
        chosen = [compact_tool_schema(t) for t in _tool_set(cfg)
                  if t["function"]["name"] in CORE_TOOLS]
        tool_tokens = tokens.estimate_tools_tokens(chosen)
        plug = [compact_tool_schema(t, keep_extra=BONSAI_EXTRA)
                for pid in enabled for t in plugin_manager.tool_schemas(pid)
                if t["function"]["name"] == "bonsai"]
        plugin_tokens = tokens.estimate_tools_tokens(plug)
        compact_plugin_count = len(plug)
    else:
        chosen = _tool_set(cfg)
        tool_tokens = tokens.estimate_tools_tokens(chosen)
        plugin_tokens = sum(_plugin_tool_tokens(pid) for pid in enabled)

    # Memory is priced from the mode the profile selects, not from a plugin:
    # one switch decides both what is injected and what the agent may call, so
    # one switch decides the cost too.
    from . import agent as _agent
    from . import memory_modes as _mm
    budget = int(cfg.get("memory_budget") or 0)
    mode = str((cfg.get("capabilities") or {}).get("memory") or "off")
    memory_tokens = 0
    memory_tools: list[dict] = []
    if mode != "off":
        # The memory schemas ride with the mode, measured from the real tool
        # definitions rather than a constant that would drift. `memory_recall`
        # is counted only for a mode that would actually offer it. They are
        # billed here and not in the base set, so the mode is the only place
        # their price appears.
        memory_tools = [t for t in _agent.TOOLS
                        if t["function"]["name"] in _agent.MEMORY_TOOL_NAMES
                        and (t["function"]["name"] != _agent.MEMORY_RECALL
                             or mode in _mm.RETRIEVAL_MODES)]
        memory_tokens = tokens.estimate_tools_tokens(memory_tools)
        if budget > 0:
            available = sum(int(r.get("token_estimate") or 0)
                            for r in memory_store.list_memories(enabled=True, limit=2000))
            memory_tokens += min(budget, available)

    mcp_tokens = 0
    try:
        report = mcp_registry.injection_report()
        mcp_tokens = report["injected_tokens"] if cfg.get("mcp_direct") else 0
    except Exception:  # noqa: BLE001
        pass

    # `tool_count` is what the profile actually puts in front of the model: the
    # base set plus the memory schemas its mode offers. That is the number the
    # README's profile table publishes (20 default, 21 explicit, 22 full).
    return {"prompt": prompt_tokens, "tools": tool_tokens,
            "tool_count": len(chosen) + len(memory_tools) + compact_plugin_count,
            "plugins": plugin_tokens, "memory": memory_tokens, "mcp": mcp_tokens,
            "total": prompt_tokens + tool_tokens + plugin_tokens + memory_tokens + mcp_tokens,
            "exact": tokens.exact()}


def list_profiles() -> list[dict]:
    data = load()
    rows = []
    for name, cfg in _all().items():
        cost = cost_of(cfg)
        rows.append({
            "name": name,
            "label": cfg.get("label") or name.title(),
            "description": cfg.get("description") or "",
            "builtin": bool(cfg.get("builtin")),
            "active": name == data["active"],
            "plugins": list(cfg.get("plugins") or []),
            "memory_budget": int(cfg.get("memory_budget") or 0),
            "mcp_direct": bool(cfg.get("mcp_direct")),
            "tools": cfg.get("tools"),
            "tool_count": cost["tool_count"],
            "cost": cost,
            "cost_display": tokens.label(cost["total"]),
        })
    rows.sort(key=lambda r: (not r["builtin"], r["cost"]["total"], r["name"]))
    return rows


def active_variant() -> str:
    """The active profile's prompt variant, or '' for the standing prompt.

    Resolved through `_all`, so disabling Bonsai immediately restores the
    standard prompt even before the stale active name is cleaned up.
    """
    active = load().get("active") or DEFAULT_PROFILE
    return str((_all().get(active) or {}).get("prompt") or "")


def deactivate(name: str) -> bool:
    """Forget a conditional active profile when its plugin is switched off."""
    data = load()
    if data.get("active") != name:
        return False
    data["active"] = DEFAULT_PROFILE
    save(data)
    if name == "bonsai":
        session_memory.set_enabled(False)   # the profile owned the toggle
    return True


def current() -> dict:
    """The live state, expressed in the same shape as a profile."""
    enabled = [p["id"] for p in plugin_manager.list_plugins() if p["enabled"]]
    try:
        direct = bool(mcp_registry.settings().get("direct_mode"))
    except Exception:  # noqa: BLE001
        direct = False
    disabled = set(config.prefs().get("disabledTools") or [])
    live_tools = sorted(_tool_names() - disabled)
    tools = live_tools if set(live_tools) != _tool_names() else None
    return {"plugins": enabled, "memory_budget": memory_store.budget(),
            "mcp_direct": direct, "tools": tools, "tool_count": len(live_tools)}


def apply(name: str) -> dict:
    """Switch to a profile, and report honestly what it could not turn on.

    A profile is a bundle of choices. If one of them cannot be honoured, the rest
    still apply and the one that failed is named with its reason. A profile never
    silently gives you less than it claims.
    """
    name = LEGACY_NAMES.get(name, name)
    cfg = _all().get(name)
    if cfg is None:
        return {"ok": False, "error": f"no profile '{name}'"}

    applied, skipped = {}, []

    # capabilities first, so memory mode and budget are in place before the
    # plugins and the toolset are decided
    caps = dict(cfg.get("capabilities") or {})
    for kind in ("sandbox", "memory", "learning"):
        if kind not in caps:
            continue
        wanted = caps[kind]
        row = providers.get(wanted, kind)
        if row is None or not row["implemented"] or not row["available"]:
            skipped.append({"what": kind, "wanted": wanted,
                            "why": (row or {}).get("reason")
                                   or ("Tacit has no adapter for this yet"
                                       if row else "unknown backend")})
            continue
        if kind == "sandbox":
            providers.save({"sandbox": {"backend": wanted}})
        elif kind == "memory":
            providers.save({"memory": {"mode": wanted,
                                        "budget": int(cfg.get("memory_budget") or 0)}})
        else:
            providers.save({"learning": {"mode": wanted}})
            # Stage 8: the analyzer worker follows the learning mode a
            # profile selects, the same way the learning route does.
            from . import analyzer
            analyzer.sync_worker()
        applied[kind] = wanted

    # Memory needs no plugin: the mode applied above is what gives the agent
    # its memory tools and takes them away (see agent.tools_for). The plugin
    # bundles are only the optional extras that genuinely are plugins.
    wanted_plugins = list(cfg.get("plugins") or [])
    known = {p["id"] for p in plugin_manager.list_plugins()}
    for pid in known:
        if pid in wanted_plugins:
            plugin_manager.enable(pid)
        else:
            plugin_manager.disable(pid)
    memory_store.set_budget(int(cfg.get("memory_budget") or 0))
    # Session-episodic memory rides with the profile that asks for it (Bonsai):
    # the durable store stays as configured; this is the per-session tier that
    # pages old turns back into the small working window.
    session_memory.set_enabled(bool(cfg.get("session_memory")))
    try:
        mcp_registry.save_settings({"direct_mode": bool(cfg.get("mcp_direct"))})
    except Exception:  # noqa: BLE001
        pass

    want_tools = cfg.get("tools")
    disabled = [] if want_tools is None else sorted(_tool_names() - set(want_tools))
    config.save_prefs({"disabledTools": disabled})

    data = load()
    data["active"] = name
    save(data)
    audit.record("profile_applied", mode=name, status="ok" if not skipped else "partial",
                 applied=applied, skipped=[s["what"] for s in skipped])
    return {"ok": True, "active": name, "applied": applied, "skipped": skipped,
            "applied_now": current(), "cost": cost_of(cfg)}


def capture(name: str, label: str = "", description: str = "") -> dict:
    """Save the current state as a reusable profile."""
    clean = str(name or "").strip().lower().replace(" ", "-")
    if not clean:
        return {"ok": False, "error": "a profile name is required"}
    # A legacy name is an alias of a built-in, so captures under it would shadow the real one.
    clean = LEGACY_NAMES.get(clean, clean)
    if clean in BUILTIN or clean in CONDITIONAL:
        return {"ok": False, "error": f"'{clean}' is a built-in profile"}
    data = load()
    state = current()
    data["profiles"][clean] = {
        "label": label.strip() or clean.title(),
        "description": description.strip() or "Saved from the current configuration.",
        "plugins": state["plugins"],
        "memory_budget": state["memory_budget"],
        "mcp_direct": state["mcp_direct"],
    }
    save(data)
    return {"ok": True, "name": clean, "profiles": list_profiles()}


def delete(name: str) -> dict:
    # Legacy names resolve before anything else: "delete silent" targets the built-in now called
    # default, and must be refused for the same reason.
    name = LEGACY_NAMES.get(name, name)
    if name in BUILTIN or name in CONDITIONAL:
        return {"ok": False, "error": "built-in profiles cannot be deleted"}
    data = load()
    if name not in data["profiles"]:
        return {"ok": False, "error": f"no profile '{name}'"}
    del data["profiles"][name]
    if data.get("active") == name:
        data["active"] = DEFAULT_PROFILE
    save(data)
    return {"ok": True, "removed": name}
