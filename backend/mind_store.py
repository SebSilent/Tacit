"""The `.mind` store: versioned SQLite + content-addressed blobs, one directory
per mind (H-004, BONSAI_HARNESS_AGENT_PLAN.md section 4.1).

SQLite is the authoritative index and state store; blobs live outside in
`blobs/<h2>/<sha256>` and hold bytes the index only references (raw outputs,
KV/soft-page payloads, vector pages). The rules that shaped the schema:

- **One mind = one directory** (`~/.tacit/bonsai_minds/<mind_id>/`): `mind.db`,
  `blobs/`, `backups/`. Per-mind uniqueness therefore needs no `mind_id`
  column anywhere — a table's UNIQUE constraint IS per-mind. Fork/merge
  lineage is explicit rows in `branches`; a fork never touches the parent.
- **Versioned**: `PRAGMA user_version` is the schema version; migrations run in
  one transaction per version, so a crash mid-migration leaves the file at the
  old version, never half-migrated.
- **Immutable vs projected**: `events`, `pins`, `commits`, `rejected_deltas`,
  and blob rows are immutable observations; `ledger`, `tasks`, `scratch`,
  `memory_items`, `assertions` are versioned projections. History survives
  updates: a changed pin is a new row; an assertion supersession keeps both
  rows with links and valid-time.
- **Idempotent**: unique constraints do the dedup work — an event whose stable
  `ext_id` already exists is a no-op, not a duplicate, and text-equality has no
  role in idempotency (plan operating rule 4).
- **Observable**: every retrieval writes `memory_access`; every commit and
  rejection row carries what happened and why.
- **Fingerprinted**: model-derived artifacts (`engrams`) carry the model
  fingerprint tuple and fail closed on mismatch (I-003).

v1 is deliberately single-writer per mind: WAL serves readers and crash
safety; multi-worker ownership rules arrive with the daemons (H-013). A mind
is not backed by or shared with the main Tacit session store anywhere.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from . import config

SCHEMA_VERSION = 3

# v1 DDL: the plan's table list (section 4.1), columns trimmed to what the P1
# acceptance criteria need. Every CREATE is IF NOT EXISTS so re-running v1 on a
# file where v1 already applied is exactly nothing.
_V1 = [
    """CREATE TABLE IF NOT EXISTS events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ext_id TEXT NOT NULL UNIQUE,
        ts REAL NOT NULL,
        role TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'turn',
        text TEXT NOT NULL DEFAULT '',
        blob_hash TEXT,
        tokens INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS episodes (
        episode_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        first_event INTEGER,
        last_event INTEGER)""",
    """CREATE TABLE IF NOT EXISTS entities (
        entity_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE)""",
    """CREATE TABLE IF NOT EXISTS relations (
        relation_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        subject TEXT NOT NULL,
        predicate TEXT NOT NULL,
        object TEXT NOT NULL,
        evidence TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE IF NOT EXISTS assertions (
        assertion_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        subject_path TEXT NOT NULL,
        predicate TEXT NOT NULL,
        object_value TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        origin TEXT NOT NULL DEFAULT 'unknown',
        confidence REAL NOT NULL DEFAULT 1.0,
        valid_from REAL,
        valid_to REAL,
        observed_at REAL,
        source_event TEXT,
        supersedes_id INTEGER REFERENCES assertions(assertion_id),
        commit_id TEXT,
        revision INTEGER,
        proposed_by TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS pins (
        pin_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        key TEXT NOT NULL,
        kind TEXT NOT NULL,
        value TEXT NOT NULL,
        source_event TEXT,
        evidence TEXT NOT NULL DEFAULT '[]',
        UNIQUE(key, value))""",
    """CREATE TABLE IF NOT EXISTS ledger (
        path TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        revision INTEGER NOT NULL,
        commit_id TEXT NOT NULL,
        updated REAL NOT NULL,
        evidence TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        parent_id TEXT REFERENCES tasks(task_id),
        title TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'open',
        owner TEXT NOT NULL DEFAULT '',
        created REAL NOT NULL,
        updated REAL NOT NULL,
        deps TEXT NOT NULL DEFAULT '[]',
        goal TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS scratch (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL DEFAULT '',
        updated REAL NOT NULL,
        expires REAL)""",
    """CREATE TABLE IF NOT EXISTS memory_items (
        item_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        tier TEXT NOT NULL DEFAULT 'L1',
        kind TEXT NOT NULL DEFAULT 'fact',
        text TEXT NOT NULL,
        salience REAL NOT NULL DEFAULT 1.0,
        source_event TEXT,
        blob_hash TEXT,
        hits INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        superseded_by TEXT,
        metadata TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS embeddings (
        item_id TEXT PRIMARY KEY REFERENCES memory_items(item_id),
        dim INTEGER NOT NULL,
        blob_hash TEXT NOT NULL,
        engine TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS doctrine (
        doctrine_id TEXT PRIMARY KEY,
        version INTEGER NOT NULL DEFAULT 1,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft',
        supersedes_id TEXT,
        created REAL NOT NULL,
        approved_by TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS engrams (
        engram_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        kind TEXT NOT NULL DEFAULT 'kv',
        blob_hash TEXT NOT NULL,
        model_fingerprint TEXT NOT NULL,
        span INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS triggers (
        trigger_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        condition TEXT NOT NULL,
        action TEXT NOT NULL DEFAULT 'prefetch',
        armed INTEGER NOT NULL DEFAULT 1,
        last_fired REAL)""",
    """CREATE TABLE IF NOT EXISTS commits (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        commit_id TEXT NOT NULL UNIQUE,
        ts REAL NOT NULL,
        delta TEXT NOT NULL,
        verdict TEXT NOT NULL DEFAULT 'accepted',
        proposed_by TEXT NOT NULL DEFAULT '',
        base_revision INTEGER NOT NULL,
        revision INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rejected_deltas (
        reject_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        delta TEXT NOT NULL,
        reason TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        base_revision INTEGER,
        proposed_by TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS memory_access (
        access_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        op TEXT NOT NULL,
        query TEXT NOT NULL DEFAULT '',
        refs TEXT NOT NULL DEFAULT '[]',
        hits INTEGER NOT NULL DEFAULT 0,
        tokens INTEGER NOT NULL DEFAULT 0,
        result TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS branches (
        branch_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        forked_from_mind TEXT,
        forked_from_commit TEXT,
        title TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS blobs (
        hash TEXT PRIMARY KEY,
        size INTEGER NOT NULL,
        created REAL NOT NULL,
        meta TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated REAL NOT NULL)""",
]

_V2 = ["""CREATE TABLE IF NOT EXISTS conflicts (
        conflict_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        subject_path TEXT NOT NULL,
        a_ref TEXT NOT NULL,
        b_ref TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'contradiction',
        status TEXT NOT NULL DEFAULT 'open',
        opened_by TEXT NOT NULL DEFAULT 'daemon.contradiction',
        resolved_commit TEXT)"""]

_V3 = ["""CREATE TABLE IF NOT EXISTS searches (
        search_id TEXT PRIMARY KEY,
        ts REAL NOT NULL,
        question TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'running',
        beam INTEGER NOT NULL DEFAULT 8,
        max_steps INTEGER NOT NULL DEFAULT 12,
        steps INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT '{}')"""]

_MIGRATIONS = {1: _V1, 2: _V2, 3: _V3}

_LOCK = threading.RLock()


def _dir(mind_id: str) -> Path:
    return config.HOME / "bonsai_minds" / mind_id


def _db_path(mind_id: str) -> Path:
    return _dir(mind_id) / "mind.db"


def _blobs_dir(mind_id: str) -> Path:
    return _dir(mind_id) / "blobs"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def now() -> float:
    return round(time.time(), 3)


class _Conn:
    """Open with the house rules: WAL, foreign keys on, commit-or-rollback,
    always close (memory_store's rule: a leaked handle locks the file)."""

    def __init__(self, mind_id: str):
        self.con = sqlite3.connect(str(_db_path(mind_id)), timeout=5.0)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA foreign_keys=ON")

    def __enter__(self):
        return self.con

    def __exit__(self, et, e, tb):
        try:
            self.con.commit() if et is None else self.con.rollback()
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.con.close()
        return False


def _user_version(con: sqlite3.Connection) -> int:
    return int(con.execute("PRAGMA user_version").fetchone()[0] or 0)


def migrate(mind_id: str) -> int:
    """Bring a mind to the current schema version; returns the version.

    One transaction per version: the version's DDL and the user_version stamp
    commit together or not at all, so an interrupted migration leaves the file
    at the old version (and the next open re-runs it). Re-running a version
    whose DDL already applied is a no-op, which is also what keeps re-opening
    an existing mind idempotent.
    """
    with _LOCK, _Conn(mind_id) as con:
        current = _user_version(con)
        if current >= SCHEMA_VERSION:
            return current
        for v in range(current + 1, SCHEMA_VERSION + 1):
            ddl = _MIGRATIONS[v]
            con.execute("BEGIN")
            try:
                for stmt in ddl:
                    con.execute(stmt)
                con.execute(f"PRAGMA user_version={v}")
            except Exception:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
        return _user_version(con)


def create(mind_id: str = "") -> dict:
    """Create a mind directory and migrate it to current. Returns its info."""
    mind_id = mind_id or new_id("mind")
    _dir(mind_id).mkdir(parents=True, exist_ok=True)
    _blobs_dir(mind_id).mkdir(parents=True, exist_ok=True)
    migrate(mind_id)
    with _LOCK, _Conn(mind_id) as con:
        con.executemany(
            "INSERT OR IGNORE INTO meta (key, value, updated) VALUES (?,?,?)",
            [("created", str(now()), now()),
             ("schema_version", str(SCHEMA_VERSION), now())])
    return {"mind_id": mind_id, "schema_version": SCHEMA_VERSION,
            "dir": str(_dir(mind_id))}


# ── blobs ────────────────────────────────────────────────────────────────────
def put_blob(mind_id: str, data: bytes, meta: dict | None = None) -> str:
    """Store bytes by content hash; the hash is the dedup. Returns the hash."""
    h = hashlib.sha256(data).hexdigest()
    dest = _blobs_dir(mind_id) / h[:2] / h
    with _LOCK:
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".tmp")
            tmp.write_bytes(data)
            # POSIX rename is atomic: a crash mid-write cannot leave a torn
            # blob under its published name.
            tmp.rename(dest)
        with _Conn(mind_id) as con:
            con.execute("INSERT OR IGNORE INTO blobs (hash, size, created, meta)"
                        " VALUES (?,?,?,?)",
                        (h, len(data), now(),
                         json.dumps(meta or {}, ensure_ascii=False)))
    return h


def get_blob(mind_id: str, h: str) -> bytes | None:
    p = _blobs_dir(mind_id) / str(h)[:2] / str(h)
    try:
        return p.read_bytes()
    except FileNotFoundError:
        return None


def verify_blobs(mind_id: str) -> dict:
    """Corruption report: rows whose file is missing or the wrong size.

    Corrupt/missing blob references are detected, never silently ignored
    (P1 acceptance). Nothing is deleted or repaired here.
    """
    missing, mismatch = [], []
    with _LOCK, _Conn(mind_id) as con:
        rows = con.execute("SELECT hash, size FROM blobs").fetchall()
    for row in rows:
        p = _blobs_dir(mind_id) / row["hash"][:2] / row["hash"]
        if not p.is_file():
            missing.append(row["hash"])
        elif p.stat().st_size != int(row["size"]):
            mismatch.append(row["hash"])
    return {"missing": missing, "size_mismatch": mismatch,
            "checked": len(rows)}


def check(mind_id: str) -> dict:
    """One integrity pass: quick_check, foreign keys, blob verification."""
    with _LOCK, _Conn(mind_id) as con:
        quick = con.execute("PRAGMA quick_check").fetchone()[0]
        fks = [dict(r) for r in con.execute("PRAGMA foreign_key_check").fetchall()]
    return {"quick_check": str(quick), "foreign_key_violations": fks,
            **verify_blobs(mind_id)}


# ── idempotent event ingestion (H-005 groundwork) ───────────────────────────
def record_event(mind_id: str, *, ext_id: str, ts: float | None = None,
                 role: str = "", kind: str = "turn", text: str = "",
                 blob_hash: str | None = None, tokens: int = 0) -> dict:
    """Append one raw event by its stable id. Re-running is a no-op.

    `ext_id` (request id + step id + tool-call id, or equivalent) is unique per
    mind by the constraint, so a retry after a crash inserts nothing: crash at
    any point during ingestion then replay is lossless and duplicate-free
    (P1 acceptance). Events are the epistemic ground truth the rest cites.
    """
    if not ext_id:
        return {"ok": False, "error": "ext_id required"}
    ts = ts if ts is not None else now()
    with _LOCK, _Conn(mind_id) as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO events (ext_id, ts, role, kind, text,"
            " blob_hash, tokens) VALUES (?,?,?,?,?,?,?)",
            (str(ext_id), float(ts), str(role), str(kind), str(text),
             blob_hash, int(tokens)))
        inserted = cur.rowcount > 0
        row = con.execute(
            "SELECT event_id, ext_id, ts, role, kind, text, blob_hash, tokens"
            " FROM events WHERE ext_id=?", (str(ext_id),)).fetchone()
    return {"ok": True, "inserted": inserted, **dict(row)}


def event_count(mind_id: str) -> int:
    with _Conn(mind_id) as con:
        return int(con.execute("SELECT count(*) FROM events").fetchone()[0])


def get_event_by_ext(mind_id: str, ext_id: str) -> dict | None:
    with _Conn(mind_id) as con:
        row = con.execute(
            "SELECT event_id, ext_id, ts, role, kind, text, blob_hash, tokens"
            " FROM events WHERE ext_id=?", (str(ext_id),)).fetchone()
    return dict(row) if row else None


def record_rows(mind_id: str, *, prefix: str, rows, start_index: int = 0,
                kind: str = "turn") -> dict:
    """Ingest wire rows under stable per-row ids ``<prefix>/<start+i>``.

    The caller owns the prefix (session id + turn id is the house scheme);
    the index makes each row's identity a pure function of where it sat in the
    request, so replaying the same turn writes the same ids and the UNIQUE
    constraint folds it. Tool-call rows keep their wire `tool_calls` shape as
    the digest line (``_call_digest`` semantics, session_memory-compatible).
    """
    added = 0
    for i, row in enumerate(rows or []):
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "")
        text = str(row.get("content") or "").strip()
        if not text and row.get("tool_calls"):
            # a tool-call step with no narration indexes by what it called,
            # the same convention session_memory._call_digest uses
            args = []
            for call in (row.get("tool_calls") or []):
                fn = (call or {}).get("function") or {}
                if fn.get("name"):
                    args.append(f"{fn.get('name')}({str(fn.get('arguments') or '')[:120]})")
            text = "[tool call] " + " | ".join(args)
        elif not text:
            continue
        res = record_event(mind_id, ext_id=f"{prefix}/{int(start_index) + i}",
                           role=role, kind=kind, text=text)
        if res.get("inserted"):
            added += 1
    return {"ok": True, "added": added, "count": len(rows or [])}


# ── typed pins: the exact-value rail (H-006) ────────────────────────────────
PIN_KINDS = ("fact", "constraint", "decision", "deadline", "value", "status")


def put_pin(mind_id: str, *, key: str, kind: str, value: str,
            evidence=None, source_event: str | None = None) -> dict:
    """Write one typed pin. Pins are immutable observations: the same key with
    different content is a NEW row, never a rewrite — compression may rewrite
    prose but must not destroy the exact value or its source (plan §4.3)."""
    if not key or kind not in PIN_KINDS:
        return {"ok": False, "error": f"key required and kind in {PIN_KINDS}"}
    value = str(value)
    if not value.strip():
        return {"ok": False, "error": "value required"}
    pid = new_id("pin")
    with _LOCK, _Conn(mind_id) as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO pins (pin_id, ts, key, kind, value,"
            " source_event, evidence) VALUES (?,?,?,?,?,?,?)",
            (pid, now(), str(key)[:64], kind, value[:2000],
             source_event,
             json.dumps(list(evidence or []), ensure_ascii=False)))
        if cur.rowcount == 0:
            # same key+value re-seeded (a replay): the observation folds —
            # immutability means a DIFFERENT value would be a new row
            existing = con.execute("SELECT pin_id FROM pins WHERE key=? AND"
                                   " value=?", (str(key)[:64],
                                                value[:2000])).fetchone()
            return {"ok": True, "pin_id": existing["pin_id"] if existing
                    else pid, "key": key, "kind": kind, "value": value,
                    "folded": True}
    return {"ok": True, "pin_id": pid, "key": key, "kind": kind, "value": value}


def get_pins(mind_id: str, key: str | None = None) -> list[dict]:
    """Current value per key (the newest row), in insertion order."""
    q = "SELECT pin_id, ts, key, kind, value, source_event, evidence FROM pins"
    if key:
        q += " WHERE key=?"
    # rowid order = insertion order; two writes can share a ts (rounded), and
    # "latest per key" is a fact about insertion, not about the clock
    q += " ORDER BY rowid"
    with _Conn(mind_id) as con:
        rows = [dict(r) for r in (con.execute(q, (key,)) if key
                                  else con.execute(q)).fetchall()]
    latest: dict = {}
    for r in rows:  # last write wins per key; history stays in the table
        latest[r["key"]] = r
    return list(latest.values())


# ── assertions: versioned claims with provenance (H-006) ────────────────────
def record_assertion(mind_id: str, *, subject_path: str, predicate: str,
                     object_value: str, origin: str = "unknown",
                     confidence: float = 1.0, evidence=None,
                     source_event: str | None = None, commit_id: str | None = None,
                     revision: int | None = None, proposed_by: str = "") -> dict:
    """One claim about the world. Immutable once written; corrections go
    through `supersede_assertion` so both rows survive with links."""
    aid = new_id("as")
    with _LOCK, _Conn(mind_id) as con:
        cur = con.execute(
            "INSERT INTO assertions (ts, subject_path, predicate, object_value,"
            " status, origin, confidence, source_event, commit_id, revision,"
            " proposed_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (now(), str(subject_path)[:200], str(predicate)[:120],
             str(object_value)[:2000], "active", str(origin), float(confidence),
             source_event, commit_id, revision, str(proposed_by)[:120]))
        aid_local = cur.lastrowid
        row = con.execute("SELECT assertion_id, ts, subject_path, predicate,"
                          " object_value, status, origin, confidence FROM"
                          " assertions WHERE assertion_id=?",
                          (aid_local,)).fetchone()
    return {"ok": True, "assertion": dict(row)}


def supersede_assertion(mind_id: str, assertion_id: int, *, subject_path: str,
                        predicate: str, object_value: str,
                        origin: str = "unknown", evidence=None,
                        commit_id: str | None = None,
                        revision: int | None = None) -> dict:
    """A correction: mark the old claim superseded (kept, never deleted) and
    write the new one with `supersedes_id` pointing back (plan §4.2)."""
    with _LOCK, _Conn(mind_id) as con:
        old = con.execute("SELECT assertion_id FROM assertions WHERE"
                          " assertion_id=?", (int(assertion_id),)).fetchone()
        if old is None:
            return {"ok": False, "error": "no such assertion"}
        con.execute("UPDATE assertions SET status='superseded', valid_to=?"
                    " WHERE assertion_id=?", (now(), int(assertion_id)))
        cur = con.execute(
            "INSERT INTO assertions (ts, subject_path, predicate, object_value,"
            " status, origin, confidence, source_event, supersedes_id,"
            " commit_id, revision) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (now(), str(subject_path)[:200], str(predicate)[:120],
             str(object_value)[:2000], "active", str(origin), 1.0, None,
             int(assertion_id), commit_id, revision))
        aid_local = cur.lastrowid
        row = con.execute("SELECT * FROM assertions WHERE assertion_id=?",
                          (aid_local,)).fetchone()
    return {"ok": True, "assertion": dict(row)}


def active_assertions(mind_id: str, subject_path: str | None = None) -> list[dict]:
    q = "SELECT assertion_id, ts, subject_path, predicate, object_value," \
        " status, origin, confidence, supersedes_id, commit_id, revision" \
        " FROM assertions WHERE status='active'"
    q += " AND subject_path=?" if subject_path else " ORDER BY ts, assertion_id"
    with _Conn(mind_id) as con:
        rows = con.execute(q, (subject_path,)).fetchall() if subject_path \
            else con.execute(q).fetchall()
    return [dict(r) for r in rows]


# ── ledger projection (H-007); writes belong to the commit pipeline (H-012) ─
def ledger_upsert(mind_id: str, *, path: str, value: str, evidence=None,
                  commit_id: str | None = None, at_revision: int | None = None,
                  status: str = "active") -> dict:
    """The current projection at `path`. This is a projection write only:
    history lives in assertions/commits, and the model can never call this —
    proposals go through the commit pipeline. `at_revision=None` stamps the
    current state revision (the parameter is not `revision` so the module
    helper of that name stays callable)."""
    at_rev = int(at_revision) if at_revision is not None else revision(mind_id)
    with _LOCK, _Conn(mind_id) as con:
        con.execute("INSERT INTO ledger (path, value, status, revision,"
                    " commit_id, updated, evidence) VALUES (?,?,?,?,?,?,?)"
                    " ON CONFLICT(path) DO UPDATE SET value=excluded.value,"
                    " status=excluded.status, revision=excluded.revision,"
                    " commit_id=excluded.commit_id, updated=excluded.updated,"
                    " evidence=excluded.evidence",
                    (str(path)[:200], str(value)[:2000], str(status),
                     at_rev, commit_id or "", now(),
                     json.dumps(list(evidence or []), ensure_ascii=False)))
        row = con.execute("SELECT path, value, status, revision, commit_id,"
                          " updated, evidence FROM ledger WHERE path=?",
                          (str(path)[:200],)).fetchone()
    return {"ok": True, **dict(row)}


def ledger_get(mind_id: str, path: str) -> dict | None:
    with _Conn(mind_id) as con:
        row = con.execute("SELECT path, value, status, revision, commit_id,"
                          " updated, evidence FROM ledger WHERE path=?",
                          (path,)).fetchone()
    return dict(row) if row else None


def ledger_all(mind_id: str) -> list[dict]:
    with _Conn(mind_id) as con:
        rows = con.execute("SELECT path, value, status, revision, commit_id,"
                           " updated, evidence FROM ledger ORDER BY path").fetchall()
    return [dict(r) for r in rows]


# ── tasks + scratch (H-007) ─────────────────────────────────────────────────
def task_add(mind_id: str, *, title: str, detail: str = "",
             parent_id: str | None = None, goal: str = "",
             deps=None, owner: str = "harness") -> dict:
    tid = new_id("task")
    ts = now()
    with _LOCK, _Conn(mind_id) as con:
        con.execute("INSERT INTO tasks (task_id, parent_id, title, detail,"
                    " status, owner, created, updated, deps, goal)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (tid, parent_id, str(title)[:200], str(detail)[:2000],
                     "open", owner, ts, ts,
                     json.dumps(list(deps or []), ensure_ascii=False),
                     str(goal)[:2000]))
    return {"ok": True, "task_id": tid, "status": "open"}


def task_set_status(mind_id: str, task_id: str, status: str) -> dict:
    if status not in ("open", "active", "blocked", "done", "dropped"):
        return {"ok": False, "error": f"status not in (open, active, blocked,"
                                      f" done, dropped): {status}"}
    with _LOCK, _Conn(mind_id) as con:
        cur = con.execute("UPDATE tasks SET status=?, updated=? WHERE task_id=?",
                          (status, now(), task_id))
        if cur.rowcount == 0:
            return {"ok": False, "error": f"no such task {task_id}"}
        row = con.execute("SELECT task_id, title, status, parent_id FROM tasks"
                          " WHERE task_id=?", (task_id,)).fetchone()
    return {"ok": True, **dict(row)}


def task_list(mind_id: str, *, open_only: bool = True) -> list[dict]:
    q = "SELECT task_id, parent_id, title, status, owner, created, updated," \
        " deps, goal FROM tasks"
    if open_only:
        q += " WHERE status IN ('open','active','blocked')"
    q += " ORDER BY created, task_id"
    with _Conn(mind_id) as con:
        rows = con.execute(q).fetchall()
    return [dict(r) for r in rows]


def scratch_set(mind_id: str, key: str, value: str, *,
                expires: float | None = None) -> dict:
    with _LOCK, _Conn(mind_id) as con:
        con.execute("INSERT INTO scratch (key, value, updated, expires)"
                    " VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET"
                    " value=excluded.value, updated=excluded.updated,"
                    " expires=excluded.expires",
                    (str(key)[:120], str(value)[:2000], now(), expires))
    return {"ok": True, "key": key}


def scratch_all(mind_id: str, *, drop_expired: bool = True) -> dict:
    """The bounded working frontier that must survive a restart."""
    out: dict = {}
    now_ts = now()
    with _LOCK, _Conn(mind_id) as con:
        rows = con.execute("SELECT key, value, updated, expires FROM scratch"
                           " ORDER BY key").fetchall()
        for r in rows:
            expired = r["expires"] is not None and float(r["expires"]) < now_ts
            if expired and drop_expired:
                # fetched first, mutated after: mutating while a cursor walks
                # its SELECT is undefined in SQLite
                con.execute("DELETE FROM scratch WHERE key=?", (r["key"],))
            else:
                out[r["key"]] = r["value"]
    return out


# ── tiered memory: L1/L2/L3 rows + deterministic hybrid search (H-009 seed) ─
_STOP = frozenset("""a an and are as at be been but by for from had has have how i if in
is it its me my no not of on or our so that the their them then there these this to us
was we were what when where which who will with would you your""".split())

MEMORY_TIERS = ("L1", "L2", "L3")


def memory_add(mind_id: str, *, tier: str, kind: str, text: str,
               salience: float = 1.0, source_event: str | None = None,
               metadata: dict | None = None) -> dict:
    """One L1/L2/L3 memory row. Tiers are levels of distillation, not quality
    ranks: L1 structured extracts, L2 gists, L3 doctrine-backed procedures.
    Text is immutable here too — a rewrite is a new row (compression may
    refine, never destroy; the source event stays attached)."""
    if tier not in MEMORY_TIERS:
        return {"ok": False, "error": f"tier in {MEMORY_TIERS}"}
    if not str(text).strip():
        return {"ok": False, "error": "text required"}
    item_id = new_id("mem")
    with _LOCK, _Conn(mind_id) as con:
        con.execute("INSERT INTO memory_items (item_id, ts, tier, kind, text,"
                    " salience, source_event, archived, metadata) VALUES"
                    "(?,?,?,?,?,?,?,0,?)",
                    (item_id, now(), tier, str(kind)[:30], str(text)[:6000],
                     float(salience), source_event,
                     json.dumps(metadata or {}, ensure_ascii=False)))
    return {"ok": True, "item_id": item_id, "tier": tier}


def memory_bulk(mind_id: str, rows: list[dict]) -> int:
    """Ingest many memory rows in ONE transaction (indexer/daemon use).

    Each row needs tier/kind/text at minimum. Idempotent per caller-supplied
    item_id (or a fresh id when absent), so an interrupted batch can be
    replayed wholesale without duplicating anything that landed.
    """
    if not rows:
        return 0
    with _LOCK, _Conn(mind_id) as con:
        cur = con.executemany(
            "INSERT OR IGNORE INTO memory_items (item_id, ts, tier, kind,"
            " text, salience, source_event, archived, metadata) VALUES"
            " (?,?,?,?,?,?,?,0,?)",
            [(str(r.get("item_id") or new_id("mem")), now(),
              str(r["tier"]), str(r.get("kind") or "fact"),
              str(r["text"])[:6000], float(r.get("salience") or 1.0),
              r.get("source_event"),
              json.dumps(r.get("metadata") or {}, ensure_ascii=False))
             for r in rows])
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def memory_get(mind_id: str, item_id: str) -> dict | None:
    """The reference resolution behind FOCUS: a stub's ref becomes its full
    record without loading everything else."""
    with _Conn(mind_id) as con:
        row = con.execute("SELECT item_id, ts, tier, kind, text, salience,"
                          " source_event, archived, metadata FROM memory_items"
                          " WHERE item_id=?", (item_id,)).fetchone()
    return dict(row) if row else None


def memory_count(mind_id: str, *, tier: str | None = None,
                 archived: bool = False) -> int:
    q = "SELECT count(*) FROM memory_items"
    cond, args = [], []
    if tier:
        cond.append("tier=?")
        args.append(tier)
    if not archived:
        cond.append("archived=0")
    if cond:
        q += " WHERE " + " AND ".join(cond)
    with _Conn(mind_id) as con:
        return int(con.execute(q, tuple(args)).fetchone()[0])


def memory_search(mind_id: str, query: str, *, limit: int = 8,
                  pool: int = 400) -> list[dict]:
    """Deterministic hybrid retrieval over memory_items.

    Bounded by construction: the SQL pool is `pool` rows (salience desc), and
    scoring is a fixed function of the rows themselves — term overlap, tier
    weight, then salience, then item_id — never the wall clock, never the call
    order. This is what lets the Desk Compiler promise byte-identical output
    for the same revision (compile_desk property 1).
    """
    q = str(query or "")
    terms = [t.lower() for t in re.findall(r"[A-Za-z0-9_]{2,}", q)
             if t.lower() not in _STOP]
    ql = q.lower()
    weight = {"L1": 1.2, "L2": 1.0, "L3": 0.9}  # hot tier wins ties
    with _Conn(mind_id) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT item_id, tier, kind, text, salience, source_event FROM"
            " memory_items WHERE archived=0"
            " ORDER BY salience DESC, rowid DESC LIMIT ?", (int(pool),)).fetchall()]
    scored = []
    for r in rows:
        tl = r["text"].lower()
        f = sum(1 for t in terms if t in tl)
        if ql and ql in tl:
            f += 2
        r = {**r, "score": round(f * weight.get(r["tier"], 1.0)
                                 + float(r["salience"]), 4),
             "matched": f}
        scored.append(r)
    scored.sort(key=lambda r: (-r["score"], r["item_id"]))
    return scored[:max(0, int(limit))]


# ── lifecycle ───────────────────────────────────────────────────────────────
def drop(mind_id: str) -> bool:
    """Remove a mind and its blobs/backups entirely (its owner is gone)."""
    import shutil
    d = _dir(mind_id)
    existed = d.exists()
    if existed:
        shutil.rmtree(d, ignore_errors=True)
    return existed


# ── commits: the revision source (H-007/H-012 groundwork, contract R-4) ─────
def revision(mind_id: str) -> int:
    """The current state revision = highest committed seq. Monotonic."""
    with _Conn(mind_id) as con:
        n = con.execute("SELECT COALESCE(MAX(seq),0) FROM commits").fetchone()[0]
    return int(n or 0)


def commit_delta(mind_id: str, *, commit_id: str, delta: dict,
                 base_revision: int, verdict: str = "accepted",
                 proposed_by: str = "") -> dict:
    """Record one committed delta; `revision` = its seq.

    Durable and replayable: the ledger projection is applied by the caller
    (H-012's pipeline), this row is the record every state is reconstructed
    from (P4 acceptance). A stale `base_revision` is the caller's conflict to
    resolve; the recorder files the truth either way.
    """
    with _LOCK, _Conn(mind_id) as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO commits (commit_id, ts, delta, verdict,"
            " proposed_by, base_revision, revision) VALUES (?,?,?,?,?,?,0)",
            (commit_id, now(), json.dumps(delta, ensure_ascii=False),
             str(verdict), str(proposed_by), int(base_revision)))
        row = con.execute("SELECT seq, revision FROM commits WHERE commit_id=?",
                          (commit_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "duplicate or insert failed"}
        seq = int(row["seq"])
        if row["revision"] != seq:  # stamp once; a re-record must not renumber
            con.execute("UPDATE commits SET revision=? WHERE commit_id=? AND "
                        "revision=0", (seq, commit_id))
    return {"ok": True, "inserted": cur.rowcount > 0, "revision": seq}


def record_rejection(mind_id: str, *, reject_id: str, reason: str,
                     detail: str = "", delta: dict | None = None,
                     base_revision: int | None = None,
                     proposed_by: str = "") -> dict:
    """File a rejected/stale/unverifiable proposal with its closed-set reason
    (contract §4/§5). Rejections are first-class durable facts: the next desk
    carries them as VERDICT lines so the model can correct its course."""
    if not reject_id:
        return {"ok": False, "error": "reject_id required"}
    if not reason:
        return {"ok": False, "error": "reason required"}
    with _LOCK, _Conn(mind_id) as con:
        con.execute("INSERT OR IGNORE INTO rejected_deltas (reject_id, ts,"
                    " delta, reason, detail, base_revision, proposed_by)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (str(reject_id), now(),
                     json.dumps(delta or {}, ensure_ascii=False), str(reason),
                     str(detail)[:500],
                     int(base_revision) if base_revision is not None else None,
                     str(proposed_by)[:120]))
        row = con.execute("SELECT reject_id, ts, reason FROM rejected_deltas"
                          " WHERE reject_id=?", (str(reject_id),)).fetchone()
    return {"ok": True, **dict(row)} if row else {"ok": False,
                                                  "error": "insert failed"}


# The closed rejection-reason set (frozen contract §4). Anything the pipeline
# rejects carries exactly one of these.
REJECT_REASONS = ("stale_revision", "invalid_op", "unknown_ref",
                  "duplicate_key", "too_large")


def _delta_key_ok(key: str) -> bool:
    import re as _re
    return bool(_re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", key))


def apply_commit(mind_id: str, *, commit_id: str, delta: dict,
                 base_revision: int, proposed_by: str = "") -> dict:
    """Validate a validated-shaped DELTA and apply it in ONE transaction.

    This is the store-level half of the commit pipeline (H-012): deterministic
    checks first (base_revision vs current revision, op shapes, key grammar,
    duplicate keys, bounds — the parser has already run; the store never trusts
    the parser), then the accepted ops apply atomically across `commits`,
    `memory_items`, `pins` and `scratch`, and the commit row carries the new
    `revision` (= its seq). Any failure means NOTHING lands: a rejection record
    with a closed-set reason is written instead, which the next desk surfaces
    as a VERDICT line (contract §4).

    Concurrency rule (P4 acceptance: "simultaneous workers cannot silently
    overwrite each other's updates"): `base_revision` must equal the CURRENT
    revision at commit time, not at propose time — a stale base is rejected as
    `stale_revision`, never silently applied or rebased-over.
    """
    if not commit_id or not isinstance(delta, dict):
        return _reject(mind_id, commit_id, "invalid_op", "missing commit_id/delta",
                       delta, base_revision, proposed_by)
    with _LOCK:
        # validate against the CURRENT state under the write lock
        current = revision(mind_id)
        if int(base_revision) != current:
            return _reject(mind_id, commit_id, "stale_revision",
                           f"base {base_revision} != current {current}",
                           delta, base_revision, proposed_by)
        ops = delta.get("ops") or []
        if not isinstance(ops, list) or not ops:
            return _reject(mind_id, commit_id, "invalid_op", "no ops in delta",
                           delta, base_revision, proposed_by)
        seen: set = set()
        for op in ops:
            kind = op.get("op")
            key = op.get("key")
            if kind not in ("save", "pin", "drop_scratch") or not isinstance(key, str) \
                    or not _delta_key_ok(key):
                return _reject(mind_id, commit_id, "invalid_op",
                               f"op `{str(kind)[:30]}`/key `{str(key)[:40]}`",
                               delta, base_revision, proposed_by)
            if key in seen:
                return _reject(mind_id, commit_id, "duplicate_key",
                               f"key `{key}` twice in ops",
                               delta, base_revision, proposed_by)
            seen.add(key)
            if kind == "save":
                tier = op.get("tier")
                body = op.get("body")
                if tier not in ("L1", "L2", "L3"):
                    return _reject(mind_id, commit_id, "invalid_op",
                                   f"tier {tier}", delta, base_revision,
                                   proposed_by)
                if not isinstance(body, str) or not (1 <= len(body) <= 2000):
                    return _reject(mind_id, commit_id, "too_large",
                                   "save body must be 1..2000 chars",
                                   delta, base_revision, proposed_by)
            elif kind == "pin":
                if op.get("kind") not in PIN_KINDS:
                    return _reject(mind_id, commit_id, "invalid_op",
                                   f"pin kind {op.get('kind')}",
                                   delta, base_revision, proposed_by)
                value = op.get("value")
                if not isinstance(value, str) or not value.strip() or len(value) > 200:
                    return _reject(mind_id, commit_id, "too_large",
                                   "pin value must be non-empty ≤ 200",
                                   delta, base_revision, proposed_by)
            else:  # drop_scratch: the key need not exist (idempotent drop)

                pass

        # ── evidence resolution (P4 step 3): hallucinated refs never commit ─
        # ev:<x> resolves against an EVENT whose stable id is x or whose id's
        # last path segment is x (ingestion ids are `sid/turn/idx`, but the
        # contract's ev: grammar is slash-free); mem:<id> and pin:<key>
        # resolve against their rows. A non-empty evidence list with any
        # unresolvable ref is a rejection: model-cited proof must EXIST.
        evidence = delta.get("evidence") or []
        if evidence:
            with _Conn(mind_id) as con:
                for ref in evidence:
                    if _evidence_unresolved(con, str(ref)):
                        return _reject(mind_id, commit_id, "unknown_ref",
                                       f"evidence `{str(ref)[:60]}` resolves "
                                       f"to nothing", delta, base_revision,
                                       proposed_by)
        # ── apply, one transaction ───────────────────────────────────────
        ts = now()
        with _Conn(mind_id) as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO commits (commit_id, ts, delta, verdict,"
                " proposed_by, base_revision, revision) VALUES (?,?,?,?,?,?,0)",
                (commit_id, ts, json.dumps(delta, ensure_ascii=False),
                 "accepted", str(proposed_by)[:120], int(base_revision)))
            if cur.rowcount == 0:
                return _reject(mind_id, commit_id, "duplicate_key",
                               f"commit_id {commit_id} already committed",
                               delta, base_revision, proposed_by)
            seq = int(con.execute("SELECT seq FROM commits WHERE commit_id=?",
                                  (commit_id,)).fetchone()[0])
            con.execute("UPDATE commits SET revision=? WHERE commit_id=?",
                        (seq, commit_id))
            for op in ops:
                key = op["key"]
                if op["op"] == "save":
                    con.execute(
                        "INSERT INTO memory_items (item_id, ts, tier, kind,"
                        " text, salience, source_event, metadata)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (new_id("mem"), ts, op["tier"], "saved",
                         str(op["body"])[:2000], 1.5,
                         f"delta:{commit_id}",
                         json.dumps({"key": key, "by": proposed_by},
                                    ensure_ascii=False)))
                    con.execute(
                        "INSERT INTO ledger (path, value, status, revision,"
                        " commit_id, updated, evidence) VALUES (?,?,?,?,?,?,?)"
                        " ON CONFLICT(path) DO UPDATE SET value=excluded.value,"
                        " status='active', revision=excluded.revision,"
                        " commit_id=excluded.commit_id, updated=excluded.updated,"
                        " evidence=excluded.evidence",
                        (f"save.{key}", str(op["body"])[:2000], "active", seq,
                         commit_id, ts,
                         json.dumps(delta.get("evidence") or [],
                                    ensure_ascii=False)))
                elif op["op"] == "pin":
                    con.execute(
                        "INSERT OR IGNORE INTO pins (pin_id, ts, key, kind,"
                        " value, source_event, evidence) VALUES (?,?,?,?,?,?,?)",
                        (new_id("pin"), ts, key, op["kind"],
                         str(op["value"])[:200], f"delta:{commit_id}",
                         json.dumps(delta.get("evidence") or [],
                                    ensure_ascii=False)))
                else:
                    con.execute("DELETE FROM scratch WHERE key=?", (key,))
        return {"ok": True, "verdict": "accepted", "revision": seq,
                "commit_id": commit_id}


def _evidence_unresolved(con, ref: str) -> bool:
    """True when an evidence ref points at nothing the store holds."""
    if not ref:
        return True
    if ref.startswith("ev:"):
        x = ref[3:]
        row = con.execute("SELECT 1 FROM events WHERE ext_id=?", (x,)).fetchone()
        if row:
            return False
        # the ref may name the trailing id of a sid/turn/idx chain
        row = con.execute("SELECT 1 FROM events WHERE ext_id LIKE '%' || ?",
                          (x,)).fetchone()
        return not bool(row)
    if ref.startswith("mem:"):
        return not bool(con.execute(
            "SELECT 1 FROM memory_items WHERE item_id=?",
            (ref[4:],)).fetchone())
    if ref.startswith("pin:"):
        return not bool(con.execute(
            "SELECT 1 FROM pins WHERE key=?", (ref[4:],)).fetchone())
    return True


def _reject(mind_id: str, commit_id: str, reason: str, detail: str,
            delta, base_revision, proposed_by) -> dict:
    """One rejection: durable, inspectable, closed-set reason. Never raises."""
    rid = commit_id if commit_id else new_id("reject")
    try:
        with _Conn(mind_id) as con:
            con.execute(
                "INSERT OR REPLACE INTO rejected_deltas (reject_id, ts, delta,"
                " reason, detail, base_revision, proposed_by)"
                " VALUES (?,?,?,?,?,?,?)",
                (str(rid)[:128], now(),
                 json.dumps(delta or {}, ensure_ascii=False),
                 str(reason), str(detail)[:500],
                 int(base_revision) if base_revision is not None else None,
                 str(proposed_by)[:120]))
    except Exception:  # noqa: BLE001 - rejection must never break a turn
        return {"ok": False, "verdict": "rejected", "reason": reason,
                "detail": detail, "reject_id": rid}
    return {"ok": False, "verdict": "rejected", "reason": reason,
            "detail": detail, "reject_id": rid}


def recent_commit_verdicts(mind_id: str, limit: int = 5) -> list[dict]:
    """The latest commits/rejections, newest first (contract §4 feedback).

    The desk's LEDGER section carries these as `DELTA D-<n> VERDICT …` lines,
    so the model reconciles its own proposals instead of assuming acceptance.
    Rejected rows come with the closed-set reason, always inspectable.
    """
    out = []
    with _Conn(mind_id) as con:
        for r in con.execute("SELECT seq, commit_id, verdict, proposed_by,"
                             " base_revision, revision FROM commits"
                             " ORDER BY seq DESC LIMIT ?", (int(limit),)):
            out.append({"seq": int(r["seq"]), "commit_id": r["commit_id"],
                        "verdict": r["verdict"], "kind": "commit",
                        "revision": int(r["revision"])})
        for r in con.execute("SELECT ts, reject_id, reason, detail FROM"
                             " rejected_deltas ORDER BY ts DESC LIMIT ?",
                             (int(limit),)):
            out.append({"reject_id": r["reject_id"], "kind": "rejection",
                        "reason": r["reason"], "detail": r["detail"],
                        "ts": float(r["ts"])})
    return out


def meta_get(mind_id: str, key: str) -> str | None:
    with _Conn(mind_id) as con:
        row = con.execute("SELECT value FROM meta WHERE key=?",
                          (key,)).fetchone()
    return row["value"] if row else None


def meta_set(mind_id: str, key: str, value: str) -> None:
    with _LOCK, _Conn(mind_id) as con:
        con.execute("INSERT INTO meta (key, value, updated) VALUES (?,?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                    " updated=excluded.updated",
                    (str(key)[:160], str(value)[:4000], now()))


def snapshot(mind_id: str, dest_dir: str | None = None) -> dict:
    """Snapshot via SQLite's backup API into backups/ (or `dest_dir`).

    Page-by-page copy: the live DB is never touched mid-backup, and a reader
    never sees a torn snapshot. Restore = copy the file over `mind.db` while
    the process is down, or open it read-only for a fork.
    """
    dest = Path(dest_dir) if dest_dir else (_dir(mind_id) / "backups")
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / f"{mind_id}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.db"
    # _Conn.__enter__ returns the raw connection; backup() is on that object.
    with _LOCK, _Conn(mind_id) as src:
        dst = sqlite3.connect(str(out))
        try:
            src.backup(dst)
        finally:
            dst.close()
    return {"ok": True, "snapshot": str(out)}


def fork(mind_id: str, *, title: str = "") -> dict:
    """Fork = snapshot copied into a NEW mind directory; lineage recorded in
    the child's `branches`. The parent file is never written (P1 acceptance).
    """
    child = create()["mind_id"]
    snap = snapshot(mind_id, dest_dir=str(_dir(child) / "tmp"))
    src = sqlite3.connect(snap["snapshot"])
    dst = sqlite3.connect(str(_db_path(child)))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
        Path(snap["snapshot"]).unlink(missing_ok=True)
    # The DB copy carries the blob ROWS; the payload files must follow too.
    # Blob files are content-addressed and immutable, so a straight copy is
    # exactly correct and re-verifiable by the child's verify_blobs().
    if _blobs_dir(mind_id).is_dir():
        shutil.copytree(_blobs_dir(mind_id), _blobs_dir(child),
                        dirs_exist_ok=True)
    with _LOCK, _Conn(child) as con:
        con.execute("INSERT INTO branches (branch_id, ts, forked_from_mind,"
                    " forked_from_commit, title) VALUES (?,?,?,?,?)",
                    (new_id("br"), now(), mind_id, None, title))
    return {"ok": True, "child": child, "parent": mind_id}
