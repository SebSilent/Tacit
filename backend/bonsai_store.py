"""A dedicated session store for the Bonsai harness, in its own directory.

The harness must have its OWN sessions, fully separate from main Tacit - not
main's store filtered by a tag (that let the old reused-SPA version wrongly tag
an existing main session as "bonsai" and leak it into the harness list). So this
is a small, self-contained store rooted at ``~/.tacit/bonsai_sessions``. Same
record shape as ``backend.store`` (so the harness code is unchanged), but a
different directory: a Bonsai session is never a main-Tacit session and vice
versa.

Every record it creates is a bonsai session by definition, so there is no tag to
get out of sync.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from . import config

_LOCK = threading.RLock()


def _dir() -> Path:
    return config.HOME / "bonsai_sessions"


def _index_path() -> Path:
    return _dir() / "index.json"


def _path(sid: str) -> Path:
    return _dir() / f"{sid}.json"


def _now() -> float:
    return round(time.time(), 3)


def index() -> list[dict]:
    rows = config.read_json(_index_path(), [])
    return rows if isinstance(rows, list) else []


def _write_index(rows: list[dict]) -> None:
    _dir().mkdir(parents=True, exist_ok=True)
    config.write_json(_index_path(), rows)


def list_sessions() -> list[dict]:
    return sorted(index(), key=lambda s: s.get("updated") or 0, reverse=True)


def create(title: str = "Bonsai session", model: str = "", mode: str = "agent",
           thinking: str = "high", project: str = "", sid: str = "") -> dict | None:
    _dir().mkdir(parents=True, exist_ok=True)
    sid = sid or uuid.uuid4().hex
    rec = {
        "id": sid, "title": title or "Bonsai session", "model": model, "mode": mode,
        "thinking": thinking, "project": project, "created": _now(), "updated": _now(),
        "messages": [], "bonsai": True,
    }
    config.write_json(_path(sid), rec)
    rows = [r for r in index() if r.get("id") != sid]
    rows.append({k: rec[k] for k in ("id", "title", "model", "mode", "thinking",
                                     "project", "created", "updated")})
    _write_index(rows)
    return rec


def get(sid: str) -> dict | None:
    try:
        rec = config.read_json(_path(sid), None)
    except Exception:  # noqa: BLE001
        return None
    return rec if isinstance(rec, dict) else None


def save(rec: dict) -> dict:
    rec["updated"] = _now()
    _dir().mkdir(parents=True, exist_ok=True)
    config.write_json(_path(rec["id"]), rec)
    rows = [r for r in index() if r.get("id") != rec["id"]]
    rows.append({k: rec.get(k) for k in ("id", "title", "model", "mode", "thinking",
                                         "project", "created", "updated")})
    _write_index(rows)
    return rec


def remove(sid: str) -> bool:
    p = _path(sid)
    existed = p.exists()
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    _write_index([r for r in index() if r.get("id") != sid])
    # the invocation log dies with its session (no orphaned telemetry)
    try:
        invocations_path(sid).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    return bool(existed)


# ── invocation telemetry (H-003) ────────────────────────────────────────────
# One JSONL line per model call, appended by the turn and never edited. This is
# the audit log of what every request actually carried: message/tool token
# estimates, reserved output, verbatim conversation rows. It is observability,
# not session state: nothing here is ever paged back into a prompt.

def invocations_path(sid: str) -> Path:
    return _dir() / f"{sid}.invocations.jsonl"


def append_invocations(sid: str, rows: list[dict]) -> int:
    if not sid or not rows:
        return 0
    try:
        _dir().mkdir(parents=True, exist_ok=True)
        with invocations_path(sid).open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, default=str) + "\n")
    except Exception:  # noqa: BLE001 - telemetry must never break a turn
        return 0
    return len(rows)


def read_invocations(sid: str, limit: int = 400) -> list[dict]:
    try:
        lines = invocations_path(sid).read_text(encoding="utf-8").splitlines()
    except Exception:  # noqa: BLE001 - a missing log is an empty log
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out[-max(0, int(limit)):]
