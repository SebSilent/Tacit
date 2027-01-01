import atexit
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx

from . import config, launcher, proctools

# Only this process's Popen handles live here. The JSON rows under JOBS_DIR are
# authoritative: a later turn worker has no handle, but can still read and stop
# the job by its persisted pid/pgid.
BG: dict[str, dict] = {}
TAG_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
BLOCK_RE = re.compile(r"</(p|div|li|h[1-6]|tr|section|article)>", re.I)
ANY_TAG = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"[ \t]+")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
JOB_STOP_TIMEOUT = 5.0
# Retention: a finished job keeps its record and log for a week, and at most
# JOB_MAX_RECORDS finished records are kept on top of that. Running jobs are
# never pruned. Reads are bounded by _read_tail; this bounds what accumulates.
JOB_RETENTION_S = 7 * 24 * 3600.0
JOB_MAX_RECORDS = 200


def _new_id() -> str:
    return uuid.uuid4().hex[:6]


def _job_path(bid: str) -> Path:
    return config.JOBS_DIR / f"{bid}.json"


def _load_job(bid: str) -> dict | None:
    key = str(bid or "").strip()
    if not JOB_ID_RE.fullmatch(key):
        return None
    rec = config.read_json(_job_path(key), None)
    if not isinstance(rec, dict) or not rec.get("pid") or str(rec.get("id") or key) != key:
        return None
    rec["id"] = key
    return rec


def _job_records() -> list[dict]:
    try:
        paths = sorted(config.JOBS_DIR.glob("*.json"))
    except OSError:
        return []
    return [rec for path in paths if (rec := _load_job(path.stem)) is not None]


def _local_proc(bid: str, rec: dict):
    proc = (BG.get(bid) or {}).get("proc")
    try:
        return proc if proc is not None and proc.pid == int(rec["pid"]) else None
    except (AttributeError, TypeError, ValueError):
        return None


def _root_alive(rec: dict, proc=None) -> bool:
    if proc is not None:
        return proc.poll() is None
    try:
        return proctools._pid_alive(int(rec["pid"]))
    except (KeyError, TypeError, ValueError, OSError):
        return False


def _tree_alive(rec: dict, proc=None) -> bool:
    """Check the durable kill boundary, not just a shell that may have exited."""
    # Poll a local handle first even on POSIX: that reaps an exited root instead
    # of mistaking its zombie for a live process group.
    root_alive = _root_alive(rec, proc)
    if os.name == "nt":
        # Windows has no durable process-group id. taskkill /T is the tree
        # boundary while its root exists; a dead root is handled as exited.
        return root_alive
    try:
        pgid = int(rec.get("pgid") or rec["pid"])
    except (KeyError, TypeError, ValueError):
        return root_alive
    # A killed-but-unreaped member is a zombie, and killpg(pgid, 0) succeeds on
    # zombies: after a cross-process stop the starter is gone and nobody waits,
    # so the signal probe alone reported every stopped tree as still running.
    return proctools.group_alive(pgid)


def _job_state(bid: str, rec: dict) -> str:
    if rec.get("state") == "stopped":
        return "stopped"
    proc = _local_proc(bid, rec)
    if proc is not None:
        code = proc.poll()
        if code is not None:
            return f"exited {code}"
    return "running" if _root_alive(rec) else "exited"


def _read_tail(path: Path, tail: int) -> tuple[str, bool]:
    """Read at most four UTF-8 bytes per requested character, from the end."""
    try:
        limit = max(0, int(tail))
    except (TypeError, ValueError):
        limit = 4000
    try:
        with path.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            count = min(size, limit * 4)
            if not count:
                return "", bool(size)
            fh.seek(-count, os.SEEK_END)
            raw = fh.read(count)
    except FileNotFoundError:
        return "", False
    text = raw.decode("utf-8", "replace")
    truncated = size > count or len(text) > limit
    return text[-limit:], truncated


def _dbg(site, pid, how, ok, error=""):
    try:
        from . import debuglog
        debuglog.signal_sent(site, pid, how, ok, error)
    except Exception:  # noqa: BLE001
        pass


def _signal_tree(rec: dict) -> tuple[bool, str]:
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(int(rec["pid"]))],
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                errors="replace", timeout=15)
            if result.returncode:
                detail = (result.stderr or result.stdout or
                          f"taskkill exited {result.returncode}").strip()
                _dbg("extras._signal_tree", rec.get("pid"), "taskkill /T /F",
                     False, detail)
                return False, detail
            _dbg("extras._signal_tree", rec.get("pid"), "taskkill /T /F", True)
            return True, ""
        pgid = int(rec.get("pgid") or 0)
        if pgid:
            os.killpg(pgid, signal.SIGKILL)
            _dbg("extras._signal_tree", pgid, "killpg SIGKILL", True)
        else:
            os.kill(int(rec["pid"]), signal.SIGKILL)
            _dbg("extras._signal_tree", rec["pid"], "kill SIGKILL", True)
        return True, ""
    except Exception as e:  # noqa: BLE001
        _dbg("extras._signal_tree", rec.get("pgid") or rec.get("pid"),
             "signal", False, str(e))
        return False, str(e)


def _wait_tree(rec: dict, proc=None) -> bool:
    deadline = time.monotonic() + JOB_STOP_TIMEOUT
    while True:
        if proc is not None:
            try:
                proc.wait(timeout=0)
            except subprocess.TimeoutExpired:
                pass
            except Exception:  # noqa: BLE001
                pass
        if not _tree_alive(rec, proc):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _identity_proven(rec: dict, proc=None) -> bool:
    """May this record's kill boundary be signalled?

    A local Popen handle is ownership itself. Without one, the persisted pid
    must still be the process the record registered: a reused pid is a
    stranger, and killing its tree (or group) would be killing somebody
    else's work. On POSIX a group whose leader pid is unoccupied needs no
    proof: no new session leader can hold that number, so killpg reaches only
    the old group's members. A record with no identity at all (written before
    identity tracking) is refused while its leader lives.
    """
    if proc is not None:
        return True
    try:
        pid = int(rec.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    identity = rec.get("identity")
    if os.name == "nt":
        if not proctools._pid_alive(pid):
            return True  # nothing left to signal; the caller reports exited
        return identity is not None and proctools.process_identity(pid) == identity
    try:
        pgid = int(rec.get("pgid") or pid)
    except (TypeError, ValueError):
        return False
    if proctools._pid_alive(pgid):
        return identity is not None and proctools.process_identity(pgid) == identity
    return True


def _stop_record(bid: str, rec: dict) -> tuple[str, str]:
    proc = _local_proc(bid, rec)
    if rec.get("state") == "stopped":
        return "already", f"already stopped [{bid}]"
    if not _tree_alive(rec, proc):
        return "already", f"already exited [{bid}]"
    if not _identity_proven(rec, proc):
        try:
            from . import debuglog
            debuglog.signal_refused(
                "extras._stop_record", rec.get("pgid") or rec.get("pid"),
                "identity not proven; nothing was killed")
        except Exception:  # noqa: BLE001
            pass
        return "error", (f"ERROR: could not stop [{bid}]: the process identity could "
                         "not be proven, so nothing was killed (the pid may have "
                         "been reused, or the record predates identity tracking)")
    ok, detail = _signal_tree(rec)
    if not ok:
        # A concurrent stop or a natural exit can win the race. That is not a
        # successful kill by this call, and must not be reported as one.
        if not _wait_tree(rec, proc):
            return "error", f"ERROR: could not stop [{bid}]: {detail}"
        return "already", f"already exited [{bid}]"
    if not _wait_tree(rec, proc):
        return "error", (f"ERROR: could not stop [{bid}]: process tree is still running "
                         f"after {JOB_STOP_TIMEOUT:.0f}s")
    if proc is not None:
        # Reap the root we own: dropping the Popen without wait() leaves a
        # zombie on POSIX for as long as this process lives.
        try:
            proc.wait(timeout=1)
        except Exception:  # noqa: BLE001
            pass
    rec["state"] = "stopped"
    rec["stopped"] = time.time()
    try:
        config.write_json(_job_path(bid), rec)
    except Exception as e:  # noqa: BLE001
        BG.pop(bid, None)
        return "error", f"ERROR: terminated [{bid}], but could not update its registry: {e}"
    BG.pop(bid, None)
    return "stopped", f"stopped [{bid}]"


def bg_start(command: str, project: str | None = None, cwd: str | None = None,
             session: str = "", notify: bool = False) -> str:
    cmd = str(command or "").strip()
    if not cmd:
        return "ERROR: empty command"
    # No explicit `cwd` and no usable project means this session's scratch folder, not
    # the user's home directory; the same rule `agent._root` uses.
    work = cwd or str(config.work_root(project, session))
    config.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    bid = _new_id()
    while _job_path(bid).exists():
        bid = _new_id()
    output = config.JOBS_DIR / f"{bid}.log"
    proc = None
    rec = None
    try:
        # contain=False is deliberate: an ordinary turn-worker exit must not
        # close a kill-on-close job and take the background command with it.
        # Closing the parent's log handle after spawn is safe; the child keeps
        # its own duplicated handle and never inherits the worker control pipe.
        # POSIX runs the list form through config.SHELL: shell=True with a
        # string would have let sh -c interpret the command, a third shell
        # with subtly different rules from the one the sandbox runs (and fish
        # would have sourced its config on every job, see config.SHELL).
        with output.open("wb") as log:
            windows = os.name == "nt"
            kwargs = {"start_new_session": True} if not windows else {}
            spawn_argv = cmd if windows else [config.SHELL, "-c", cmd]
            proc = proctools.spawn(
                "tacit-bg", spawn_argv, session=str(session or ""), cwd=work,
                contain=False, mark=False, shell=windows,
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                **kwargs)
        rec = {"id": bid, "pid": proc.pid,
               "pgid": None if os.name == "nt" else proc.pid,
               "identity": proctools.process_identity(proc.pid),
               "session": str(session or ""), "command": cmd, "cwd": work,
               "started": time.time(), "output": str(output), "state": "running",
               # Whether this job owes the session a word when it ends, across a
               # restart included. Off unless asked for: a completion notice is a
               # turn the agent takes unprompted, and most jobs do not deserve one.
               "notify": bool(notify)}
        config.write_json(_job_path(bid), rec)
    except Exception as e:  # noqa: BLE001
        # Never leave an unregistered process behind when persistence fails.
        if proc is not None and rec is not None:
            _signal_tree(rec)
            _wait_tree(rec, proc)
        return f"ERROR: {e}"
    BG[bid] = {"proc": proc, **rec}
    _prune_jobs()
    return (f"started [{bid}] in {work}: {cmd}\nread it with bg_output(id='{bid}')"
            + ("\nthis job will report back when it ends, even across a restart"
               if notify else ""))


def _prune_jobs() -> None:
    """Retention for finished jobs: age first, then count. Running jobs stay.

    The record and its log go together, so a pruned job leaves neither a row
    pointing at a missing log nor a log nobody can name. A job that finished
    longer than JOB_RETENTION_S ago is dropped; of the rest, only the newest
    JOB_MAX_RECORDS finished records are kept.
    """
    now = time.time()
    finished: list[tuple[float, dict]] = []
    for rec in _job_records():
        bid = str(rec.get("id") or "")
        if _job_state(bid, rec) == "running":
            continue
        try:
            ts = float(rec.get("stopped") or rec.get("started") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        finished.append((ts, rec))
    finished.sort(key=lambda pair: pair[0])

    def _drop(rec: dict) -> None:
        bid = str(rec.get("id") or "")
        try:
            _job_path(bid).unlink(missing_ok=True)
            Path(rec.get("output") or str(_job_path(bid).with_suffix(".log"))).unlink(
                missing_ok=True)
        except OSError:
            pass

    fresh = []
    for ts, rec in finished:
        if now - ts > JOB_RETENTION_S:
            _drop(rec)
        else:
            fresh.append((ts, rec))
    for _ts, rec in fresh[:max(0, len(fresh) - JOB_MAX_RECORDS)]:
        _drop(rec)


def bg_output(bid: str, tail: int = 4000) -> str:
    key = str(bid or "").strip()
    if not key:
        # No id asks the other question, and it is the one a restarted server
        # faces first: what is still running here that I did not start?
        return bg_jobs()
    rec = _load_job(key)
    if not rec:
        names = ", ".join(r["id"] for r in _job_records()
                          if _job_state(str(r.get("id") or ""), r) == "running") or "none"
        return f"ERROR: no background job '{bid}'. Running: {names}"
    try:
        body, truncated = _read_tail(Path(rec.get("output") or
                                           config.JOBS_DIR / f"{key}.log"), tail)
    except OSError as e:
        return f"ERROR: could not read background job '{key}': {e}"
    if truncated:
        body = "...(truncated)\n" + body
    state = _job_state(key, rec)
    try:
        elapsed = round(time.time() - float(rec["started"]), 1)
    except (KeyError, TypeError, ValueError):
        elapsed = 0
    return f"[{key}] {state} | {elapsed}s\n{body.strip() or '(no output yet)'}"


def bg_stop(bid: str) -> str:
    key = str(bid or "").strip()
    rec = _load_job(key)
    if not rec:
        return f"ERROR: no background job '{key}'"
    return _stop_record(key, rec)[1]


def stop_session_jobs(session: str) -> int:
    """Stop every persisted job owned by this session; count actual stops."""
    key = str(session or "")
    if not key:
        return 0
    count = 0
    for rec in _job_records():
        bid = str(rec.get("id") or "")
        if rec.get("session") == key and _stop_record(bid, rec)[0] == "stopped":
            count += 1
    return count


def _stop_jobs_at_server_exit() -> None:
    """A worker exit preserves jobs; the actual server's normal exit does not."""
    if config.SERVER is None:
        return
    for rec in _job_records():
        try:
            _stop_record(str(rec.get("id") or ""), rec)
        except Exception:  # noqa: BLE001
            pass


atexit.register(_stop_jobs_at_server_exit)


def fetch(url: str, max_chars: int | None = None) -> str:
    target = str(url or "").strip()
    if not re.match(r"^https?://", target, re.I):
        return "ERROR: url must start with http:// or https://"
    try:
        with httpx.Client(timeout=httpx.Timeout(20.0, read=40.0), follow_redirects=True) as client:
            r = client.get(target, headers={"User-Agent": "Tacit"})
    except httpx.HTTPError as e:
        return f"ERROR: {e}"
    if r.status_code >= 400:
        return f"ERROR: HTTP {r.status_code}"
    ctype = r.headers.get("content-type", "")
    body = r.text
    if "html" in ctype.lower():
        body = TAG_RE.sub(" ", body)
        body = BLOCK_RE.sub("\n", body)
        body = ANY_TAG.sub(" ", body)
        body = html.unescape(body)
        body = "\n".join(WS_RE.sub(" ", ln).strip() for ln in body.splitlines())
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
    limit = max_chars or config.FETCH_LIMIT
    head = f"{target} -> {r.status_code}, {len(body)} chars\n"
    return head + (body[:limit] + f"\n...(truncated, {len(body)} chars total)" if len(body) > limit else body)


# Tacit's own metadata about a snapshot. None of it is a file of the project, so
# none of it is counted, compared, or restored into the workspace.
_SIDECARS = (".label", ".session", ".message", ".bytes")


def snapshot(root: str, label: str = "", session: str = "", message=None) -> str:
    src = Path(str(root or "")).expanduser()
    if not src.is_dir():
        return f"ERROR: {root} is not a directory"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = config.CHECKPOINT_DIR / f"{stamp}-{_new_id()}"
    count = 0
    try:
        for path in src.rglob("*"):
            if not path.is_file():
                continue
            try:
                rel_parts = path.relative_to(src).parts
            except ValueError:
                continue
            # Only the path *inside* the project counts. Testing absolute parts
            # would skip everything whenever the project itself sat in a folder
            # named build/ dist/ checkpoints/ …
            if any(part in config.SNAPSHOT_SKIP for part in rel_parts):
                continue
            if path.stat().st_size > config.SNAPSHOT_MAX_FILE:
                continue
            rel = path.relative_to(src)
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(path.read_bytes())
            count += 1
            if count >= config.SNAPSHOT_MAX_FILES:
                break
    except Exception as e:
        return f"ERROR: {e}"
    if label:
        try:
            (dest / ".label").write_text(label, encoding="utf-8")
        except Exception:
            pass
    if session:
        try:
            (dest / ".session").write_text(str(session), encoding="utf-8")
        except Exception:
            pass
    if message is not None:
        # Which stored row this snapshot belongs to: an index into the session's
        # message list, written as a sidecar next to .label and .session. It is
        # metadata *about* the message, never content in it, which is the
        # constraint agent.py:2047 sets ("snapshots live outside the transcript on
        # purpose"): the transcript sent to the model and the saved markdown
        # export are untouched, and a snapshot taken by the agent's own tool --
        # with no message behind it -- simply has no marker.
        try:
            (dest / ".message").write_text(str(int(message)), encoding="utf-8")
        except Exception:
            pass
    # What this snapshot cost, written beside it. Usage and the collector read one
    # small file per snapshot instead of re-walking every tree in the home, which is
    # the difference between a panel that opens and a panel that stats a gigabyte.
    try:
        (dest / ".bytes").write_text(str(_tree_bytes(dest)), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    # The allocation is enforced where the growth happens. A budget checked only
    # when someone opens a panel is a budget that a week of unattended turns walks
    # straight past.
    try:
        gc_snapshots()
    except Exception:  # noqa: BLE001
        pass
    return f"snapshot {dest.name}: {count} file(s)" + (f", {label}" if label else "")


def drop_message_links(session: str, from_index: int) -> int:
    """Un-link snapshots that pointed at rows a rewind deleted. Returns how many.

    A snapshot is a real undo point and is never deleted here, only its claim
    about *which message* caused it. `truncate_from` (routers/chat.py) rewinds a
    session's stored history, so every marker at or past the cut now counts rows
    that no longer exist. The transcript then grows back and a stale index lands
    on an unrelated message: a control that opens compare against a snapshot from
    a discarded branch is worse than no control, because it looks authoritative.

    With the marker gone the snapshot drops out of the per-message decoration:
    `snapshot_index` reads `None`, the renderer skips it, and still appears in
    the Snapshots panel. That is the honest state: we know it belongs to this
    session, we no longer know which turn made it.
    """
    root = config.CHECKPOINT_DIR
    if not session or not root.is_dir():
        return 0
    dropped = 0
    for path in root.iterdir():
        if not path.is_dir():
            continue
        try:
            if (path / ".session").read_text(encoding="utf-8").strip() != session:
                continue
        except Exception:  # noqa: BLE001
            continue                      # not this session's, or unreadable
        try:
            if int((path / ".message").read_text(encoding="utf-8").strip()) < from_index:
                continue
        except Exception:  # noqa: BLE001
            continue                      # no marker, or corrupt: nothing to drop
        try:
            (path / ".message").unlink()
            dropped += 1
        except Exception:  # noqa: BLE001
            pass
    return dropped


def list_snapshots() -> str:
    root = config.CHECKPOINT_DIR
    if not root.is_dir():
        return "no snapshots yet"
    rows = sorted([p for p in root.iterdir() if p.is_dir()], reverse=True)[:20]
    if not rows:
        return "no snapshots yet"
    out = []
    for p in rows:
        label = ""
        try:
            label = (p / ".label").read_text(encoding="utf-8").strip()
        except Exception:
            pass
        n = sum(1 for f in p.rglob("*") if f.is_file())
        out.append(f"{p.name}  {n} file(s)" + (f"  - {label}" if label else ""))
    return "\n".join(out)


def snapshot_index(limit: int = 200, session: str = "") -> list[dict]:
    """Structured snapshots for the UI timeline (the string helpers below stay
    for the agent tools).

    Each row carries what the timeline needs without re-stat'ing the tree: the
    id, when it was taken, its label, and the files it holds. A session filter
    keeps only the snapshots that session took; snapshots with no session
    marker (the agent's own tool, or anything from before this change) show
    under the empty filter only, so nothing old disappears from the global
    view.
    """
    root = config.CHECKPOINT_DIR
    if not root.is_dir():
        return []
    dirs = sorted([p for p in root.iterdir() if p.is_dir()], reverse=True)
    rows = []
    for path in dirs[:max(1, min(int(limit or 200), 1000))]:
        label = ""
        try:
            label = (path / ".label").read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001
            label = ""
        marker = ""
        try:
            marker = (path / ".session").read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001
            marker = ""
        if session and marker != session:
            continue
        # The row this snapshot belongs to, if it knows. Anything without the
        # marker -- the agent's own `snapshot` tool, and every snapshot taken
        # before this existed -- reads as None rather than 0, so the UI draws no
        # button instead of pointing one at the wrong message.
        message = None
        try:
            message = int((path / ".message").read_text(encoding="utf-8").strip())
        except Exception:  # noqa: BLE001
            message = None
        files, total = [], 0
        for f in path.rglob("*"):
            if f.is_file() and f.name not in _SIDECARS:
                files.append(str(f.relative_to(path)))
                try:
                    total += f.stat().st_size
                except Exception:  # noqa: BLE001
                    pass
        created = ""
        m = re.match(r"^(\d{8})-(\d{6})-", path.name)
        if m:
            d, t = m.group(1), m.group(2)
            created = (f"{d[0:4]}-{d[4:6]}-{d[6:8]} "
                       f"{t[0:2]}:{t[2:4]}:{t[4:6]}")
        rows.append({
            "name": path.name,
            "label": label,
            "session": marker,
            "message": message,
            "created": created,
            "file_count": len(files),
            "files": sorted(files)[:200],
            "truncated": len(files) > 200,
            "bytes": total,
        })
    return rows


def snapshot_detail(name: str) -> dict | None:
    return next((s for s in snapshot_index(1000) if s["name"] == str(name or "").strip()), None)


# ── how much room snapshots take, and keeping them inside it ────────────
# Undo points are worth disk, but not all the disk. These three answer where they
# are, what they cost, and what to let go of, and the collector's one rule is that
# the newest snapshot survives: an undo point taken a second ago is the one a
# person is about to need, and deleting it to satisfy a budget would be the
# opposite of what a snapshot is for.

def _tree_bytes(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        if f.is_file() and f.name not in _SIDECARS:
            try:
                total += f.stat().st_size
            except Exception:  # noqa: BLE001
                pass
    return total


def _snapshot_bytes(path: Path) -> int:
    """A snapshot's size, from its sidecar when it has one.

    Snapshots taken before the sidecar existed are measured once and then carry
    it, so the cost of a legacy home is paid on the first look rather than on every
    look after it.
    """
    try:
        return int((path / ".bytes").read_text(encoding="utf-8").strip())
    except Exception:  # noqa: BLE001
        pass
    total = _tree_bytes(path)
    try:
        (path / ".bytes").write_text(str(total), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return total


def _snapshot_dirs() -> list[Path]:
    root = config.CHECKPOINT_DIR
    if not root.is_dir():
        return []
    # Modification time, not the name: the stamp in a name has second resolution
    # and a random suffix after it, so two snapshots taken in the same second would
    # sort by that suffix and the collector could call the newer one older.
    def _key(p: Path):
        try:
            return (p.stat().st_mtime, p.name)
        except OSError:
            return (0.0, p.name)
    return sorted((p for p in root.iterdir() if p.is_dir()), key=_key, reverse=True)


def snapshot_usage() -> dict:
    """Where snapshots live, what they cost, and what the allocation is."""
    dirs = _snapshot_dirs()
    sizes = [(p.name, _snapshot_bytes(p)) for p in dirs]
    total = sum(b for _, b in sizes)
    budget = config.snapshot_budget()
    return {"ok": True, "dir": str(config.CHECKPOINT_DIR),
            "bytes": total, "count": len(sizes), "budget": budget,
            "over": max(0, total - budget) if budget else 0,
            "newest": sizes[0][0] if sizes else "",
            "oldest": sizes[-1][0] if sizes else "",
            "default_budget": config.SNAPSHOT_BUDGET_DEFAULT}


def _safe_snapshot_dir(name: str) -> Path | None:
    """A snapshot directory by name, and nothing else.

    The name reaches this from a request body, so it is resolved and checked to be
    a direct child of the checkpoint directory: a name carrying a path separator or
    a parent segment must not turn a delete into an arbitrary rmtree.
    """
    text = str(name or "").strip()
    if not text or text != Path(text).name or text in (".", ".."):
        return None
    root = config.CHECKPOINT_DIR
    path = (root / text).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError:
        return None
    return path if path.is_dir() else None


def drop_session_snapshots(session: str) -> int:
    """Delete every checkpoint a session took. Returns how many.

    Snapshots are deliberately NOT kept when a session is trashed: they are large
    copies of the workspace, and a recoverable conversation is the point, not a
    recoverable undo history. The delete confirmation says so before it happens.
    """
    session = str(session or "").strip()
    if not session:
        return 0
    root = config.CHECKPOINT_DIR
    if not root.is_dir():
        return 0
    dropped = 0
    for path in root.iterdir():
        if not path.is_dir():
            continue
        try:
            if (path / ".session").read_text(encoding="utf-8").strip() != session:
                continue
        except Exception:  # noqa: BLE001
            continue
        try:
            shutil.rmtree(path)
            dropped += 1
        except Exception:  # noqa: BLE001
            pass
    return dropped


def delete_snapshot(name: str) -> dict:
    path = _safe_snapshot_dir(name)
    if path is None:
        return {"ok": False, "error": "no such snapshot"}
    size = _snapshot_bytes(path)
    try:
        shutil.rmtree(path)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
    return {"ok": True, "name": path.name, "freed": size}


def gc_snapshots(budget: int | None = None) -> dict:
    """Delete oldest-first until the total fits the allocation.

    The newest snapshot is never collected, even when it alone exceeds the budget:
    the report says so (`over`) rather than deleting the undo point a person is
    about to reach for. Unlimited (0) collects nothing.
    """
    budget = config.snapshot_budget() if budget is None else max(0, int(budget))
    dirs = _snapshot_dirs()
    sizes = [(p.name, _snapshot_bytes(p)) for p in dirs]
    total = sum(b for _, b in sizes)
    removed, freed = [], 0
    if budget and total > budget and len(sizes) > 1:
        for name, size in reversed(sizes[1:]):
            if total <= budget:
                break
            res = delete_snapshot(name)
            if res.get("ok"):
                removed.append(name)
                freed += size
                total -= size
    return {"ok": True, "removed": removed, "freed": freed, "bytes": total,
            "count": len(sizes) - len(removed), "budget": budget,
            "over": max(0, total - budget) if budget else 0}


def snapshot_compare(name: str, root: str, limit: int = 500) -> dict:
    """Compare a snapshot with the project as it stands now.

    Uses size-then-content so a cheap comparison answers most of the time and a
    full read only happens on a size match. Capped so a huge tree cannot stall
    the UI.
    """
    src = config.CHECKPOINT_DIR / str(name or "").strip()
    if not src.is_dir():
        return {"ok": False, "error": f"no snapshot '{name}'"}
    dest = Path(str(root or "")).expanduser()
    if not dest.is_dir():
        return {"ok": False, "error": f"{root} is not a directory"}

    def collect(base: Path) -> dict:
        out = {}
        for path in base.rglob("*"):
            # Every sidecar, not just the label: Tacit's own metadata about a
            # snapshot is not a file of the project, and comparing or restoring it
            # into the workspace puts Tacit's bookkeeping in the person's tree.
            if not path.is_file() or path.name in _SIDECARS:
                continue
            try:
                rel = path.relative_to(base)
            except ValueError:
                continue
            # relative parts only, see the note in snapshot()
            if any(part in config.SNAPSHOT_SKIP for part in rel.parts):
                continue
            rel_str = str(rel)
            try:
                out[rel_str] = path.stat().st_size
            except OSError:
                continue
            if len(out) >= limit:
                break
        return out

    old, new = collect(src), collect(dest)
    changed, added, removed = [], [], []
    for rel, size in old.items():
        if rel not in new:
            removed.append(rel)
        elif new[rel] != size:
            changed.append(rel)
        else:
            try:
                if (src / rel).read_bytes() != (dest / rel).read_bytes():
                    changed.append(rel)
            except OSError:
                changed.append(rel)
    for rel in new:
        if rel not in old:
            added.append(rel)
    return {
        "ok": True,
        "name": src.name,
        "project": str(dest),
        "changed": sorted(changed),
        "added": sorted(added),
        "removed": sorted(removed),
        "count": len(changed) + len(added) + len(removed),
        "truncated": len(old) >= limit or len(new) >= limit,
    }


def restore(name: str, root: str) -> str:
    src = config.CHECKPOINT_DIR / str(name or "").strip()
    if not src.is_dir():
        return f"ERROR: no snapshot '{name}'"
    dest = Path(str(root or "")).expanduser()
    if not dest.is_dir():
        return f"ERROR: {root} is not a directory"
    restored = 0
    for path in src.rglob("*"):
        if not path.is_file() or path.name in _SIDECARS:
            continue
        rel = path.relative_to(src)
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(path.read_bytes())
        restored += 1
    return f"restored {restored} file(s) from {src.name} into {dest}"


# ── self-restart ─────────────────────────────────────────────────────────
# Settings > Tools > Restart server. The dying process cannot start its own
# replacement, a child started before exit dies with the parent on every
# platform this runs on, so the work is split: this process asks uvicorn to
# exit through its own shutdown (lifespan hooks included), and a small
# detached watcher waits for the port to free, then starts the server once
# and blocks on it, which is what keeps the new process alive.

HANDSHAKE_FILE = "restart.json"
RESTART_LOG = "restart.log"
RESTART_STATE_FILE = "restart_state.json"
PORT_FREE_TIMEOUT = 30.0     # seconds to wait for the old listener to drop
COMEBACK_TIMEOUT = 20.0      # seconds to wait for the new listener to appear
# How long a finished restart's outcome stays worth reporting. A failure is news
# for the next few minutes, not for ever: once the server is back and has been
# serving for a while, `last_restart` is history, and history belongs in
# audit.jsonl rather than in the Settings panel.
RESTART_STATE_TTL = 900.0


def _server_command() -> list[str] | None:
    """The FALLBACK start command: this interpreter, as a module.

    Only for a server with no launcher script to hand the job to, an embedded
    run, a test client, a checkout that never ran install. Reusing this
    interpreter is right there (it is where the packages are) and the environment
    carries over.

    It is the fallback and not the rule. Starting the server this way is what
    made the Restart button a second launch path nobody could read: no console,
    the environment of a process already on its way out, and none of what
    run.bat sets. See `_start_command`.

    The marker token rides as the script's first argument, exactly where
    `proctools._marked_argv` puts it, so a server started by the fallback and a
    server started by the launcher are proved by the same command-line check.
    """
    exe = Path(sys.executable)
    if not exe.name.lower().startswith("python"):
        return None
    return [str(exe), "-m", "backend.main", launcher.SERVER_MARKER]


def _start_command() -> tuple[list[str] | None, str]:
    """(command, which path); the launcher script if there is one, else this interpreter.

    Decided when the button is pressed and written into the handshake, so the
    watcher runs the path the response reported instead of re-picking one after
    the fact. Re-resolving it in the watcher is how plan section 0.4 got two
    interpreters in one chain: `python` was looked up off PATH by a process whose
    parent had been started from a `.venv`.
    """
    script = launcher.launcher_path()
    if script is not None:
        # `/bin/sh script` rather than the script alone: the +x bit is not
        # guaranteed on a checkout, and sh does not need it.
        if config.OS == "Windows":
            return ["cmd.exe", "/c", str(script)], "launcher"
        return ["/bin/sh", str(script)], "launcher"
    cmd = _server_command()
    return (cmd, "interpreter") if cmd else (None, "none")


def restart_server() -> dict:
    """Ask this server to exit and leave a watcher behind to start the next one."""
    from . import audit

    server = getattr(config, "SERVER", None)
    if server is None:
        # No handle on the uvicorn.Server means Tacit was started some other way
        # (an embedded server, a test client). Killing the process from here
        # would be a guess about who owns it, so the honest answer is no.
        return {"ok": False,
                "error": "restart is only available when Tacit runs as its own server "
                         "(start it with run.bat / run.sh)"}
    if getattr(server, "should_exit", False):
        # A second press while the first exit is still in flight would spawn a
        # second watcher, and two starters on one port is a bind race.
        return {"ok": False, "error": "a restart is already in progress"}

    # Which path will start the next server, decided NOW and carried in the
    # handshake: the watcher must run the one this response reports, not
    # re-resolve a `python` off PATH after the parent is gone.
    start_cmd, via = _start_command()
    if not start_cmd:
        return {"ok": False, "error": "could not identify the interpreter to restart with, "
                                      "and no launcher script was found"}
    handshake = {"host": config.HOST, "port": config.PORT,
                 "pid": os.getpid(), "ts": time.time(),
                 "cmd": start_cmd, "via": via}
    try:
        config.HOME.mkdir(parents=True, exist_ok=True)
        (config.HOME / HANDSHAKE_FILE).write_text(json.dumps(handshake), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"could not write the restart handshake: {e}"}
    # `starting` before anything else happens, so a reader during the gap sees an
    # attempt in flight rather than the outcome of some earlier restart.
    record_restart_state("starting", via=via, cmd=start_cmd, port=config.PORT)

    # Detached: the watcher must outlive this process, and on Windows that
    # takes DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP; the POSIX side gets
    # start_new_session. Output goes to a log in ~/.tacit, not to a console
    # this process is about to lose.
    flags = 0
    kwargs: dict = {}
    if config.OS == "Windows":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    watcher_cmd = [str(sys.executable), "-c",
                   f"import sys; sys.path.insert(0, r'{config.ROOT}'); "
                   "from backend import extras; extras.restart_watch()"]
    watcher = None
    try:
        with open(config.HOME / RESTART_LOG, "ab") as log:
            # Spawned through proctools: the watcher is the one Tacit child
            # that MUST outlive its parent by design, so it gets no job object
            # (containment would kill it at restart) but keeps the argv marker
            # and the registry row, it is identifiable, and the next boot's
            # sweep reaps it if the restart never came back.
            watcher = proctools.spawn(
                proctools.ROLE_WATCHER, watcher_cmd, cwd=str(config.ROOT),
                contain=False,
                stdout=log, stderr=subprocess.STDOUT, creationflags=flags,
                **kwargs)
    except Exception as e:  # noqa: BLE001
        (config.HOME / HANDSHAKE_FILE).unlink(missing_ok=True)
        # This server stays up, the exit is only requested after the watcher is
        # proved running, but the attempt and its reason are still recorded.
        record_restart_state("failed", stage="watcher", detail=str(e),
                             via=via, cmd=start_cmd, port=config.PORT)
        return {"ok": False, "error": f"could not start the restart watcher: {e}"}
    finally:
        # Recorded even when the spawn failed: the attempt is the fact.
        audit.record("server_restart", backend="server", mode="restart",
                     pid=os.getpid(), port=config.PORT, host=config.HOST,
                     watcher=watcher.pid if watcher else 0, via=via)

    # Not os._exit: the point is that uvicorn's own shutdown runs, which stops
    # the analyzer, stops the MCP servers and removes the pid file.
    server.should_exit = True
    # `via` is the point of item 4: the response says which path starts the next
    # server, the launcher script a person runs, or this interpreter when there
    # is no script to run, instead of the caller having to wonder.
    return {"ok": True, "pid": os.getpid(), "watcher": watcher.pid,
            "port": config.PORT, "log": str(config.HOME / RESTART_LOG),
            "via": via, "cmd": start_cmd}


def _can_bind(host: str, port: int) -> bool:
    """True if a fresh listener could take host:port right now.

    Probed by binding, not connecting. A connect against a live listener fills
    its backlog (nothing accepts it) and the next connect is refused, which
    reads as a free port that is not free; measured here against a real
    listener. Binding is the exact test the new server will face. On POSIX the
    probe carries SO_REUSEADDR, which is what asyncio's create_server sets by
    default, so a port in TIME_WAIT from the old server's connections does not
    read as held; on Windows SO_REUSEADDR means something else entirely (it
    would let the probe share a live listener's port) and is left off, where a
    closed listener rebinds cleanly anyway.
    """
    import socket
    probe = socket.socket()
    try:
        if config.OS != "Windows":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((host if host != "0.0.0.0" else "127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        try:
            probe.close()
        except OSError:
            pass


def _port_busy(host: str, port: int, timeout: float) -> bool:
    """True if something accepts on host:port within the timeout."""
    import socket
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection((host or "127.0.0.1", port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def _restart_state_file() -> Path:
    return config.HOME / RESTART_STATE_FILE


def record_restart_state(state: str, *, stage: str = "", detail: str = "",
                         via: str = "", cmd: list[str] | None = None,
                         port: int = 0) -> None:
    """Leave the restart's outcome on disk for the next process to read.

    The awkward part about a failed restart is that nobody is left holding the
    fact: the watcher that knows it failed has no server to report through, and
    the browser has nothing to ask. `restart.log` records the running commentary,
    but a log file nobody opens is not making failure visible.

    So the outcome is written where whichever server comes back can read it,
    including one a person started by hand after the failure, and Settings >
    Server reports it. Written atomically because a reader must never see half a
    restart; a failed write is not worth failing the restart over.
    """
    payload = {"state": state, "stage": stage, "detail": detail, "via": via,
               "cmd": [str(p) for p in (cmd or [])], "port": port,
               "watcher": os.getpid(), "attempted_at": time.time()}
    path = _restart_state_file()
    try:
        tmp = Path(str(path) + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        pass


def restart_state(max_age: float = RESTART_STATE_TTL) -> dict:
    """The last restart's outcome, or {} when there is nothing recent to report.

    Age-gated on purpose: a failure is news for the next few minutes. After that
    it belongs in the audit log, not in the panel a person opens to check a port.
    """
    try:
        raw = json.loads(_restart_state_file().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(raw, dict):
        return {}
    try:
        age = time.time() - float(raw.get("attempted_at") or 0)
    except (TypeError, ValueError):
        return {}
    if not 0 <= age <= max_age:
        return {}
    if raw.get("state") == "starting":
        # A watcher that died mid-flight leaves `starting` behind and nothing
        # corrects it. Past the point where every branch of restart_watch would
        # have reported, silence IS the failure, so say that instead of letting
        # the panel show a restart in flight forever.
        stall = PORT_FREE_TIMEOUT + COMEBACK_TIMEOUT + 60.0
        if age > stall:
            return dict(raw, state="failed", stage="stalled",
                        detail="the restart watcher never reported an outcome")
    return raw


def restart_watch() -> None:
    """The detached watcher: wait for the port to free, start the server, block.

    Blocking on the child is what keeps the replacement alive after the old
    process is gone; exiting instead would orphan nothing only because there
    would be nothing left running.
    """
    import socket

    def log_line(text: str) -> None:
        try:
            with open(config.HOME / RESTART_LOG, "a", encoding="utf-8") as fh:
                fh.write(f"[restart] {text}\n")
        except Exception:
            pass

    try:
        handshake = json.loads((config.HOME / HANDSHAKE_FILE).read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        log_line(f"no handshake ({e}); nothing to do")
        record_restart_state("failed", stage="handshake", detail=str(e))
        return
    (config.HOME / HANDSHAKE_FILE).unlink(missing_ok=True)

    host = str(handshake.get("host") or "127.0.0.1")
    port = int(handshake.get("port") or 0)
    if not port:
        log_line("handshake named no port; nothing to do")
        record_restart_state("failed", stage="handshake",
                             detail="the handshake named no port")
        return

    # The old process was asked to exit, not killed, so the listener drops on
    # its own. If it is still there after the timeout, starting a replacement
    # would only produce a second process that loses the bind race and exits,
    # say so in the log and stop.
    end = time.time() + PORT_FREE_TIMEOUT
    while not _can_bind(host, port):
        if time.time() >= end:
            log_line(f"port {port} still held after {PORT_FREE_TIMEOUT:.0f}s; not starting "
                     "a replacement that would lose the bind race")
            record_restart_state("failed", stage="port", port=port,
                                 detail=f"port {port} was still held {PORT_FREE_TIMEOUT:.0f}s "
                                        "after the old server was asked to exit, so nothing "
                                        "was started")
            return
        time.sleep(0.25)

    # The path the button chose, out of the handshake, so the launcher script
    # that answered the request is the launcher script that runs. A handshake
    # written before this existed has no command in it, and only then does the
    # watcher decide for itself.
    cmd = handshake.get("cmd") or None
    via = str(handshake.get("via") or "")
    if not cmd:
        cmd, via = _start_command()
    if not cmd:
        log_line("could not identify the interpreter to restart with")
        record_restart_state("failed", stage="start", port=port,
                             detail="no launcher script was found and this interpreter could "
                                    "not be reused, start Tacit with run.bat / run.sh")
        return
    log_line(f"port {port} is free; starting via {via}: {' '.join(cmd)}")
    spawn_kwargs: dict = {}
    if via == "launcher":
        # Two things the launcher path needs that the interpreter path does not.
        # A marker token would be injected into `cmd.exe /c run.bat` and break
        # it, so the argv goes through untouched, the server the script starts
        # registers itself, marker and all. And on Windows the console is the
        # feature: a new window, which run.bat's `pause` keeps open if the
        # server dies. That is the difference between a failed restart a person
        # can read and one that only exists in restart.log.
        spawn_kwargs["mark"] = False
        if config.OS == "Windows":
            spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    elif any(m in cmd for m in proctools.MARKERS):
        # The fallback command already carries its marker: `_server_command` puts
        # it in argv so a server started by a script and one started here are
        # proved by the same check. Spawning it with the default `mark=True`
        # injected a second token and left the child reading
        # `backend.main tacit-server tacit-server`. Anything that arrives without
        # a marker, an older handshake, or one written by a caller that forgot,
        # still gets it added, because an unmarked server is one the next stop
        # step cannot see.
        spawn_kwargs["mark"] = False
    try:
        # The replacement server is marked (identifiable) but deliberately NOT
        # job-contained: it must outlive the watcher that started it, and a
        # kill-on-close job would take it down when the watcher exits. The
        # registry row is what the next boot's sweep uses to tell a live
        # server from an orphan.
        proc = proctools.spawn(proctools.ROLE_SERVER, cmd, cwd=str(config.ROOT),
                               contain=False, **spawn_kwargs)
    except Exception as e:  # noqa: BLE001
        log_line(f"failed to start the server: {e}")
        record_restart_state("failed", stage="spawn", detail=str(e),
                             via=via, cmd=cmd, port=port)
        return
    # The watcher's registry row comes off IMMEDIATELY, not once the server is
    # confirmed back: the replacement's own startup sweep runs before its port
    # is bound, so a watcher still registered at that moment looks exactly like
    # an orphan from a previous crash, and tree-killing it would kill the
    # server it just started. The log and the argv marker keep it identifiable
    # regardless; it exits on its own when the server it babysits exits.
    proctools.unregister(os.getpid())
    if _port_busy("127.0.0.1", port, COMEBACK_TIMEOUT):
        log_line(f"server is back on port {port} (pid {proc.pid})")
        record_restart_state("ok", stage="bind", via=via, cmd=cmd, port=port,
                             detail=f"pid {proc.pid} is listening on port {port}")
    else:
        # The one failure the deleted plan asked to make visible: started, never bound.
        # The console the launcher opened is what a person reads; this is what
        # Settings says once any server is answering again.
        detail = (f"the server started by {via or 'the watcher'} (pid {proc.pid}) never "
                  f"accepted on port {port} within {COMEBACK_TIMEOUT:.0f}s")
        log_line(f"server (pid {proc.pid}) did not accept on port {port} within "
                 f"{COMEBACK_TIMEOUT:.0f}s; it may have failed to start, see the log above")
        record_restart_state("failed", stage="bind", detail=detail,
                             via=via, cmd=cmd, port=port)
    code = proc.wait()
    log_line(f"server (pid {proc.pid}) exited with {code}")
    if code not in (0, None):
        # It bound, then died. Reporting `ok` after that would be a lie by the
        # time anyone reads it, and a crash-on-boot is the failure worth naming.
        record_restart_state("failed", stage="exit", via=via, cmd=cmd, port=port,
                             detail=f"the replacement server (pid {proc.pid}) exited with {code}")


# ── background jobs across a restart ────────────────────────────────────────
# A job's record and its log already outlived the server: `bg_start` wrote both
# under ~/.tacit/jobs the moment it spawned. What did not survive was the
# knowledge of how it ended. A server restarted while a build ran came back with
# the job still listed as running, no exit stamped, and no word to the session
# that started it - so the person learned the build had finished by opening the
# log by hand, which is not what a background job is for.
#
# These three functions close that. `reattach` runs once at boot, `reap` runs on
# a timer, and both are idempotent: the record carries its own `notified` flag,
# so a second pass - or a second server, after a crash - cannot post the same
# completion twice.
#
# Appended at the file's end because every line above it is cited by number in
# the documentation.

# How often the reaper looks. A job's completion is worth knowing about within a
# minute and not worth a busy loop.
JOB_REAP_S = 20.0
# A completion row is one line. The output stays in the log, where bg_output
# reads it from; a transcript is not a place to paste a build.
JOB_NOTIFY_CHARS = 240

_reaper: threading.Thread | None = None
_reaper_stop = threading.Event()


def _last_line(path: str) -> str:
    """The final non-empty line of a job's log, for the completion row."""
    try:
        body, _ = _read_tail(Path(path), 400)
    except OSError:
        return ""
    for line in reversed([ln.strip() for ln in body.splitlines()]):
        if line:
            return line[:JOB_NOTIFY_CHARS]
    return ""


def _stamp_finished(bid: str, rec: dict, state: str) -> dict:
    """Record that a job is over, once. Returns the record as stored."""
    if rec.get("finished"):
        return rec
    rec["finished"] = time.time()
    rec["exit_state"] = state
    try:
        config.write_json(_job_path(bid), rec)
    except Exception:  # noqa: BLE001 - a record that cannot be written is retried next pass
        return rec
    BG.pop(bid, None)
    return rec


def _notify_job(rec: dict) -> bool:
    """Tell the session that started this job how it ended.

    An idle session gets a turn, because that is what a completion is for: the
    agent reads the tail and says what happened. A busy one gets the row into the
    prompt queue instead of a second turn, and a session that no longer exists
    gets nothing - the log stays on disk for whoever goes looking.
    """
    from . import session_queue, session_state, session_runtime, store
    sid = str(rec.get("session") or "")
    if not sid or store.get(sid) is None:
        return False
    state = str(rec.get("exit_state") or "exited")
    tail = _last_line(str(rec.get("output") or ""))
    text = (f"Background job [{rec['id']}] {state} - {rec.get('command') or ''}"
            + (f"\nlast line: {tail}" if tail else "")
            + f"\nRead the rest with bg_output(id='{rec['id']}').")
    try:
        if session_runtime.turn_running(sid) or session_state.busy(sid):
            res = session_queue.enqueue(sid, text, origin="job")
            return bool(res.get("ok"))
        # The loop is handed the server's loop, which the lifespan stored when it
        # started the reaper: a driver thread has no running loop of its own.
        session_runtime.start_turn(sid, store.get(sid) or {}, text, origin="job",
                                   loop=_JOB_LOOP)
        return True
    except Exception:  # noqa: BLE001 - a delivery that failed is retried next pass
        return False


def reap(notify: bool = True) -> dict:
    """Stamp every finished job that has no stamp, and report the ones we noticed.

    Safe to call twice, from two servers, at any time: the record is the lock.
    """
    done, told = [], []
    for rec in _job_records():
        bid = str(rec.get("id") or "")
        state = _job_state(bid, rec)
        if state == "running":
            continue
        was_open = not rec.get("finished")
        rec = _stamp_finished(bid, rec, state)
        if was_open:
            done.append(bid)
        if notify and rec.get("notify") and not rec.get("notified"):
            if _notify_job(rec):
                rec["notified"] = time.time()
                try:
                    config.write_json(_job_path(bid), rec)
                except Exception:  # noqa: BLE001
                    continue
                told.append(bid)
    return {"finished": done, "notified": told}


def reclaim() -> dict:
    """Drop what nobody owns any more, and stop what outlived its session.

    A job whose session was deleted has no one left to read its output, and a
    record whose log is gone can never be read again. Either one left behind is a
    leak: a process still burning the machine, or a row that lies about a file
    that no longer exists.
    """
    from . import store
    dropped, stopped = [], []
    for rec in _job_records():
        bid = str(rec.get("id") or "")
        sid = str(rec.get("session") or "")
        orphan = bool(sid) and store.get(sid) is None
        if orphan and _job_state(bid, rec) == "running":
            _stop_record(bid, rec)
            stopped.append(bid)
        gone_log = not Path(rec.get("output") or "").exists()
        if orphan or gone_log:
            try:
                _job_path(bid).unlink(missing_ok=True)
            except OSError:
                continue
            dropped.append(bid)
    _prune_jobs()
    return {"dropped": dropped, "stopped": stopped}


def reattach() -> dict:
    """Take back the jobs this machine is still running, after a restart.

    The handle cannot come back - a Popen belongs to the process that spawned it -
    so what is restored is the harness's knowledge of the job: its record, its
    state, and whether it owes the session a word. Idempotent by the same
    `finished`/`notified` stamps, so calling it twice delivers nothing twice.
    """
    seen, running, exited = [], [], []
    for rec in _job_records():
        bid = str(rec.get("id") or "")
        state = _job_state(bid, rec)
        seen.append(bid)
        if state == "running":
            running.append(bid)
            # The stamp is written once. A second boot (or a second server after a
            # crash) must not make a job look newly adopted, and it is the record
            # of the reattachment rather than a heartbeat.
            if not rec.get("adopted"):
                rec["adopted"] = time.time()
                try:
                    config.write_json(_job_path(bid), rec)
                except Exception:  # noqa: BLE001
                    pass
        else:
            exited.append(bid)
    out = reap()
    return {"jobs": seen, "running": running, "already_done": exited,
            "finished_now": out["finished"], "notified": out["notified"]}


def jobs_list(session: str = "") -> list[dict]:
    """Every job this machine knows about, newest first, with its live state."""
    rows = []
    for rec in _job_records():
        if session and str(rec.get("session") or "") != str(session):
            continue
        bid = str(rec.get("id") or "")
        rows.append({"id": bid, "state": _job_state(bid, rec),
                     "command": str(rec.get("command") or "")[:200],
                     "session": str(rec.get("session") or ""),
                     "started": rec.get("started"), "finished": rec.get("finished"),
                     "exit_state": rec.get("exit_state") or "",
                     "notify": bool(rec.get("notify")),
                     "notified": bool(rec.get("notified")),
                     "adopted": bool(rec.get("adopted")),
                     "orphan": bool(rec.get("session")) and _session_gone(str(rec.get("session") or ""))})
    rows.sort(key=lambda r: -(float(r.get("started") or 0)))
    return rows


def _session_gone(sid: str) -> bool:
    from . import store
    try:
        return store.get(sid) is None
    except Exception:  # noqa: BLE001
        return False


def bg_jobs() -> str:
    """What this machine knows about background jobs, however it came to know it.

    A job that outlived the server that started it has no process handle here -
    only its record, its log, and the pid this machine can still see. That is
    enough to answer the two questions that matter after a restart: is it still
    running, and where is its output.
    """
    rows = jobs_list()
    if not rows:
        return "no background jobs known to this server"
    lines = [f"{len(rows)} background job(s):"]
    for r in rows:
        marks = []
        if r.get("adopted"):
            marks.append("adopted after a restart")
        if r.get("orphan"):
            marks.append("its session is gone")
        if r.get("notify") and not r.get("notified"):
            marks.append("will report back")
        lines.append(f"- [{r['id']}] {r['state']} · {r['command'][:80]}"
                     + (f" · {', '.join(marks)}" if marks else ""))
    return "\n".join(lines)


_JOB_LOOP = None


def start_job_reaper(loop=None) -> dict:
    """Reattach to what survived, then watch for what ends. Off the request path."""
    global _reaper, _JOB_LOOP
    _JOB_LOOP = loop
    out = {}
    try:
        out = reattach()
    except Exception as e:  # noqa: BLE001 - a broken job record must not stop the server
        out = {"error": str(e)[:200]}
    with threading.Lock():
        if _reaper is None or not _reaper.is_alive():
            _reaper_stop.clear()
            _reaper = threading.Thread(target=_reaper_loop, daemon=True,
                                       name="tacit-job-reaper")
            _reaper.start()
    return {"ok": True, **out}


def _reaper_loop() -> None:
    while not _reaper_stop.wait(JOB_REAP_S):
        try:
            reap()
            reclaim()
        except Exception:  # noqa: BLE001
            continue


def stop_job_reaper() -> dict:
    global _reaper
    _reaper_stop.set()
    with threading.Lock():
        t, _reaper = _reaper, None
    if t is not None and t.is_alive():
        t.join(timeout=2.0)
    return {"ok": True}
