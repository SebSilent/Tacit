"""Session-episodic memory: make a 16k-context model behave as if it remembers
the whole session.

This is the "RAM/SSD" tier behind the 16k "VRAM" working window. The model is
treated as fresh every turn; the real conversation lives here, in a per-session
SQLite store, and only the most relevant slice is paged back into the prompt.

It deliberately REUSES the house patterns rather than inventing a parallel
system:
  - one SQLite file under ``~/.tacit`` (like ``memory_store``), WAL + a process
    lock so it is crash-safe and resumable;
  - FTS5 when the build has it, LIKE fallback otherwise (``memory_store``);
  - token accounting through ``tokens.estimate_tokens`` (never a token furnace);
  - the raw transcript is already persisted by ``store`` and folded rows kept by
    ``archive``; this module does not duplicate them - it indexes and distils
    them into queryable facts, entities, task state and a summary hierarchy.

Nothing here calls the model. Fact/entity extraction is deterministic from the
text the loop already holds, exactly the ``context_capsule`` rule ("built
deterministically from evidence the loop already holds, never by asking a small
model to summarize itself"). A small model summarising itself is unreliable;
these are the durable, addressable records a turn leaves behind.

Tiers (most -> least volatile, all keyed by session):
  task_state   structured current-goal/decision slots (always injected first)
  summaries    hierarchical: chunk digests + a rolling session summary
  facts        extracted atomic facts/decisions/corrections, salience-scored
  events       raw turns, appended, the ground truth retrieval falls back to
  entities     names/items linked to the facts that mention them
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time

from . import config, tokens

# ── enablement ──────────────────────────────────────────────────────────────
# Opt-in and off by default, so turning this subsystem on never changes the
# behaviour of a session that has not asked for it. The Bonsai profile flips it.
_PREF = "sessionMemory"

# Token budget for the injected memory slice. Small on purpose: the current
# request must never be crowded out. The capsule reserves the rest.
DEFAULT_INJECT_BUDGET = 900
HARD_INJECT_CEILING = 4000

# Marker phrases that, seen in a user turn, are worth remembering verbatim as a
# decision/correction/preference. Model-free: the loop already has the text.
_DECISION_MARK = re.compile(
    r"\b(decid\w*|we (?:will|'ll)|going with|chose|settled on|final(?:ly)?|use\b.*instead)\b",
    re.I)
_CORRECTION_MARK = re.compile(
    r"\b(no,|not that|instead|wrong|don'?t|stop|actually|correction|revert)\b", re.I)
_PREFERENCE_MARK = re.compile(
    r"\b(always|never|prefer|from now on|i like|i want|keep\b.*\bdo not|should)\b", re.I)
_ENTITY = re.compile(
    r"(?<![\w/])("
    r"[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+"                 # CamelCase: AuthService, PaymentService
    r"|[A-Z][A-Za-z0-9_]{2,}(?:[./_-][A-Za-z0-9_]+)+"    # dotted/pathed: config.json, a.b.c
    r"|[A-Z][a-z]{2,}(?: [A-Z][a-z]{2,}){0,3}"           # Title Case words: Postgres, Payment Service
    r")(?![\w])")
_NUM = re.compile(r"\b\d[\d.,]*\b")

# Stopwords: without them a query like "what did we choose for the store" matches
# every filler turn on "the/for/did", so relevance collapses to recency.
_STOP = frozenset("""a an and are as at be been but by for from had has have how i if in
is it its me my no not of on or our so that the their them then there these this to us
was we were what when where which who will with would you your not""".split())

_LOCK = threading.RLock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  session TEXT NOT NULL, seq INTEGER NOT NULL, ts REAL NOT NULL,
  role TEXT NOT NULL, text TEXT NOT NULL, tokens INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (session, seq));
CREATE TABLE IF NOT EXISTS facts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, ts REAL NOT NULL,
  text TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'fact', salience REAL NOT NULL DEFAULT 1.0,
  source_seq INTEGER NOT NULL DEFAULT 0, supersedes INTEGER NOT NULL DEFAULT 0,
  hits INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS entities (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, name TEXT NOT NULL,
  UNIQUE (session, name));
CREATE TABLE IF NOT EXISTS links (
  entity_id INTEGER NOT NULL, fact_id INTEGER NOT NULL, PRIMARY KEY (entity_id, fact_id));
CREATE TABLE IF NOT EXISTS summaries (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, ts REAL NOT NULL,
  level TEXT NOT NULL, scope TEXT NOT NULL DEFAULT '', text TEXT NOT NULL,
  tokens INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS task_state (
  session TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, ts REAL NOT NULL,
  PRIMARY KEY (session, key));
CREATE TABLE IF NOT EXISTS retrieval_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, ts REAL NOT NULL,
  query TEXT NOT NULL, tiers TEXT NOT NULL, tokens INTEGER NOT NULL,
  used_facts INTEGER NOT NULL DEFAULT 0, used_events INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS meta (
  session TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, ts REAL NOT NULL,
  PRIMARY KEY (session, key));
"""

# Maintenance runs automatically, but cheaply: only once this many new events
# have accumulated since the last pass, so a long session pays for forgetting in
# bounded batches, never on every turn. `maintain(force=True)` overrides it.
MAINTAIN_EVERY_EVENTS = 24


def enabled() -> bool:
    return bool(config.prefs().get(_PREF))


def set_enabled(on: bool) -> None:
    config.save_prefs({_PREF: bool(on)})


def inject_budget() -> int:
    raw = config.prefs().get("sessionMemoryBudget", DEFAULT_INJECT_BUDGET)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = DEFAULT_INJECT_BUDGET
    return max(0, min(n, HARD_INJECT_CEILING))


def _now() -> float:
    return round(time.time(), 3)


class _Conn:
    """Open, apply schema, commit-or-rollback, always close (memory_store's rule:
    ``with sqlite3.connect`` leaks handles and locks the file on Windows)."""

    def __init__(self):
        config.HOME.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(config.HOME / "session_memory.db"), timeout=5.0)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(_SCHEMA)
        try:
            self.con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5("
                             "text, content=facts, content_rowid=id)")
        except Exception:  # noqa: BLE001 - no FTS5: retrieval degrades to LIKE
            pass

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


def _connect() -> _Conn:
    return _Conn()


def _has_fts(con) -> bool:
    try:
        return con.execute("SELECT 1 FROM sqlite_master WHERE name='facts_fts'").fetchone() is not None
    except Exception:  # noqa: BLE001
        return False


def _fts(q: str) -> str:
    terms = [t for t in re.sub(r"[^0-9A-Za-z\s]", " ", str(q)).split()
             if t and t.lower() not in _STOP]
    return " OR ".join(f'"{t}"' for t in terms) or '""'


# ── write path: append a turn's rows ─────────────────────────────────────────
def _call_digest(msg: dict) -> str:
    """One addressable line naming the calls a stored assistant row made.

    An assistant step is `{"role": "assistant", "tool_calls": [...]}` with an
    empty narration; stored verbatim that row vanishes from the raw-event tier
    (empty text), so the actions themselves become unrecallable. Both wire
    shape (`function.name/arguments`) and record shape (`name/args`) are read,
    so live turns and persisted transcripts index the same way.
    """
    parts = []
    for call in (msg.get("tool_calls") or []):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        name = str(fn.get("name") or call.get("name") or "").strip()
        if not name:
            continue
        raw = fn.get("arguments") if fn.get("arguments") is not None \
            else call.get("args")
        try:
            s = json.dumps(raw, ensure_ascii=False) if not isinstance(raw, str) \
                else raw
        except (TypeError, ValueError):
            s = str(raw)
        parts.append(f"{name}({str(s or '').strip()[:120]})")
    return " | ".join(parts)


def record(session: str, rows, *, project: str = "") -> dict:
    """Persist newly-seen transcript rows as episodic events and distil them.

    ``rows`` are message dicts (role/content). Idempotent per (session, seq): a
    row already stored at that seq is skipped, so re-running a turn after a
    crash neither loses nor duplicates memory. Extraction is model-free:
    decisions/corrections/preferences become facts; entities are linked; a
    rolling summary is refreshed when enough has accumulated.
    """
    if not session or not rows:
        return {"ok": True, "events": 0, "facts": 0}
    added_events = added_facts = 0
    with _LOCK, _connect() as con:
        seq = int(con.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE session=?",
                              (session,)).fetchone()[0] or 0)
        for m in rows:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "")
            text = str(m.get("content") or "").strip()
            if role == "system":
                continue
            digest = _call_digest(m)
            if not text and digest:
                text = f"[tool call] {digest}"
            if not text:
                continue
            # Idempotent against an immediate re-record (a retry, a resumed
            # turn, or the capsule-init goal record followed by the first step):
            # if the very last stored event is this same role+text, skip it
            # instead of duplicating. A genuinely repeated later turn differs by
            # intervening events, so it is still recorded.
            last = con.execute("SELECT role,text FROM events WHERE session=? "
                               "ORDER BY seq DESC LIMIT 1", (session,)).fetchone()
            if last and last["role"] == role and last["text"] == text:
                continue
            seq += 1
            if con.execute("SELECT 1 FROM events WHERE session=? AND seq=?",
                           (session, seq)).fetchone():
                continue
            est = tokens.estimate_tokens(text)
            con.execute("INSERT INTO events (session,seq,ts,role,text,tokens) VALUES (?,?,?,?,?,?)",
                        (session, seq, _now(), role, text, est))
            added_events += 1
            for kind, sal in _extract(text, role):
                if _near_duplicate(con, session, text):
                    continue
                cur = con.execute(
                    "INSERT INTO facts (session,ts,text,kind,salience,source_seq) VALUES (?,?,?,?,?,?)",
                    (session, _now(), text[:600], kind, sal, seq))
                added_facts += 1
                fid = int(cur.lastrowid)
                if _has_fts(con):
                    con.execute("INSERT INTO facts_fts (rowid, text) VALUES (?,?)", (fid, text[:600]))
                for ent in set(_ENTITY.findall(text)):
                    con.execute("INSERT OR IGNORE INTO entities (session,name) VALUES (?,?)",
                                (session, ent[:120]))
                    eid = con.execute("SELECT id FROM entities WHERE session=? AND name=?",
                                      (session, ent[:120])).fetchone()[0]
                    con.execute("INSERT OR IGNORE INTO links (entity_id,fact_id) VALUES (?,?)",
                                (eid, fid))
        # a compact session summary every 12 events, so the hierarchy has a top
        _maybe_summarize(con, session)
        # Throttled forgetting, in the SAME transaction as the writes: once enough
        # new events have piled up since the last pass, merge repeats, decay
        # salience and flag contradictions atomically. Cheap per turn, bounded per
        # pass, and it can never leave the store half-compacted on a crash.
        maint = None
        last = _meta_get(con, session, "last_maintained_seq")
        since = con.execute("SELECT COUNT(*) FROM events WHERE session=? AND seq>?",
                            (session, int(last or 0))).fetchone()[0]
        if since >= MAINTAIN_EVERY_EVENTS:
            merged = _merge_duplicates(con, session)
            arch = _decay(con, session)
            contra = _flag_contradictions(con, session)
            _meta_set(con, session, "last_maintained_seq", str(int(seq)))
            _meta_set(con, session, "maintained_at", str(_now()))
            maint = {"merged": merged, "archived": arch, "contradictions": len(contra)}
    return {"ok": True, "events": added_events, "facts": added_facts, "last_seq": seq,
            "maintained": maint}


def _extract(text: str, role: str):
    """Deterministic (kind, salience) tags for a turn worth remembering."""
    out = []
    if role == "user":
        if _CORRECTION_MARK.search(text):
            out.append(("correction", 3.0))
        if _DECISION_MARK.search(text):
            out.append(("decision", 2.5))
        if _PREFERENCE_MARK.search(text):
            out.append(("preference", 2.0))
        if not out and (len(text) > 40 or _ENTITY.search(text)):
            # a short turn that names a proper entity is still a fact worth
            # keeping - "We use Postgres" must be recallable and contradictable
            # even though it is under the length floor.
            out.append(("fact", 1.0))
    return out


def _near_duplicate(con, session: str, text: str) -> bool:
    """Repeated facts get merged, not duplicated: a prior fact whose first 80
    normalised chars match is reinforced instead of re-added."""
    key = re.sub(r"\W+", " ", text.lower()).strip()[:80]
    if not key:
        return False
    row = con.execute("SELECT id FROM facts WHERE session=? AND archived=0 "
                      "AND lower(replace(replace(text,'  ',' '),'  ',' ')) LIKE ?",
                      (session, f"%{key[:40]}%")).fetchone()
    if row:
        con.execute("UPDATE facts SET salience = salience + 0.5, ts=? WHERE id=?",
                    (_now(), row[0]))
        return True
    return False


def _maybe_summarize(con, session: str) -> None:
    n = int(con.execute("SELECT COUNT(*) FROM events WHERE session=?", (session,)).fetchone()[0])
    have = int(con.execute("SELECT COUNT(*) FROM summaries WHERE session=? AND level='session'",
                           (session,)).fetchone()[0])
    if n and n // 12 > have:
        recent = con.execute("SELECT role,text FROM events WHERE session=? ORDER BY seq DESC LIMIT 12",
                             (session,)).fetchall()
        digest = " | ".join(f"{r['role']}: {r['text'][:120]}" for r in reversed(recent))
        est = tokens.estimate_tokens(digest)
        con.execute("INSERT INTO summaries (session,ts,level,scope,text,tokens) VALUES (?,?,?,?,?,?)",
                    (session, _now(), "session", f"through-{n}", digest, est))


# ── task state (structured, always injected) ────────────────────────────────
def set_task_state(session: str, key: str, value: str) -> dict:
    with _LOCK, _connect() as con:
        con.execute("INSERT INTO task_state (session,key,value,ts) VALUES (?,?,?,?) "
                    "ON CONFLICT(session,key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                    (session, str(key)[:80], str(value)[:1000], _now()))
    return {"ok": True}


def get_task_state(session: str) -> list[dict]:
    with _LOCK, _connect() as con:
        rows = con.execute("SELECT key,value,ts FROM task_state WHERE session=? ORDER BY ts DESC",
                           (session,)).fetchall()
    return [dict(r) for r in rows]


# ── explicit tools ──────────────────────────────────────────────────────────
def remember(session: str, fact: str, *, kind: str = "fact", salience: float = 1.5,
             project: str = "") -> dict:
    text = str(fact or "").strip()
    if not session or not text:
        return {"ok": False, "error": "session and fact are required"}
    with _LOCK, _connect() as con:
        cur = con.execute("INSERT INTO facts (session,ts,text,kind,salience) VALUES (?,?,?,?,?)",
                          (session, _now(), text[:800], kind, float(salience)))
        fid = int(cur.lastrowid)
        if _has_fts(con):
            con.execute("INSERT INTO facts_fts (rowid, text) VALUES (?,?)", (fid, text[:800]))
    return {"ok": True, "id": fid}


def link(session: str, entity: str, fact_id: int) -> dict:
    with _LOCK, _connect() as con:
        con.execute("INSERT OR IGNORE INTO entities (session,name) VALUES (?,?)",
                    (session, str(entity)[:120]))
        eid = con.execute("SELECT id FROM entities WHERE session=? AND name=?",
                          (session, str(entity)[:120])).fetchone()[0]
        con.execute("INSERT OR IGNORE INTO links (entity_id,fact_id) VALUES (?,?)",
                    (int(eid), int(fact_id)))
    return {"ok": True}


def summarize(session: str, scope: str = "recent") -> dict:
    """Refresh a summary tier from the raw events (deterministic digest)."""
    with _LOCK, _connect() as con:
        if scope == "recent":
            rows = con.execute("SELECT role,text FROM events WHERE session=? ORDER BY seq DESC LIMIT 12",
                               (session,)).fetchall()
        else:
            rows = con.execute("SELECT role,text FROM events WHERE session=? ORDER BY seq",
                               (session,)).fetchall()
        digest = " | ".join(f"{r['role']}: {r['text'][:120]}" for r in rows)
        est = tokens.estimate_tokens(digest)
        con.execute("INSERT INTO summaries (session,ts,level,scope,text,tokens) VALUES (?,?,?,?,?,?)",
                    (session, _now(), scope or "recent", scope or "recent", digest, est))
    return {"ok": True, "tokens": est, "chars": len(digest)}


# ── hybrid retrieval ─────────────────────────────────────────────────────────
def _score(recency, fts, entity, salience) -> float:
    # recency: newest first; fts: lexical match; entity: overlap with query;
    # salience: the fact's own weight. Weights chosen so a strongly-matched old
    # fact still beats a recent irrelevant one, but recency breaks ties.
    return (2.0 * fts) + (1.5 * entity) + (1.0 * salience) + (0.6 * recency)


def recall(session: str, query: str = "", *, limit_facts: int = 12, project: str = "") -> list[dict]:
    """Ranked memory for a query across ALL facts (not a recent window) plus a
    raw-event fallback.

    Scoring blends: FTS5 lexical match, entity overlap with the query, the
    fact's own salience, and recency. When facts are thin (a short turn that was
    never distilled into a fact, or a very early one), the raw events tier is
    scanned too - the transcript is the ground truth retrieval falls back to, so
    nothing the user actually said is unreachable just because it was small.
    """
    q = str(query or "").strip()
    terms = [t.lower() for t in re.findall(r"[A-Za-z0-9_]{3,}", q) if t.lower() not in _STOP]
    ql = q.lower()
    with _LOCK, _connect() as con:
        fts_ids = set()
        if q and _has_fts(con):
            try:
                for r in con.execute(
                        "SELECT rowid FROM facts_fts WHERE facts_fts MATCH ? LIMIT 120",
                        (_fts(q),)).fetchall():
                    fts_ids.add(int(r[0]))
            except Exception:  # noqa: BLE001
                fts_ids = set()
        # candidate facts: every FTS hit, plus a wide recent pool for ranking
        cand = {}
        if fts_ids:
            marks = ",".join("?" * len(fts_ids))
            for row in con.execute(
                    f"SELECT * FROM facts WHERE id IN ({marks}) AND session=? AND archived=0",
                    (*fts_ids, session)).fetchall():
                cand[("f", row["id"])] = dict(row)
        for row in con.execute(
                "SELECT * FROM facts WHERE session=? AND archived=0 ORDER BY ts DESC LIMIT 400",
                (session,)).fetchall():
            cand.setdefault(("f", row["id"]), dict(row))

        scored = []
        now = _now()
        for key, row in cand.items():
            tl = (row["text"] or "").lower()
            f = 3.0 if row["id"] in fts_ids else sum(1 for t in terms if t in tl)
            if ql and ql in tl:
                f = max(f, 2.0)
            ent = sum(1 for e in con.execute(
                "SELECT e.name FROM links l JOIN entities e ON e.id=l.entity_id WHERE l.fact_id=?",
                (row["id"],)).fetchall() if e["name"].lower() in ql)
            age_days = max(0.0, (now - float(row["ts"])) / 86400.0)
            rec = 1.0 / (1.0 + age_days)
            s = _score(rec, min(f, 3), min(ent, 3), float(row["salience"]))
            # relevance gate: a fact must actually match the query (term/FTS or an
            # entity overlap). Recency alone must not page in noise - the events
            # tier already carries the recent turns.
            if f > 0 or ent > 0:
                scored.append((s, row))

        # event fallback: short/early turns never became facts but are still memory
        if terms or ql:
            ev_rows = con.execute(
                "SELECT seq,ts,role,text FROM events WHERE session=? ORDER BY seq DESC LIMIT 600",
                (session,)).fetchall()
            for row in ev_rows:
                tl = (row["text"] or "").lower()
                f = sum(1 for t in terms if t in tl)
                if ql and ql in tl:
                    f = max(f, 2)
                if not f:
                    continue
                age_days = max(0.0, (now - float(row["ts"])) / 86400.0)
                rec = 1.0 / (1.0 + age_days)
                d = {"id": -int(row["seq"]), "text": row["text"], "kind": f"event:{row['role']}",
                     "salience": 1.0, "ts": float(row["ts"])}
                scored.append((_score(rec, min(f, 3), 0, 1.0), d))

        scored.sort(key=lambda p: -p[0])
        hits, seen = [], set()
        for _s, d in scored:
            sig = d["text"][:80].lower()
            if sig in seen:
                continue
            seen.add(sig)
            hits.append(d)
            if len(hits) >= limit_facts:
                break
        fact_ids = [h["id"] for h in hits if h["id"] > 0]
        if fact_ids:
            con.executemany("UPDATE facts SET hits=hits+1 WHERE id=?",
                            [(i,) for i in fact_ids])
    return hits


def recent_events(session: str, n: int = 6) -> list[dict]:
    with _LOCK, _connect() as con:
        rows = con.execute("SELECT seq,ts,role,text,tokens FROM events WHERE session=? "
                           "ORDER BY seq DESC LIMIT ?", (session, max(1, int(n)))).fetchall()
    return [dict(r) for r in reversed(rows)]


def build_context(session: str, query: str = "", *, budget: int | None = None) -> str:
    """The memory slice to inject, budgeted so it never crowds the request.

    Order of right-to-be-here: task state, then the highest-ranked facts, then
    the top summary, then the most recent events as a floor. Each tier is added
    only while it fits; the block is measured as it grows (memory_store's rule),
    so the header cannot silently overflow.
    """
    if not session:
        return ""
    cap = inject_budget() if budget is None else int(budget)
    if cap <= 0:
        return ""
    parts: list[str] = []
    used = 0
    tiers_used = []

    def try_add(label: str, body: str, tier: str):
        nonlocal used
        if not body:
            return
        block = f"{label}\n{body}"
        cost = tokens.estimate_tokens("\n".join(parts + [block]))
        if cost <= cap:
            parts.append(block)
            tiers_used.append(tier)
            used = cost

    ts = get_task_state(session)
    if ts:
        try_add("SESSION TASK STATE:",
                "\n".join(f"- {r['key']}: {r['value']}" for r in ts[:8]), "task_state")
    facts = recall(session, query, limit_facts=10)
    if facts:
        try_add("RECALLED FACTS (from earlier in this session):",
                "\n".join(f"- [{f['kind']}] {f['text']}" for f in facts), "facts")
    with _LOCK, _connect() as con:
        srow = con.execute("SELECT text FROM summaries WHERE session=? ORDER BY ts DESC LIMIT 1",
                           (session,)).fetchone()
    if srow:
        try_add("SESSION SUMMARY:", srow["text"], "summary")
    evs = recent_events(session, 4)
    if evs:
        try_add("MOST RECENT TURNS:",
                "\n".join(f"- {e['role']}: {e['text'][:200]}" for e in evs), "events")
    if not parts:
        return ""
    text = "SESSION MEMORY (persistent; the model sees a fresh window each turn):\n" + "\n\n".join(parts)
    _log_retrieval(session, query, tiers_used, tokens.estimate_tokens(text),
                   facts=len(facts), events=len(evs))
    return text


# ── forgetting ──────────────────────────────────────────────────────────────
# All four steps take an open connection so a maintenance pass is ONE atomic
# transaction: it either fully applies or fully rolls back, and it never leaves
# the store half-compacted if the process dies mid-pass. They are called from
# maintain(), never left as separate public entry points that could run alone.

def _merge_duplicates(con, session: str) -> int:
    """Repeated facts merge: same normalised text -> keep the strongest, bump its
    salience by the number of repeats, archive the rest, and repoint their entity
    links so nothing is orphaned. Returns how many were folded away."""
    groups = {}
    for r in con.execute(
            "SELECT id,text,salience,hits,ts FROM facts WHERE session=? AND archived=0",
            (session,)).fetchall():
        key = re.sub(r"\W+", " ", (r["text"] or "").lower()).strip()[:80]
        if key:
            groups.setdefault(key, []).append(dict(r))
    merged = 0
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda x: (x["salience"] + 0.1 * x["hits"], x["ts"]), reverse=True)
        keep, dups = rows[0], rows[1:]
        con.execute("UPDATE facts SET salience=?, hits=? WHERE id=?",
                    (round(float(keep["salience"]) + 0.5 * len(dups), 3),
                     int(keep["hits"]) + sum(int(d["hits"]) for d in dups), keep["id"]))
        for d in dups:
            for lk in con.execute("SELECT entity_id FROM links WHERE fact_id=?",
                                  (d["id"],)).fetchall():
                con.execute("INSERT OR IGNORE INTO links (entity_id,fact_id) VALUES (?,?)",
                            (lk["entity_id"], keep["id"]))
            con.execute("UPDATE facts SET archived=1 WHERE id=?", (d["id"],))
            merged += 1
    return merged


def _decay(con, session: str, *, floor: float = 0.2) -> int:
    """Salience decays with age (un-hit facts faster); those that fall to the
    floor, were never retrieved, and are older than a week get archived. Returns
    how many were archived."""
    now = _now()
    archived = 0
    for r in con.execute("SELECT id,ts,salience,hits FROM facts WHERE session=? AND archived=0",
                         (session,)).fetchall():
        age_days = max(0.0, (now - float(r["ts"])) / 86400.0)
        new = max(floor, float(r["salience"]) * (0.9 ** min(age_days, 30)))
        if new <= floor and int(r["hits"]) == 0 and age_days > 7:
            con.execute("UPDATE facts SET archived=1 WHERE id=?", (r["id"],))
            archived += 1
        else:
            con.execute("UPDATE facts SET salience=? WHERE id=?", (round(new, 3), r["id"]))
    return archived


def _flag_contradictions(con, session: str) -> list:
    """Same entity, two facts where the newer negates the older: mark the older as
    superseded (kept, not deleted) so retrieval can show the conflict. Returns the
    flagged pairs."""
    found = []
    for e in con.execute("SELECT id,name FROM entities WHERE session=?", (session,)).fetchall():
        rows = con.execute(
            "SELECT f.* FROM facts f JOIN links l ON l.fact_id=f.id "
            "WHERE l.entity_id=? AND f.archived=0 ORDER BY f.ts, f.id", (e["id"],)).fetchall()
        for older, newer in zip(rows, rows[1:]):
            if _negates(older["text"], newer["text"]):
                con.execute("UPDATE facts SET supersedes=? WHERE id=?", (older["id"], newer["id"]))
                found.append({"entity": e["name"], "superseded": older["id"], "by": newer["id"]})
    return found


def maintain(session: str, *, force: bool = False) -> dict:
    """One forgetting pass: merge repeats, decay salience, flag contradictions.

    Automatic and safe. It is throttled - a normal `record()` only triggers it
    once MAINTAIN_EVERY_EVENTS new events have piled up - and it runs as a single
    transaction, so a crash mid-pass leaves the store consistent. It never deletes
    a fact outright: superseded/duplicate facts are archived (retrieval skips them,
    but the raw event stays in the transcript and the archive). `force=True` runs
    it now regardless of the counter (used on session close and by the tool).
    """
    if not session:
        return {"ok": False, "error": "no session"}
    with _LOCK, _connect() as con:
        last = _meta_get(con, session, "last_maintained_seq")
        since = con.execute(
            "SELECT COUNT(*) FROM events WHERE session=? AND seq>?",
            (session, int(last or 0))).fetchone()[0]
        if not force and since < MAINTAIN_EVERY_EVENTS:
            return {"ok": True, "skipped": True, "since": int(since),
                    "threshold": MAINTAIN_EVERY_EVENTS}
        top = con.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE session=?",
                          (session,)).fetchone()[0]
        merged = _merge_duplicates(con, session)
        archived = _decay(con, session)
        contradictions = _flag_contradictions(con, session)
        _meta_set(con, session, "last_maintained_seq", str(int(top)))
        _meta_set(con, session, "maintained_at", str(_now()))
    return {"ok": True, "skipped": False, "merged": merged, "archived": archived,
            "contradictions": contradictions, "through_seq": int(top)}


def _meta_get(con, session: str, key: str):
    row = con.execute("SELECT value FROM meta WHERE session=? AND key=?",
                      (session, key)).fetchone()
    return row["value"] if row else None


def _meta_set(con, session: str, key: str, value: str) -> None:
    con.execute("INSERT INTO meta (session,key,value,ts) VALUES (?,?,?,?) "
                "ON CONFLICT(session,key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                (session, key, str(value), _now()))


def _negates(a: str, b: str) -> bool:
    """Crude: one says X, the other says not X / no longer X, same entity-ish."""
    la, lb = a.lower(), b.lower()
    neg = (" no ", " not ", "never", "no longer", "don't", "does not", "instead")
    return any(n in lb for n in neg) and len(set(la.split()) & set(lb.split())) >= 2


# ── observability ───────────────────────────────────────────────────────────
def _log_retrieval(session, query, tiers, used_tokens, *, facts, events):
    try:
        with _LOCK, _connect() as con:
            con.execute("INSERT INTO retrieval_log (session,ts,query,tiers,tokens,used_facts,used_events) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (session, _now(), str(query)[:200], ",".join(tiers), int(used_tokens),
                         int(facts), int(events)))
    except Exception:  # noqa: BLE001 - observability must never break a turn
        pass


def report(session: str) -> dict:
    """Everything needed to explain this session's memory: sizes, tiers, budget,
    what the last retrieval pulled, and the state of automatic forgetting."""
    with _LOCK, _connect() as con:
        counts = {t: int(con.execute(f"SELECT COUNT(*) FROM {t} WHERE session=?",
                                     (session,)).fetchone()[0])
                  for t in ("events", "facts", "summaries", "entities")}
        active = int(con.execute("SELECT COUNT(*) FROM facts WHERE session=? AND archived=0",
                                 (session,)).fetchone()[0])
        archived = int(con.execute("SELECT COUNT(*) FROM facts WHERE session=? AND archived=1",
                                   (session,)).fetchone()[0])
        superseded = int(con.execute(
            "SELECT COUNT(*) FROM facts WHERE session=? AND supersedes>0", (session,)).fetchone()[0])
        tok = int(con.execute("SELECT COALESCE(SUM(tokens),0) FROM events WHERE session=?",
                              (session,)).fetchone()[0])
        last = con.execute("SELECT * FROM retrieval_log WHERE session=? ORDER BY id DESC LIMIT 1",
                           (session,)).fetchone()
        last_maint_seq = _meta_get(con, session, "last_maintained_seq")
        maintained_at = _meta_get(con, session, "maintained_at")
    return {
        "session": session, "enabled": enabled(), "budget": inject_budget(),
        "counts": counts, "active_facts": active, "archived_facts": archived,
        "superseded_facts": superseded, "transcript_tokens": tok,
        "last_retrieval": dict(last) if last else None,
        "maintenance": {"last_seq": int(last_maint_seq or 0),
                        "maintained_at": float(maintained_at or 0),
                        "every": MAINTAIN_EVERY_EVENTS},
        "task_state": get_task_state(session),
        "fts": True,
    }


def close_session(session: str) -> dict:
    """Finalise a session: run one forced maintenance pass so the durable store is
    compacted and contradictions flagged before the session is set down. Cheap and
    idempotent; safe to call on close, idle, or from the tool."""
    return maintain(session, force=True)


def forget_session(session: str) -> dict:
    """Deleting a session removes its episodic memory with it (no resurrection)."""
    with _LOCK, _connect() as con:
        for t in ("events", "facts", "summaries", "task_state", "retrieval_log"):
            con.execute(f"DELETE FROM {t} WHERE session=?", (session,))
        ids = [r[0] for r in con.execute("SELECT id FROM entities WHERE session=?", (session,)).fetchall()]
        con.execute("DELETE FROM entities WHERE session=?", (session,))
    return {"ok": True, "entities": len(ids)}
