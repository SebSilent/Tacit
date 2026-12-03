"""The turn worker: one process per running turn, owned by its session.

The decision the deleted plan records (Decision 2): a turn is a unit of work a person
must be able to kill, and a thread cannot be killed in Python under any
circumstance. A turn that is blocked in a model read, a stuck shell command or
a runaway regex holds nothing of the server hostage, because it is not running
in the server.

Lifecycle:

1. The session's socket handler spawns this module's worker as a subprocess
   (``python -m backend.turn_worker``) with the turn's parameters on argv and
   nothing secret anywhere in the environment it did not already have.
2. The worker runs the same ``agent.run_turn`` the in-process path ran, and
   streams its events to the parent as JSON lines on stdout.
3. Stop is two-stage. The parent first sends ``{"cancel": true}`` on the
   worker's stdin: the worker stops between events, closes its model stream,
   kills its own shell trees and exits cleanly, so the partial transcript is
   preserved. If it has not exited within the grace period, the parent kills
   the process tree outright, ``taskkill /T /F`` on Windows, ``killpg`` on
   POSIX. Stop is prompt in the normal case and guaranteed in the worst one.
4. The worker also bounds itself: a watchdog exits it after ``WORKER_MAX_S``
   (an infrastructure failure, reported before exit), and EOF on the control
   pipe without a cancel means the parent is gone, which starts the same
   cooperative wind-down with a hard exit after ``PARENT_LOSS_GRACE_S``. On
   POSIX the worker runs in its own session, so this is what keeps a dead
   parent from leaving a live worker behind.

The thread path (``TACIT_TURN_WORKER=thread``) is the old in-process
behaviour, kept as an escape hatch: the tests that fake the model engine
patch it into this process, which a worker subprocess cannot see.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import config, proctools

# Project root where the backend package lives
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# How long the parent waits for a clean cooperative exit before killing the
# tree. One salvage round is bounded by the same reasoning as guidance's
# EMERGENCY_S: long enough for a stream to notice its socket closed, short
# enough that "stop" never reads as "eventually".
CANCEL_GRACE_S = 5.0

# The worker's own hard ceiling, as a backstop for a cancel that never
# arrives. Generous: the turn's own step budget and shell timeouts are the
# real bounds; this only stops a worker that has lost its parent entirely.
# TACIT_WORKER_MAX_S lowers it (the conformance suite measures the watchdog
# with a short ceiling instead of waiting an hour).
WORKER_MAX_S = float(os.environ.get("TACIT_WORKER_MAX_S", "3600") or 3600)

# After the control pipe reports the parent gone, the cooperative wind-down
# gets this long before the worker exits on its own. The shell supervisor
# polls stop every 0.1s, so a running command is killed well inside it; the
# timer is for a round blocked in a silent model read, which no stop flag
# can interrupt from inside.
PARENT_LOSS_GRACE_S = 5.0


def worker_mode() -> str:
    return config.turn_worker_mode()


def _worker_command() -> list[str] | None:
    """This interpreter running this module, so the worker has the packages."""
    exe = Path(sys.executable)
    if not exe.name.lower().startswith("python"):
        return None
    return [str(exe), "-m", "backend.turn_worker"]


class TurnWorker:
    """One running turn, in its own process, killable at any moment."""

    def __init__(self, sid: str):
        self.sid = sid
        self.proc: subprocess.Popen | None = None
        self._cancel_sent = False
        self._killed = False
        self._lock = threading.Lock()
        self._trace: list = []
        self._events_started = False
        self._events_done = False

    # ── spawn ─────────────────────────────────────────────────────────────
    def _spawn_proc(self, role: str, argv: list[str], session: str) -> bool:
        """Spawn one marked, contained worker process. Shared by both kinds.

        The proctools marker makes the process identifiable on a machine full
        of python.exe, the job object takes it down if this parent dies hard,
        and the registry row is what /api/processes shows and the startup
        sweep sweeps. The tree-kill flags stay: the job contains orphans, the
        group is what the cooperative kill reaches first.
        """
        try:
            self.proc = proctools.spawn(
                role, argv, session=session,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                cwd=str(PROJECT_ROOT),
                env=os.environ.copy(),
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                               if os.name == "nt" else 0),
                **({"start_new_session": True} if os.name != "nt" else {}))
        except Exception:
            self.proc = None
            return False
        self._pump_stderr()
        return True

    def _handshake(self, payload: dict) -> bool:
        """Write the handshake, and never leave a spawned worker unread.

        The handshake goes out HERE, not on the first events() read. The
        worker's stdin watcher treats the first line as the handshake and
        everything after it as control lines; a steer written before the
        parent's driver thread first called events() would be consumed AS the
        handshake and the turn would run without it, measured in
        test_steer.py, which steers immediately after spawn. Writing it at
        spawn closes that race: from this moment on, every line on stdin is a
        control line.

        A handshake that cannot be written means the pipe is already gone; the
        process is killed here rather than returned as False with a live child
        nobody will ever read, which is exactly how an orphan is made.
        """
        proc = self.proc
        if proc is None:
            return False
        try:
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
        except Exception:
            self.kill()
            proctools.reap(proc)
            self.proc = None
            return False
        return True

    def brain(self, payload: dict) -> bool:
        """Carry a Brain Surgeon answer to the worker over its stdin.

        The review gate in `agent.run_turn` waits on this list, so an edited wire
        transcript travels the same line protocol that carries the cancel and the
        steer. False when no worker is live; the caller then says so rather than
        letting an edit look applied when nothing received it.
        """
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.stdin.write(json.dumps({"brain": payload}) + "\n")
            proc.stdin.flush()
            return True
        except Exception:  # noqa: BLE001
            return False

    def start(self, *, project: str | None, ref: str | None, chat: bool,
              session: str, has_instructions: bool, reasoning: str | None,
              max_steps: int | None, messages: list[dict], trace: list,
              policy: str = "", brain: str = "off",
              brain_src: dict | None = None) -> bool:
        """Spawn the agent turn's worker process. False when the mode is not
        process, or the worker could not be started."""
        if worker_mode() != "process":
            return False
        cmd = _worker_command()
        if not cmd:
            return False
        argv = cmd + [
            "--project", project or "", "--ref", ref or "",
            "--chat", "1" if chat else "0",
            "--session", session or "",
            "--instructions", "1" if has_instructions else "0",
            "--reasoning", reasoning or "",
            "--max-steps", str(max_steps or 0),
            # P3.1: the policy is fixed by the parent before the spawn, so the
            # prompt and the delivery gates inside the worker cannot disagree.
            "--policy", policy or "",
        ]
        # The record-row index behind each wire row travels as a compact list;
        # without it an edit could not be traced back to the transcript row.
        if brain in ("log", "review"):
            argv += ["--brain", brain]
            # `{message identity: record row mid}`. The worker never needs the
            # record itself: an edit names the row it changed and the parent, which
            # owns the record, applies it. That is why no transcript travels here.
            argv += ["--brain-src", json.dumps(list(brain_src or []),
                                               ensure_ascii=False)]
        if not self._spawn_proc(proctools.ROLE_WORKER, argv, session):
            return False
        self._trace = trace
        return self._handshake({"transcript": messages})

    def start_assistant(self, *, session: str, state: dict, trace: list) -> bool:
        """Spawn the assistant's worker process, the session's second worker.

        The handshake carries the assistant's own state (its history as it
        stands, its settings, the prompt, and the session facts its persona
        and read-only tools read), so the worker needs no access to the
        session record while it runs and cannot write the transcript store.
        """
        if worker_mode() != "process":
            return False
        cmd = _worker_command()
        if not cmd:
            return False
        argv = cmd + ["--kind", "assistant", "--session", session or ""]
        if not self._spawn_proc(proctools.ROLE_ASSISTANT, argv, session):
            return False
        self._trace = trace
        return self._handshake({"assistant": state})

    def _pump_stderr(self):
        """The worker's stderr to the server's, so a crash is visible somewhere."""
        proc = self.proc

        def run():
            try:
                for line in (proc.stderr or []):
                    sys.stderr.write("[turn-worker] " + str(line))
            except Exception:  # noqa: BLE001
                pass
            finally:
                # The pump owns stderr until EOF; closing it here is what keeps
                # a long-lived server from accumulating one open pipe per turn.
                try:
                    if proc.stderr is not None:
                        proc.stderr.close()
                except Exception:  # noqa: BLE001
                    pass
        threading.Thread(target=run, daemon=True).start()

    def _settle(self) -> None:
        """After the worker's death: settle its registrations, close its pipes.

        A hard kill skips the worker's own cleanup, so the shell groups and
        containers it registered are settled here, by the parent that can
        prove they belonged to it (the rows carry its pid as owner and each
        process's birth identity). stdin and stdout are closed because nobody
        will write or read them again — except stdout while the events reader
        is still mid-stream, which owns it until exhaustion.
        """
        proc = self.proc
        if proc is None:
            return
        try:
            proctools.cleanup_owner_shells(proc.pid)
        except Exception:  # noqa: BLE001
            pass
        streams = [proc.stdin]
        if not (self._events_started and not self._events_done):
            streams.append(proc.stdout)
        for stream in streams:
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass

    # ── events ────────────────────────────────────────────────────────────
    def events(self):
        """Yield the worker's events.

        The transcript handshake is written by start() at spawn time, not
        here: the worker's stdin watcher consumes the first line as the
        handshake, so a steer written before the first events() read would
        otherwise be eaten as the handshake and the turn would run without
        it. From start() on, every line on stdin is a control line.
        """
        proc = self.proc
        if proc is None:
            return
        self._events_started = True
        saw_done = False
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") == "done":
                    saw_done = True
                if ev.get("type") == "trace":
                    # Kill-safe: the worker re-sends its cumulative trace after
                    # every step, so the LAST one seen is the most complete. A
                    # hard-killed worker's finally never runs; this per-step copy
                    # is what the parent keeps.
                    self._trace[:] = list(ev.get("steps") or [])
                    continue
                yield ev
            # If we reach here, stdout closed (worker exited).
            # Check if worker crashed vs clean exit.
            if proc.poll() is not None:
                exit_code = proc.returncode
                if exit_code != 0:
                    yield {"type": "error", "message": f"turn worker exited with code {exit_code}"}
                elif not saw_done:
                    yield {"type": "error", "message": "turn worker exited unexpectedly (clean exit but no done event)"}
        finally:
            # The registry row dies with the process, however consumption ends.
            # The reap used to live after the read loop, so a parent that
            # abandoned the generator mid-turn, an exception in the pump, a
            # browser gone mid-turn, left the row behind forever: the listing
            # then showed workers that had exited, which is exactly the lie
            # that sent an operator hunting for zombies that were not there.
            # The row is dropped before the error events above are consumed,
            # which is fine: the row describes the process, not the events.
            # `self.proc` stays: a consumed worker is an exited worker, and
            # the caller still owns it, `wait()`, `cancel()`'s honest
            # already-exited answer and `alive()`'s poll() all read it. Nulling
            # it here turned every clean exhaustion into a lost handle (the
            # Popen fell to the GC with its pipes unclosed) and broke every
            # lifecycle test that waits on the process after the stream ends.
            self._events_done = True
            proctools.reap(proc)
            self._settle()

    # ── steering ──────────────────────────────────────────────────────────
    def steer(self, text: str, steer_id: str | None = None) -> bool:
        """Carry a mid-turn steer to the worker over its stdin.

        The thread path hands `run_turn` the socket's steer list directly;
        across a process boundary the list cannot be shared, so the same
        line protocol that carries the cancel carries the steer. False when
        there is no live worker; the caller then leaves the steer in the
        socket's list, which the thread path still reads.
        """
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.stdin.write(json.dumps(
                {"steer": str(text or ""), "steer_id": steer_id or ""}) + "\n")
            proc.stdin.flush()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ── stop ──────────────────────────────────────────────────────────────
    def cancel(self, grace: float = CANCEL_GRACE_S) -> dict:
        """Two-stage stop: cooperative cancel, then the tree kill.

        Returns what actually happened, because the interface says which one
        ran; the same honesty the sandbox layer applies to isolation.
        """
        proc = self.proc
        if proc is None or proc.poll() is not None:
            if proc is not None:
                proctools.reap(proc)
                self._settle()
            return {"ok": True, "how": "already-exited"}
        with self._lock:
            if not self._cancel_sent:
                self._cancel_sent = True
                try:
                    proc.stdin.write(json.dumps({"cancel": True}) + "\n")
                    proc.stdin.flush()
                except Exception:
                    pass
        try:
            proc.wait(timeout=grace)
            proctools.reap(proc)
            self._settle()
            return {"ok": True, "how": "cancelled"}
        except subprocess.TimeoutExpired:
            pass
        self.kill()
        proctools.reap(proc)
        return {"ok": True, "how": "killed"}

    def kill(self) -> None:
        """The hard stop: the worker's whole process tree, right now."""
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        self._killed = True
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               capture_output=True, timeout=15)
            else:
                import signal
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                try:
                    from . import debuglog
                    debuglog.signal_sent("turn_worker.kill", proc.pid,
                                         "killpg(getpgid) SIGKILL", True)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        # The worker's own finally never ran: whatever it registered (shells,
        # containers) is settled by the parent, with identity proof per row.
        self._settle()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


def spawn(sid: str) -> TurnWorker:
    return TurnWorker(sid)


# ── the worker process itself ─────────────────────────────────────────────
def _reconfigure_streams() -> None:
    # Windows pipes default to cp1252, not UTF-8. The worker writes model
    # output (reasoning full of em dashes and curly quotes) straight onto
    # this pipe, and the parent reads it as UTF-8, so every non-ASCII
    # character came back as a decode error that killed the turn mid-thought
    # on ANY model, reading exactly like an abort. Reconfigure both ends of
    # this process to UTF-8 before a single event is written.
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)
    sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8",
                                 errors="replace", line_buffering=True)


def _arg(argv: list[str], name: str, default: str = "") -> str:
    return argv[argv.index(name) + 1] if name in argv else default


def _start_watchdog(session: str, out, trace: list, kind: str) -> None:
    """The hard ceiling: a worker that outlives WORKER_MAX_S stops itself.

    try/finally cannot bound a worker whose parent vanished and whose model
    read never returns; this thread can, because it does not depend on the
    loop noticing anything. It reports before it exits, so the parent (if one
    is still reading) sees a reason rather than a bare EOF, and the exit is
    nonzero: a ceiling hit is an infrastructure failure, not a completion.
    """
    def run():
        time.sleep(WORKER_MAX_S)
        try:
            out.write(json.dumps({"type": "error", "message": (
                f"{kind} worker exceeded its {WORKER_MAX_S:.0f}s hard ceiling "
                "and stopped itself")}) + "\n")
            out.flush()
            out.write(json.dumps({"type": "trace", "steps": trace}) + "\n")
            out.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            from . import audit
            audit.record("turn_worker_watchdog", session=session, backend="turn_worker",
                         status="ceiling", ceiling_s=WORKER_MAX_S)
        except Exception:  # noqa: BLE001
            pass
        os._exit(3)
    threading.Thread(target=run, daemon=True, name="tacit-worker-watchdog").start()


def _parent_lost(cancelled: dict, stop) -> None:
    """The control pipe reached EOF without a cancel: the parent is gone.

    On Windows the job object already takes the worker down with its parent;
    on POSIX the worker runs in its own session and would otherwise carry on
    forever with nobody reading its events. Wind down cooperatively (the shell
    supervisor polls stop), and exit hard after the grace if a silent model
    read keeps the loop from noticing.
    """
    cancelled["flag"] = True
    stop.set()

    def hard():
        time.sleep(PARENT_LOSS_GRACE_S)
        os._exit(0)
    threading.Thread(target=hard, daemon=True, name="tacit-parent-loss").start()


def _run_worker(argv: list[str]) -> int:
    """The subprocess entry: run one turn, stream events as JSON lines."""
    _reconfigure_streams()
    if _arg(argv, "--kind") == "assistant":
        return _run_assistant_worker(argv)

    from . import agent, audit, config
    from .ai import prompts

    def arg(name: str, default: str = "") -> str:
        return _arg(argv, name, default)

    project = arg("--project") or None
    ref = arg("--ref") or None
    chat = arg("--chat") == "1"
    session = arg("--session")
    has_instructions = arg("--instructions") == "1"
    reasoning = arg("--reasoning") or None
    max_steps = int(arg("--max-steps", "0") or 0) or None
    policy = arg("--policy") or None


    config.ensure_home()
    config.load_env()

    # The transcript arrives on stdin as one JSON line.
    try:
        raw = sys.stdin.readline()
        handshake = json.loads(raw or "{}")
    except Exception:
        handshake = {}
    messages = handshake.get("transcript") or []
    # id() cannot cross the process boundary, so the record identities arrive as a
    # list aligned to the transcript and are rebound here to the objects this
    # process actually holds. Positions are only trusted at this instant: from
    # now on every lookup goes by identity, because the loop windows and appends
    # and a positional index would be pointing at a different message by step two.
    try:
        srcs = json.loads(arg("--brain-src") or "[]")
    except json.JSONDecodeError:
        srcs = []
    brain_src = {id(row): (srcs[n] or None) for n, row in enumerate(messages)
                 if n < len(srcs)}

    stop = threading.Event()
    cancelled = {"flag": False}
    steer: list[str] = []
    brain: list[dict] = []


    def watch_stdin():
        """Lines on stdin, checked between events: cancel and steer.

        The thread path shares the socket's steer list with `run_turn`
        directly; across the process boundary the same line protocol that
        carries the cancel carries the steer, appended to the list handed
        to `run_turn` below.
        """
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("cancel"):
                    cancelled["flag"] = True
                    stop.set()
                    return
                if "steer" in msg:
                    text = str(msg.get("steer") or "")
                    if text:
                        steer.append({"text": text,
                                      "id": msg.get("steer_id") or None})
                if msg.get("brain") is not None:
                    payload = msg.get("brain")
                    if isinstance(payload, dict):
                        brain.append({"kind": "brain", **payload})
        except Exception:  # noqa: BLE001
            pass
        # EOF (or a broken pipe) without a cancel: the parent closed the
        # control stream or died. A worker with no parent is an orphan.
        _parent_lost(cancelled, stop)
    threading.Thread(target=watch_stdin, daemon=True).start()

    out = sys.stdout
    started = time.time()
    crashed = {"flag": False}
    trace: list[dict] = []
    _start_watchdog(session, out, trace, "turn")
    brain_state = {"mode": arg("--brain") or "off", "pins": {}, "muted": set(),
                   "record": None}
    if brain_state["mode"] not in ("log", "review"):
        brain_state["mode"] = "off"
    try:
        for ev in agent.run_turn(messages, project=project, ref=ref, chat=chat,
                                 session=session,
                                 has_instructions=has_instructions,
                                 stop=stop, steer=steer,
                                 reasoning=config.reasoning_for(reasoning) if reasoning else None,
                                 max_steps=max_steps, trace=trace, policy=policy,
                                 brain=brain, brain_state=brain_state,
                                 brain_src=brain_src):
            # No accounting here. The parent owns the usage meter, the tool
            # counter and the metrics for both paths, doing it in the worker
            # too would bill every turn twice. The worker's only job is to
            # run the turn and stream what happened.
            kind = ev.get("type")
            out.write(json.dumps(ev, ensure_ascii=False) + "\n")
            out.flush()
            # Kill-safe trace: after every step, the cumulative trace rides
            # along as its own event. A hard kill cannot reach the finally
            # below, so this per-step copy is what lets a killed turn keep
            # the steps it completed, the parent takes the last one it saw.
            if kind in ("tool_end", "done", "error"):
                out.write(json.dumps({"type": "trace", "steps": trace}) + "\n")
                out.flush()
            if cancelled["flag"]:
                break
    except BaseException as exc:  # noqa: BLE001
        # Catch BaseException to handle KeyboardInterrupt, SystemExit, etc.
        out.write(json.dumps({"type": "error", "message": f"worker crashed: {exc}"[:400]}) + "\n")
        out.flush()
        crashed["flag"] = True
    finally:
        # The trace goes back even on a clean cancel. A hard kill cannot
        # reach the finally, which is why the parent also accepts the
        # cumulative trace after every step (see the per-step event below),
        # so a killed turn keeps what streamed to the interface.
        out.write(json.dumps({"type": "trace", "steps": trace}) + "\n")
        out.flush()
        audit.record("turn_worker_exit", session=session, backend="turn_worker",
                     status="error" if crashed["flag"] else "ok",
                     wall_s=round(time.time() - started, 1))
    return 0


def _run_assistant_worker(argv: list[str]) -> int:
    """The assistant's subprocess entry: the session's second worker.

    Same shape as the agent's: one process, events as JSON lines on stdout,
    a cooperative cancel on stdin. It reads nothing from the session record
    while it runs (the handshake carried everything) and it writes nothing
    to the transcript store: the parent's driver owns both ends, so a worker
    that dies mid-reply loses nothing the parent has not already got.
    """
    from . import assistant, audit, config

    session = _arg(argv, "--session")
    config.ensure_home()
    config.load_env()

    # The assistant's state arrives on stdin as one JSON line: the session
    # record as it stood before this prompt, with `assistant` holding the
    # history the reply continues.
    try:
        raw = sys.stdin.readline()
        handshake = json.loads(raw or "{}")
    except Exception:
        handshake = {}
    rec = dict(handshake.get("assistant") or {})
    text = str(rec.pop("text", "") or "")
    cfg = assistant.settings_of(rec)

    stop = threading.Event()
    cancelled = {"flag": False}

    def watch_stdin():
        # Cancel only. The assistant has no steer: it is a side conversation,
        # not a turn to redirect.
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("cancel"):
                    cancelled["flag"] = True
                    stop.set()
                    return
        except Exception:  # noqa: BLE001
            pass
        _parent_lost(cancelled, stop)
    threading.Thread(target=watch_stdin, daemon=True).start()

    out = sys.stdout
    started = time.time()
    crashed = {"flag": False}
    trace: list[dict] = []
    _start_watchdog(session, out, trace, "assistant")
    try:
        for ev in assistant.run_turn(rec, text, cfg, stop=stop, trace=trace):
            out.write(json.dumps(ev, ensure_ascii=False) + "\n")
            out.flush()
            if ev.get("type") in ("tool_end", "done", "error"):
                out.write(json.dumps({"type": "trace", "steps": trace}) + "\n")
                out.flush()
            if cancelled["flag"]:
                break
    except BaseException as exc:  # noqa: BLE001
        out.write(json.dumps(
            {"type": "error", "message": f"assistant worker crashed: {exc}"[:400]}) + "\n")
        out.flush()
        crashed["flag"] = True
    finally:
        out.write(json.dumps({"type": "trace", "steps": trace}) + "\n")
        out.flush()
        audit.record("assistant_worker_exit", session=session, backend="turn_worker",
                     status="error" if crashed["flag"] else "ok",
                     wall_s=round(time.time() - started, 1))
    return 0


def main() -> int:
    code = _run_worker(sys.argv[1:])
    # The stdin watcher is a daemon thread still blocked on the pipe; a normal
    # interpreter shutdown trips over it and prints `Fatal Python error:
    # _enter_buffered_busy ...  possibly due to daemon threads` on every
    # cancelled turn. Everything that matters (events, trace, audit) was
    # already flushed by the worker's own paths, so the process exits hard and
    # skips the shutdown that a dead reader cannot survive.
    os._exit(code)


if __name__ == "__main__":
    sys.exit(main())