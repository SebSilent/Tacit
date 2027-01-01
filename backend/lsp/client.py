"""One language server, as a subprocess this harness can talk to and shut down.

The client is deliberately small: a spawn, the `initialize` handshake, requests
with a deadline, and a reader thread that collects notifications. Everything it
cannot do it reports as unavailable rather than guessing: a server that never
answers is a server whose verdicts do not exist, and a turn must not be built on
an assumption about syntax it never checked.

Nothing here is on the model's path unless a server is configured
(`backend/lsp/manager.py`), so an install with no language servers pays no
process, no schema and no gate.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time

from . import protocol


class LspError(RuntimeError):
    """The server refused, failed, or did not answer in time."""


class LspClient:
    """A running language server over stdio."""

    def __init__(self, command: list[str], cwd: str | None = None,
                 env: dict | None = None, timeout: float = 20.0):
        self.command = list(command or [])
        self.cwd = cwd
        self.env = env
        self.timeout = float(timeout)
        self._ids = protocol.RequestIds()
        self._lock = threading.Lock()
        self._pending: dict[int, dict] = {}
        self._notes: list[dict] = []
        self._notes_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._dead = ""
        self.capabilities: dict = {}

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self, root_uri: str, client_info: dict | None = None) -> None:
        if self._proc is not None:
            return
        try:
            self._proc = subprocess.Popen(
                self.command, cwd=self.cwd, env=self.env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                # A server that outlives Tacit is a leaked process holding a
                # shell's worth of memory; the sandbox layer already keeps child
                # trees under the same rule.
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if os.name == "nt" else 0,
            )
        except OSError as e:
            self._dead = f"could not start {self.command[0] if self.command else 'server'}: {e}"
            raise LspError(self._dead) from e
        self._reader = threading.Thread(target=self._pump, daemon=True,
                                        name="tacit-lsp-reader")
        self._reader.start()
        res = self.request("initialize", {
            "processId": os.getpid(),
            "rootUri": root_uri,
            "capabilities": {"textDocument": {
                "definition": {"linkSupport": False},
                "references": {}, "hover": {"contentFormat": ["plaintext"]},
                "publishDiagnostics": {"relatedInformation": False}}},
            "clientInfo": client_info or {"name": "tacit", "version": "local"},
        })
        self.capabilities = (res or {}).get("capabilities") or {}
        self.notify("initialized", {})

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin:
                for method in ("shutdown", "exit"):
                    proc.stdin.write(protocol.encode({"jsonrpc": "2.0",
                                                     "method": method, "params": None}))
                proc.stdin.flush()
                proc.wait(timeout=2.0)
        except Exception:  # noqa: BLE001 - a server that will not exit is killed
            pass
        finally:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                # Reap it. A killed child that was never waited on is still a
                # running process to the interpreter, and the garbage collector
                # says so at the least convenient moment.
                try:
                    proc.wait(timeout=1.0)
                except Exception:  # noqa: BLE001
                    pass
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream:
                        stream.close()
                except OSError:
                    pass

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def dead_reason(self) -> str:
        return self._dead

    # ── traffic ──────────────────────────────────────────────────────────
    def _pump(self) -> None:
        """Read the server's stream: responses wake waiters, notes are kept."""
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        while True:
            try:
                msg = protocol.read_message(proc.stdout)
            except OSError:
                msg = None
            if msg is None:
                self._dead = self._dead or "the server closed its output stream"
                with self._lock:
                    for slot in self._pending.values():
                        slot["done"].set()
                return
            if "id" in msg and ("result" in msg or "error" in msg):
                with self._lock:
                    slot = self._pending.pop(int(msg["id"]), None) or {}
                if slot:
                    slot["msg"] = msg
                    slot["done"].set()
                continue
            with self._notes_lock:
                self._notes.append(msg)

    def request(self, method: str, params, timeout: float | None = None):
        """One request, answered or timed out. Never a silent None."""
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise LspError(self._dead or "the server is not running")
        rid = self._ids.next()
        slot = {"done": threading.Event(), "msg": None}
        with self._lock:
            self._pending[rid] = slot
        body = protocol.encode({"jsonrpc": "2.0", "id": rid, "method": method,
                                "params": params})
        try:
            proc.stdin.write(body)
            proc.stdin.flush()
        except OSError as e:
            with self._lock:
                self._pending.pop(rid, None)
            raise LspError(f"the server's stdin failed: {e}") from e
        budget = timeout or self.timeout
        if not slot["done"].wait(budget):
            with self._lock:
                self._pending.pop(rid, None)
            raise LspError(f"{method} did not answer within {budget:g}s")
        msg = slot.get("msg") or {}
        if "error" in msg:
            err = msg.get("error") or {}
            raise LspError(f"{method}: {err.get('message') or 'the server refused'}")
        return msg.get("result")

    def notify(self, method: str, params) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(protocol.encode({"jsonrpc": "2.0", "method": method,
                                             "params": params}))
            proc.stdin.flush()
        except OSError:
            self._dead = self._dead or "the server's stdin closed"

    def take_notifications(self, method: str) -> list[dict]:
        """Drain the buffered notifications of one method, oldest first."""
        with self._notes_lock:
            hits = [n for n in self._notes if n.get("method") == method]
            self._notes = [n for n in self._notes if n.get("method") != method]
        return [n.get("params") or {} for n in hits]

    def wait_for(self, method: str, seconds: float) -> list[dict]:
        """Poll for notifications until they arrive or the clock runs out.

        Diagnostics are pushed by the server when it gets round to them, so the
        only honest wait is a bounded one: `seconds` of patience, then whatever
        came. A server that is silent says nothing, and silence is reported as
        silence rather than as a clean bill of health.
        """
        deadline = time.time() + max(0.0, float(seconds))
        out: list[dict] = []
        while True:
            out.extend(self.take_notifications(method))
            if out or time.time() >= deadline or not self.alive():
                return out
            time.sleep(0.05)
