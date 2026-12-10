"""Recoverable deletes: a bounded trash for removed sessions.

Deleting a session used to be irreversible the instant it happened. This keeps the
conversation instead, in a directory with two independent limits so it cannot become
the disk problem it is meant to prevent: an age limit (a session leaves after N days
unless restored) and a size ceiling (the oldest trashed sessions are evicted to make
room for a newer delete, so the thing you just removed is the thing most likely to
survive).

What is NOT kept: the session's snapshots. Those are full copies of the workspace
and were never part of the conversation; a delete drops them, and the interface says
so before it asks.
"""

import json
import time
from pathlib import Path

from . import config


def _entry_path(sid: str) -> Path:
    return config.TRASH_DIR / f"{sid}.json"


def _dir() -> Path:
    config.TRASH_DIR.mkdir(parents=True, exist_ok=True)
    return config.TRASH_DIR


def _size(entry: dict) -> int:
    """Bytes of the stored record, measured from its own JSON, not the file."""
    try:
        return len(json.dumps(entry.get("record") or {}, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        return 0


def list() -> list[dict]:
    """Every trashed session, newest deletion first."""
    root = config.TRASH_DIR
    if not root.is_dir():
        return []
    out = []
    for path in root.glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(entry, dict) or not entry.get("record"):
            continue
        out.append({
            "sid": entry["record"].get("id") or path.stem,
            "title": entry.get("title") or (entry["record"].get("title") or "untitled"),
            "deleted_at": float(entry.get("deleted_at") or 0),
            "bytes": int(entry.get("bytes") or 0),
            "messages": len(entry["record"].get("messages") or []),
        })
    out.sort(key=lambda e: e["deleted_at"], reverse=True)
    return out


def _read(sid: str) -> dict | None:
    path = _entry_path(sid)
    if not path.is_file():
        return None
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return entry if isinstance(entry, dict) and entry.get("record") else None


def auto_clean() -> int:
    """Drop entries older than the age limit. 0 days means never."""
    days = config.trash_days()
    if not days:
        return 0
    cutoff = time.time() - days * 86400
    gone = 0
    for path in config.TRASH_DIR.glob("*.json") if config.TRASH_DIR.is_dir() else []:
        entry = None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            entry = None
        if isinstance(entry, dict) and float(entry.get("deleted_at") or 0) < cutoff:
            try:
                path.unlink()
                gone += 1
            except Exception:  # noqa: BLE001
                pass
        elif entry is None:
            try:
                path.unlink()
            except Exception:  # noqa: BLE001
                pass
    return gone


def _enforce(keep_sid: str) -> dict:
    """Evict oldest-deleted entries until the total fits the ceiling.

    The newest deletion is never sacrificed for the ones before it: a person who just
    removed a session is the one most likely to want it back. Only when the incoming
    entry alone exceeds the ceiling does it stay oversized, and that is reported.
    """
    from . import store  # local: store imports nothing from trash
    max_bytes = config.trash_max_bytes()
    entries = []
    for path in sorted(_dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            e = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(e, dict) and e.get("record"):
            sid = e["record"].get("id") or path.stem
            entries.append((sid, int(e.get("bytes") or 0), path))
    total = sum(b for _, b, _ in entries)
    evicted = []
    if max_bytes and total > max_bytes:
        # oldest first (entries are newest-first, so walk reversed), never the new one
        for sid, size, path in reversed(entries):
            if total <= max_bytes:
                break
            if sid == keep_sid:
                continue
            try:
                path.unlink()
                total -= size
                evicted.append(sid)
            except Exception:  # noqa: BLE001
                pass
    return {"total": total, "max": max_bytes, "evicted": evicted,
            "count": len(entries) - len(evicted)}


def put(rec: dict) -> dict:
    """Move a (already-removed) record into the trash, then honour the limits."""
    sid = rec.get("id")
    if not sid:
        return {"ok": False, "error": "no id"}
    now = time.time()
    entry = {"record": rec, "deleted_at": now,
             "title": rec.get("title") or "untitled", "bytes": 0}
    entry["bytes"] = _size(entry)
    config.write_json(_entry_path(sid), entry)
    auto_clean()
    bound = _enforce(sid)
    return {"ok": True, "sid": sid, "bytes": entry["bytes"],
            "evicted": bound["evicted"], "total": bound["total"]}


def restore(sid: str) -> dict:
    from . import store
    entry = _read(sid)
    if entry is None:
        return {"ok": False, "error": "nothing in the trash with that id"}
    rec = entry["record"]
    if store.get(rec.get("id", "")) is not None:
        return {"ok": False, "error": "a session with that id already exists"}
    store.adopt(rec)
    try:
        _entry_path(sid).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "sid": rec.get("id")}


def purge(sid: str) -> dict:
    path = _entry_path(sid)
    if not path.is_file():
        return {"ok": False, "error": "nothing in the trash with that id"}
    try:
        path.unlink()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    return {"ok": True, "sid": sid}


def empty() -> dict:
    removed = 0
    if config.TRASH_DIR.is_dir():
        for path in config.TRASH_DIR.glob("*.json"):
            try:
                path.unlink()
                removed += 1
            except Exception:  # noqa: BLE001
                pass
    return {"ok": True, "removed": removed}


def usage() -> dict:
    items = list()
    return {"ok": True, "dir": str(config.TRASH_DIR),
            "bytes": sum(i["bytes"] for i in items), "count": len(items),
            "max": config.trash_max_bytes(), "days": config.trash_days(),
            "default_max": config.TRASH_MAX_BYTES_DEFAULT,
            "default_days": config.TRASH_DAYS_DEFAULT}
