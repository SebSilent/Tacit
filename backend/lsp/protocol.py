"""The wire: JSON-RPC 2.0 over stdio, framed the way the Language Server Protocol says.

A language server is a subprocess that speaks `Content-Length: N\\r\\n\\r\\n` followed by
N bytes of JSON. Nothing here is a full implementation of the protocol - it is the
five requests this harness actually uses (initialize, didOpen, didChange,
definition/references/hover, shutdown) and the one notification it must read
whether or not it asked (publishDiagnostics).

Deliberately dependency-free: the base install runs this with the standard library
and a subprocess, because a coding agent that needs a package manager to check
syntax has added a failure mode rather than removed one.
"""

from __future__ import annotations

import json
import re
import threading

_HEADER = re.compile(rb"^([A-Za-z-]+):\s*([^\r\n]*)$", re.I)


def encode(obj: dict) -> bytes:
    """One message, framed. The length counts bytes, never characters."""
    body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body


def read_message(f) -> dict | None:
    """One framed message from a binary stream, or None at EOF.

    A malformed frame is not an error to raise into the caller's thread: a server
    that writes garbage is a server this harness cannot use, and the honest
    outcome is "no verdict", not a crashed turn.
    """
    headers: dict[str, str] = {}
    while True:
        line = f.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        m = _HEADER.match(line)
        if m:
            headers[m.group(1).decode("ascii", "replace").lower()] = \
                m.group(2).decode("ascii", "replace")
    try:
        n = int(headers.get("content-length", "0"))
    except ValueError:
        return None
    if n <= 0:
        return None
    buf = b""
    while len(buf) < n:
        chunk = f.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    try:
        obj = json.loads(buf.decode("utf-8", "replace"))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


class RequestIds:
    """Monotonic request ids, one counter per client (thread-safe)."""

    def __init__(self):
        self._n = 0
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            self._n += 1
            return self._n
