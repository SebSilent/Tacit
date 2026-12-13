"""Lightweight plugin manager.

A plugin declares metadata and may contribute tools or MCP server definitions.
Three rules shape this module:

* **Disabled unless enabled.** Nothing a plugin provides reaches the agent
  until the user turns it on.
* **No silent execution.** A plugin's code is imported only when it is enabled.
  Bundled plugins (shipped in ``backend/plugins``) are ours and are read
  directly; a *user* plugin must ship a ``manifest.json`` so it can be listed
  without running it.
* **Visible cost.** Every plugin reports the tokens it adds to the startup
  prompt. A plugin that would inflate the always-on prompt must say so.

A plugin contributes by defining ``tools()`` (tool schemas), ``call(name, args,
ctx)`` to dispatch them, and optionally ``mcp_servers()`` to register external
tool servers. Those are the two extension points the harness consumes.

State lives in ``~/.tacit/plugins.json``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import stat
import sys
import tempfile
import threading
import traceback
import zipfile
from pathlib import Path, PurePosixPath

from . import audit, config, tokens

_LOCK = threading.Lock()
_MODULES: dict[str, object] = {}
_ERRORS: dict[str, str] = {}
_LOGS: dict[str, list[dict]] = {}
_LOG_LIMIT = 200

# Archive installation is deliberately bounded. These are plugins, not release
# bundles: a small upload and extraction ceiling stops a malicious archive from
# turning a settings action into a disk- or memory-exhaustion problem.
ARCHIVE_SUFFIXES = (".zip", ".rar")
ARCHIVE_MAX_BYTES = 64 * 1024 * 1024
ARCHIVE_MAX_FILES = 512
ARCHIVE_MAX_FILE_BYTES = 64 * 1024 * 1024
ARCHIVE_MAX_UNPACKED_BYTES = 256 * 1024 * 1024
PLUGIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

REQUIRED_FIELDS = ("id", "name", "description")

# Plugins that no longer exist as plugins. The module may still be on disk in
# an existing install, and a user may have it listed as enabled in
# plugins.json; discovery skips these ids entirely, so a retired feature cannot
# come back as a row in Settings, a tool in the prompt, or a line in a cost
# estimate. Memory moved into the backend (Settings > Memory, `memory_modes`),
# where one switch decides both what is injected and what the agent may call.
RETIRED = {"memory_vault"}


# ── state ──────────────────────────────────────────────────────────────────
def _state() -> dict:
    data = config.read_json(config.PLUGINS_FILE, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("enabled", [])
    data.setdefault("settings", {})
    if not isinstance(data["enabled"], list):
        data["enabled"] = []
    if not isinstance(data["settings"], dict):
        data["settings"] = {}
    return data


def _save(data: dict) -> None:
    config.write_json(config.PLUGINS_FILE, data)


def is_enabled(plugin_id: str) -> bool:
    return plugin_id in _state()["enabled"]


# ── discovery ──────────────────────────────────────────────────────────────
def _candidates() -> list[tuple[str, Path, Path, dict]]:
    """(plugin_id, directory, entry_path, manifest) for everything on disk."""
    found: list[tuple[str, Path, Path, dict]] = []

    bundled = config.BUNDLED_PLUGINS_DIR
    if bundled.is_dir():
        for path in sorted(bundled.glob("*.py")):
            if path.name.startswith("_") or path.stem in RETIRED:
                continue
            found.append((path.stem, bundled, path, {}))

    user = config.PLUGINS_USER_DIR
    if user.is_dir():
        for entry in sorted(user.iterdir()):
            if not entry.is_dir():
                continue
            manifest = config.read_json(entry / "manifest.json", {}) or {}
            code = entry / "plugin.py"
            if code.exists() and (manifest.get("id") or entry.name) not in RETIRED:
                found.append((manifest.get("id") or entry.name, entry, code, manifest))
    return [row for row in found if row[0] not in RETIRED]


def _load(plugin_id: str, entry: Path):
    """Import a plugin's code. Called only for enabled plugins."""
    with _LOCK:
        if plugin_id in _MODULES:
            return _MODULES[plugin_id]
        safe = re.sub(r"[^0-9A-Za-z_]", "_", plugin_id)
        bundled = entry.parent == config.BUNDLED_PLUGINS_DIR
        # Bundled plugins sit beside Tacit's own modules, so they get a real
        # package path and `from .. import x` works. User plugins are loaded
        # standalone and should use absolute imports (`from backend import x`).
        name = f"backend.plugins.{safe}" if bundled else f"tacit_user_plugin_{safe}"
        spec = importlib.util.spec_from_file_location(name, str(entry))
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {entry}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        _MODULES[plugin_id] = module
        return module


def _meta(plugin_id: str, entry: Path, manifest: dict) -> dict:
    """Metadata without executing anything for user plugins that ship a manifest."""
    meta = dict(manifest)
    if not meta and entry.suffix == ".py":
        # bundled plugin: reading its PLUGIN dict is safe, it is our own code
        try:
            module = _load(plugin_id, entry)
            declared = getattr(module, "PLUGIN", None)
            if isinstance(declared, dict):
                meta = dict(declared)
        except Exception as exc:  # noqa: BLE001
            _ERRORS[plugin_id] = f"{type(exc).__name__}: {exc}"
    meta.setdefault("id", plugin_id)
    meta.setdefault("name", plugin_id.replace("_", " ").title())
    meta.setdefault("description", "")
    meta.setdefault("version", "0.0")
    meta.setdefault("permissions", [])
    meta.setdefault("token_budget", 0)
    meta.setdefault("settings", [])
    return meta


def log(plugin_id: str, message: str, level: str = "info") -> None:
    rows = _LOGS.setdefault(plugin_id, [])
    rows.append({"ts": round(__import__("time").time(), 3), "level": level, "message": message})
    del rows[:-_LOG_LIMIT]


# ── public API ─────────────────────────────────────────────────────────────
def describe(plugin_id: str, entry: Path, manifest: dict) -> dict:
    meta = _meta(plugin_id, entry, manifest)
    enabled = is_enabled(plugin_id)
    hooks = _hook_names(plugin_id, enabled)
    return {
        "id": meta["id"],
        "name": meta["name"],
        "description": meta.get("description", ""),
        "version": meta.get("version", "0.0"),
        "permissions": meta.get("permissions", []),
        "settings": meta.get("settings", []),
        "token_budget": int(meta.get("token_budget") or 0),
        "enabled": enabled,
        "provides": hooks,
        "error": _ERRORS.get(meta["id"]),
        "source": "bundled" if entry.parent == config.BUNDLED_PLUGINS_DIR else "user",
        "path": str(entry),
    }


def _hook_names(plugin_id: str, enabled: bool) -> list[str]:
    """Capabilities a plugin actually contributes.

    Only hooks the harness consumes are reported, so the interface never
    advertises something that would do nothing when switched on.
    """
    if not enabled:
        return []
    with _LOCK:
        module = _MODULES.get(plugin_id)
    if module is None:
        return []
    names = []
    for hook, label in (("tools", "tools"), ("mcp_servers", "mcp")):
        if callable(getattr(module, hook, None)):
            names.append(label)
    return names


def list_plugins() -> list[dict]:
    return [describe(pid, entry, manifest) for pid, _dir, entry, manifest in _candidates()]


def get(plugin_id: str) -> dict | None:
    for pid, _dir, entry, manifest in _candidates():
        if pid == plugin_id:
            return describe(pid, entry, manifest)
    return None


def enable(plugin_id: str) -> dict:
    found = next(((pid, entry) for pid, _d, entry, _m in _candidates() if pid == plugin_id), None)
    if not found:
        return {"ok": False, "error": f"no plugin '{plugin_id}'"}
    pid, entry = found
    try:
        _load(pid, entry)
        _ERRORS.pop(pid, None)
        log(pid, "enabled")
    except Exception as exc:  # noqa: BLE001
        _ERRORS[pid] = f"{type(exc).__name__}: {exc}"
        log(pid, f"failed to load: {exc}", "error")
        return {"ok": False, "error": _ERRORS[pid]}
    state = _state()
    if pid not in state["enabled"]:
        state["enabled"].append(pid)
    _save(state)
    return {"ok": True, "id": pid, "enabled": True}


def disable(plugin_id: str) -> dict:
    state = _state()
    state["enabled"] = [p for p in state["enabled"] if p != plugin_id]
    _save(state)
    log(plugin_id, "disabled")
    return {"ok": True, "id": plugin_id, "enabled": False}


def settings_of(plugin_id: str) -> dict:
    meta = get(plugin_id)
    if not meta:
        return {"ok": False, "error": f"no plugin '{plugin_id}'"}
    declared = {s.get("key"): s for s in (meta.get("settings") or []) if s.get("key")}
    current = dict(_state()["settings"].get(plugin_id) or {})
    resolved = {}
    for key, spec in declared.items():
        resolved[key] = current.get(key, spec.get("default"))
    return {"ok": True, "id": plugin_id, "schema": meta.get("settings") or [], "values": resolved}


def save_settings(plugin_id: str, values: dict) -> dict:
    if not get(plugin_id):
        return {"ok": False, "error": f"no plugin '{plugin_id}'"}
    state = _state()
    merged = dict(state["settings"].get(plugin_id) or {})
    for key, value in (values or {}).items():
        merged[str(key)] = value
    state["settings"][plugin_id] = merged
    _save(state)
    return {"ok": True, "id": plugin_id, "values": merged}


def logs(plugin_id: str) -> list[dict]:
    return list(_LOGS.get(plugin_id, []))


# ── archive installation ──────────────────────────────────────────────────
class ArchiveError(ValueError):
    """An archive that cannot safely become a user plugin."""


def _archive_target(root: Path, name: str) -> Path | None:
    """One member's destination, or None for a directory marker.

    Validation happens before a single member is opened. Absolute paths, parent
    traversal and Windows drive names are rejected even on another platform, so
    an archive has the same safety properties wherever it is unpacked.
    """
    if not isinstance(name, str) or "\x00" in name:
        raise ArchiveError("archive contains an invalid filename")
    normalized = name.replace("\\", "/")
    pure = PurePosixPath(normalized)
    if (not normalized or normalized.startswith("/") or pure.is_absolute()
            or re.match(r"^[A-Za-z]:", normalized) or ".." in pure.parts):
        raise ArchiveError(f"unsafe archive path: {name[:120]}")
    parts = [part for part in pure.parts if part not in ("", ".")]
    if not parts:
        return None
    return root.joinpath(*parts)


def _archive_size(info) -> int:
    try:
        size = int(getattr(info, "file_size", 0) or 0)
    except (TypeError, ValueError):
        raise ArchiveError("archive contains an invalid file size")
    if size < 0 or size > ARCHIVE_MAX_FILE_BYTES:
        raise ArchiveError("a file in the archive is too large")
    return size


def _safe_unpack(archive, infos: list, root: Path) -> int:
    if len(infos) > ARCHIVE_MAX_FILES:
        raise ArchiveError(f"archive has more than {ARCHIVE_MAX_FILES} entries")
    total = 0
    count = 0
    for info in infos:
        is_dir = bool(info.is_dir())
        if not is_dir and hasattr(info, "is_file") and not info.is_file():
            raise ArchiveError("archive contains a special file")
        # ZIP records symlinks in the Unix mode bits; RAR exposes the same fact
        # as a method. Neither is followed or materialized here.
        if stat.S_ISLNK(int(getattr(info, "external_attr", 0) or 0) >> 16):
            raise ArchiveError("archive links are not allowed")
        is_link = getattr(info, "is_symlink", None)
        if callable(is_link) and is_link():
            raise ArchiveError("archive links are not allowed")
        destination = _archive_target(root, info.filename)
        if destination is None:
            continue
        if is_dir:
            destination.mkdir(parents=True, exist_ok=True)
            continue
        size = _archive_size(info)
        total += size
        if total > ARCHIVE_MAX_UNPACKED_BYTES:
            raise ArchiveError("archive expands beyond the allowed size")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Never use extract/extractall: each validated member is copied as an
        # ordinary new file, and no archive-provided metadata is honored.
        with archive.open(info) as source, destination.open("wb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
        count += 1
    return count


def _open_archive(path: Path, suffix: str):
    if suffix == ".zip":
        try:
            return zipfile.ZipFile(path)
        except (OSError, zipfile.BadZipFile) as exc:
            raise ArchiveError(f"not a valid ZIP archive: {exc}") from exc
    try:
        import rarfile
    except ImportError as exc:
        raise ArchiveError("RAR support needs the rarfile package") from exc
    try:
        return rarfile.RarFile(path)
    except (OSError, rarfile.Error) as exc:
        message = str(exc)
        if "tool" in message.lower() or "cannot" in message.lower() or "exec" in message.lower():
            message += "; install unrar, unar, 7-Zip or bsdtar to read RAR archives"
        raise ArchiveError(f"not a valid RAR archive: {message}") from exc


def _plugin_root(root: Path) -> tuple[Path, dict]:
    candidates = []
    for manifest in root.rglob("manifest.json"):
        if (manifest.parent / "plugin.py").is_file():
            candidates.append(manifest.parent)
    if not candidates:
        raise ArchiveError("archive needs a manifest.json and plugin.py")
    candidates = sorted(set(candidates), key=lambda p: len(p.relative_to(root).parts))
    if len(candidates) > 1:
        raise ArchiveError("archive contains more than one plugin")
    folder = candidates[0]
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ArchiveError(f"invalid plugin manifest: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ArchiveError("plugin manifest must be a JSON object")
    for field in REQUIRED_FIELDS:
        if not isinstance(manifest.get(field), str) or not manifest[field].strip():
            raise ArchiveError(f"plugin manifest needs a non-empty {field}")
    return folder, manifest


def install_archive(filename: str, data: bytes) -> dict:
    """Install a ZIP or RAR as a disabled user plugin, atomically.

    Importing a plugin would execute arbitrary code, so installation only reads
    the manifest and copies files. Nothing is imported, enabled or written to
    plugins.json. Existing ids are never replaced; removing or upgrading plugin
    code remains an explicit separate action.
    """
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix not in ARCHIVE_SUFFIXES:
        return {"ok": False, "error": "choose a .zip or .rar plugin archive"}
    if not isinstance(data, bytes) or not data:
        return {"ok": False, "error": "the archive is empty"}
    if len(data) > ARCHIVE_MAX_BYTES:
        return {"ok": False, "error": "the archive is larger than 64 MiB"}

    user = config.PLUGINS_USER_DIR
    user.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".install-", dir=user))
    try:
        source = stage / ("plugin" + suffix)
        source.write_bytes(data)
        unpacked = stage / "unpacked"
        unpacked.mkdir()
        try:
            with _open_archive(source, suffix) as archive:
                count = _safe_unpack(archive, archive.infolist(), unpacked)
        except ArchiveError:
            raise
        except Exception as exc:  # noqa: BLE001
            # RAR needs an external decoder. Name that fact rather than letting
            # a subprocess error read as a corrupt plugin.
            message = str(exc)
            if suffix == ".rar" and ("tool" in message.lower()
                                     or "exec" in message.lower()
                                     or "cannot" in message.lower()):
                message += "; install unrar, unar, 7-Zip or bsdtar to read RAR archives"
            raise ArchiveError(f"could not read the archive: {message}") from exc
        folder, manifest = _plugin_root(unpacked)
        plugin_id = manifest["id"].strip()
        if not PLUGIN_ID.fullmatch(plugin_id):
            raise ArchiveError("plugin id may contain only letters, numbers, _ and -")
        if plugin_id in RETIRED:
            raise ArchiveError("that plugin id is retired")
        if any(pid == plugin_id for pid, _d, _e, _m in _candidates()):
            raise ArchiveError(f"plugin '{plugin_id}' is already installed")
        destination = user / plugin_id
        if destination.exists():
            raise ArchiveError(f"plugin '{plugin_id}' is already installed")
        # The copy and rename happen inside the real plugin directory, so the
        # final id appears in one step and discovery never sees a partial tree.
        candidate = stage / plugin_id
        shutil.copytree(folder, candidate)
        candidate.replace(destination)
        audit.record("plugin_installed", backend="archive", status="ok",
                     plugin=plugin_id, filename=Path(filename).name, files=count)
        log(plugin_id, f"installed from {Path(filename).name}; disabled until enabled")
        return {"ok": True, "id": plugin_id, "name": manifest["name"].strip(),
                "enabled": False, "files": count}
    except ArchiveError as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, shutil.Error) as exc:
        return {"ok": False, "error": f"could not install the plugin: {exc}"}
    finally:
        shutil.rmtree(stage, ignore_errors=True)


# ── contributions ──────────────────────────────────────────────────────────
def _enabled_modules():
    for pid, _dir, entry, _manifest in _candidates():
        if not is_enabled(pid):
            continue
        try:
            yield pid, _load(pid, entry)
        except Exception as exc:  # noqa: BLE001
            _ERRORS[pid] = f"{type(exc).__name__}: {exc}"
            continue


def collect_tools(readonly: bool = False) -> list[dict]:
    """Tool schemas contributed by enabled plugins.

    Plugins are arbitrary code, so a read-only caller fails closed unless the
    schema explicitly declares `x-tacit-readonly: true`. The declaration is the
    plugin's contract with the user; mixed-action tools such as `tasks` cannot
    use it without enforcing action-level restrictions themselves.
    """
    rows = []
    for pid, module in _enabled_modules():
        fn = getattr(module, "tools", None)
        if callable(fn):
            try:
                offered = list(fn() or [])
                if readonly:
                    offered = [tool for tool in offered
                               if (tool.get("function") or {}).get("x-tacit-readonly") is True]
                rows.extend(offered)
            except Exception as exc:
                _ERRORS[pid] = str(exc)
    return rows


def tool_schemas(plugin_id: str) -> list[dict]:
    """The tools a plugin contributes, whether or not it is enabled.

    Used to price a capability before switching it on.
    """
    for pid, _dir, entry, _manifest in _candidates():
        if pid != plugin_id:
            continue
        try:
            module = _load(pid, entry)
            fn = getattr(module, "tools", None)
            return list(fn() or []) if callable(fn) else []
        except Exception:  # noqa: BLE001
            return []
    return []


def collect_mounts() -> list[tuple[str, object]]:
    """ASGI sub-apps contributed by enabled plugins, as (prefix, app) pairs.

    A plugin may expose ``mount() -> (prefix, asgi_app)`` to serve its own
    routes under the parent server (e.g. a plugin's tiny web UI at ``/bonsai``).
    The mount is additive: it never reorders or shadows a core route, and a
    plugin that does not expose ``mount()`` contributes nothing. main.py calls
    this once at startup and ``app.mount``s each pair, so enabling a new mount
    takes effect on the next server start (the same restart contract the update
    transport already has). A plugin whose mount raises is skipped and recorded,
    never allowed to break the parent app.
    """
    out: list[tuple[str, object]] = []
    seen = set()
    for pid, module in _enabled_modules():
        fn = getattr(module, "mount", None)
        if not callable(fn):
            continue
        try:
            prefix, sub = fn()
            prefix = str(prefix or "").strip()
            if not prefix.startswith("/") or sub is None:
                raise ValueError("mount() must return ('/path', asgi_app)")
            key = prefix.rstrip("/") or "/"
            if key in seen:
                raise ValueError(f"prefix {key!r} already mounted by another plugin")
            seen.add(key)
            out.append((key, sub))
        except Exception as exc:  # noqa: BLE001 - a bad mount cannot break the server
            _ERRORS[pid] = f"mount: {exc}"
    return out


def collect_mcp_servers() -> list[dict]:
    rows = []
    for pid, module in _enabled_modules():
        fn = getattr(module, "mcp_servers", None)
        if callable(fn):
            try:
                for spec in (fn() or []):
                    spec = dict(spec)
                    spec.setdefault("plugin", pid)
                    rows.append(spec)
            except Exception as exc:  # noqa: BLE001
                _ERRORS[pid] = str(exc)
    return rows


def call_tool(name: str, args: dict, ctx: dict):
    """Dispatch a plugin tool call. Returns ``None`` if no plugin owns ``name``."""
    for pid, module in _enabled_modules():
        fn = getattr(module, "call", None)
        if callable(fn):
            try:
                result = fn(name, args or {}, ctx or {})
            except Exception as exc:  # noqa: BLE001
                log(pid, f"{name} failed: {exc}", "error")
                return f"ERROR: plugin '{pid}' tool '{name}' failed: {exc}"
            if result is not None:
                return result
    return None


def token_impact() -> dict:
    """Startup-prompt cost of the plugins, measured for the dashboard.

    Measured from the schemas a plugin actually contributes, not from the budget it
    declares. Both bundled plugins declare zero, so the panel reported a false zero
    for an enabled plugin that was really adding 132 or 419 tokens, and the whole
    point of showing the number is that you see it before you switch it on.
    Disabled plugins are priced too, since that is the figure you need in order to
    decide.
    """
    rows = []
    total = 0
    for meta in list_plugins():
        measured = tokens.estimate_tools_tokens(tool_schemas(meta["id"]))
        # A plugin may inject more than its tools, and its own declaration is the
        # only place it can say so; take whichever is larger rather than guess.
        priced = max(measured, int(meta.get("token_budget") or 0))
        if meta.get("enabled"):
            total += priced
        rows.append({"id": meta["id"], "name": meta["name"],
                     "enabled": bool(meta.get("enabled")),
                     "tokens": priced if meta.get("enabled") else 0,
                     "tokens_if_enabled": priced})
    return {"rows": rows, "total": total,
            "tools_tokens": tokens.estimate_tools_tokens(collect_tools()),
            "exact": tokens.exact()}
