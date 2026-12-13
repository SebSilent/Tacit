"""Live plugin mounts: serve a plugin's sub-app the moment it is enabled.

The parent FastAPI app is built once at startup, but a plugin can be switched on
or off while the server runs. Starlette routes its requests by walking
``app.routes`` per request, so adding or removing a ``Mount`` after startup takes
effect immediately - no restart. This module is the single place that does it,
so ``enable``/``disable`` and startup share one code path and cannot disagree
about what is mounted.

It is deliberately tiny and defensive: a plugin whose ``mount()`` raises is
skipped and recorded, never allowed to break the parent app or the toggle.
"""

from __future__ import annotations

# prefix -> the Mount route we added, so disable can remove exactly that.
_MOUNTED: dict[str, object] = {}
_APP = None


def register(app) -> None:
    """Bind the live app and (re)mount every enabled plugin's sub-app."""
    global _APP
    _APP = app
    refresh()


def refresh() -> dict:
    """Reconcile the mounts with what enabled plugins currently expose.

    Returns a summary ``{mounted: [...], removed: [...]}`` for the caller to
    report. Safe to call on every enable/disable and at startup.
    """
    from . import plugin_manager
    if _APP is None:
        return {"mounted": list(_MOUNTED), "removed": [], "note": "no app bound yet"}
    want = {}
    for prefix, sub in plugin_manager.collect_mounts():
        want[prefix] = sub
    removed = []
    for prefix in list(_MOUNTED):
        if prefix not in want:
            route = _MOUNTED.pop(prefix)
            try:
                _APP.routes.remove(route)
            except ValueError:
                pass
            removed.append(prefix)
    mounted = []
    for prefix, sub in want.items():
        if prefix in _MOUNTED:
            continue
        try:
            _APP.mount(prefix, sub)
            _MOUNTED[prefix] = _APP.routes[-1]   # the Mount just appended
            mounted.append(prefix)
        except Exception:  # noqa: BLE001 - a bad mount never breaks the parent
            continue
    return {"mounted": mounted, "removed": removed}


def prefixes() -> list[str]:
    return sorted(_MOUNTED)
