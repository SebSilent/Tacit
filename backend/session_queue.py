"""A session's prompt queue: what the person asked for while a turn was running.

Steering (``session_runtime.steer``) puts an instruction *into* the running turn.
This is the other need: a message that belongs after it, as its own turn, with
its own answer. A prompt typed while the session is busy lands here, and the
turn's epilogue takes the head of the line when it retires.

The queue is a plain file per session under ``~/.tacit/queues``, written through
a lock and an atomic replace, and read on every call rather than cached: the
house rule that a cached state path once wrote a redirected test into the real
home (`tests/helpers.py:6-27`) applies here exactly, because a queued prompt is
worth more than the process that happened to hold it. A restart does not lose
it; a delete clears it.

Two writers can hit one session at the same instant - two windows, or the
delivery thread and a fresh prompt - so every mutation is one read-modify-write
under the module lock, and every read takes its own copy. The bound is the
person's protection against their own typing: a session with twenty messages
waiting is a session they should look at, not a queue to keep feeding.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid

from . import config

_LOCK = threading.Lock()

# How many messages may wait for one session. Past it, `enqueue` refuses rather
# than growing a list nobody will read; the refusal is the honest answer.
MAX_PENDING = 20

# A queued prompt's text is a message, not a document: the composer's own bound,
# kept here so a queue file cannot become a place to park a whole file.
MAX_TEXT = 8000


def _path(sid: str):
    """The session's queue file, resolved at call time, never cached."""
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", str(sid or ""))[:64] or "none"
    return config.QUEUES_DIR / f"{safe}.json"


def _read(sid: str) -> list[dict]:
    try:
        rows = json.loads(_path(sid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    return [r for r in rows if isinstance(r, dict) and (r.get("text") or "").strip()]


def _write(sid: str, rows: list[dict]) -> None:
    path = _path(sid)
    if not rows:
        # An empty queue is no file: an idle session holds nothing on disk, the
        # same rule the turn bus follows when it drops an unwatched stream.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def enqueue(sid: str, text: str, images=None, origin: str = "you") -> dict:
    """Put one prompt at the back of the line. Returns the item, or an error dict.

    The refusal says what is true rather than dropping the message quietly: a
    full queue is a session the person has out-typed, and the fix is theirs.
    """
    body = str(text or "").strip()
    if not body:
        return {"ok": False, "error": "empty prompt"}
    item = {"id": "q_" + uuid.uuid4().hex[:8], "text": body[:MAX_TEXT],
            "images": list(images or []), "origin": str(origin or "you"),
            "at": round(time.time(), 3)}
    with _LOCK:
        rows = _read(sid)
        if len(rows) >= MAX_PENDING:
            return {"ok": False, "error": f"the queue is full ({MAX_PENDING} waiting)"}
        _write(sid, rows + [item])
    return {"ok": True, "item": item}


def pending(sid: str) -> list[dict]:
    """The whole line, oldest first, as a copy the caller may keep."""
    with _LOCK:
        return [dict(r) for r in _read(sid)]


def count(sid: str) -> int:
    with _LOCK:
        return len(_read(sid))


def pop(sid: str) -> dict | None:
    """Take the head of the line, and remove it. None when the queue is empty.

    Removal happens at pop rather than at delivery, so a driver that dies between
    the pop and the start cannot run the same message twice; the caller puts it
    back with `restore` if the start refused it for a reason worth retrying.
    """
    with _LOCK:
        rows = _read(sid)
        if not rows:
            return None
        head = rows.pop(0)
        _write(sid, rows)
        return head


def restore(sid: str, item: dict) -> None:
    """Put a popped item back at the head: a delivery that refused is not a loss."""
    with _LOCK:
        rows = [r for r in _read(sid) if r.get("id") != item.get("id")]
        _write(sid, [item] + rows)


def remove(sid: str, item_id: str) -> dict | None:
    """Cancel one waiting message by id. Returns it, or None if it was not there."""
    with _LOCK:
        rows = _read(sid)
        kept = [r for r in rows if r.get("id") != item_id]
        if len(kept) == len(rows):
            return None
        _write(sid, kept)
    return next((r for r in rows if r.get("id") == item_id), None)


def front(sid: str, item_id: str) -> dict | None:
    """Move one message to the head of the line: the person's own reordering."""
    with _LOCK:
        rows = _read(sid)
        item = next((r for r in rows if r.get("id") == item_id), None)
        if item is None:
            return None
        _write(sid, [item] + [r for r in rows if r.get("id") != item_id])
        return dict(item)


def clear(sid: str) -> int:
    """Drop everything waiting. Returns how many went."""
    with _LOCK:
        rows = _read(sid)
        _write(sid, [])
        return len(rows)
