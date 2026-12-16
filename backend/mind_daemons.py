"""Memory daemons (H-013): independent, restartable jobs over `.mind`.

Plan section 8, verbatim requirements, each pinned by a test:

- **Idempotent jobs with checkpoints and bounded batches.** Every pass reads
  its progress from `meta` (`daemon.<name>.through_id`) and does its work in
  ONE transaction with that checkpoint, so killing a daemon mid-job leaves
  either the unstarted job or the finished one — never a half-applied state.
- **No mandatory dependency for correctness.** Daemons produce only DERIVED
  data: entity/relation indexes, conflict rows, prefetch logs, consolidation
  moves and doctrine DRAFTS. Stop them all and the store stays correct;
  restart and they catch up.
- **No unreviewed semantic doctrine merge.** The consolidator drafts doctrine
  rows (status `draft`); promotion happens through the commit pipeline and an
  approval, never here. L0 rows and pins are never touched.
- **Prefetch never alters authoritative state.** Predictions go to the
  `memory_access` observability log with source attribution; hit and waste
  are measured from that log alone.
- **Bounded resources.** Batch sizes and candidate pools are configurable
  (const defaults, env overrides); every pass returns the numbers it spent.
"""

from __future__ import annotations

import hashlib
import os
import re

from . import mind_store

BATCH = int(os.environ.get("TACIT_MIND_DAEMON_BATCH", "200"))
PREFETCH_POOL = int(os.environ.get("TACIT_MIND_PREFETCH_POOL", "50"))
CONSOLIDATE_POOL = int(os.environ.get("TACIT_MIND_CONSOLIDATE_POOL", "500"))

# the same entity heuristic the session-episodic store uses — one definition
# of "a name" across the two stores (session_memory._ENTITY)
try:
    from . import session_memory as _sm
    _ENTITY = _sm._ENTITY
except Exception:  # noqa: BLE001 - daemons must run without the memory store
    _ENTITY = re.compile(
        r"(?<![\w/])([A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+"
        r"|[A-Z][A-Za-z0-9_]{2,}(?:[./_-][A-Za-z0-9_]+)+"
        r"|[A-Z][a-z]{2,}(?: [A-Z][a-z]{2,}){0,3})(?![\w])")

_STOP = frozenset(("a an and are as at be been but by for from had has have "
                   "how i if in is it its me my no not of on or our so that "
                   "the their them then there these this to us was we were "
                   "what when where which who will with would you your"
                   ).split())


def _checkpoint_get(con, name: str) -> int:
    # reads the row through the open transaction (not meta_get, which would
    # open a second connection inside this one)
    row = con.execute("SELECT value FROM meta WHERE key=?",
                      (f"daemon.{name}.through_id",)).fetchone()
    try:
        return int(row["value"] or 0)
    except (TypeError, ValueError):
        return 0


def _checkpoint_set(con, name: str, through_id: int) -> None:
    con.execute("INSERT INTO meta (key, value, updated) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
                " updated=excluded.updated",
                (f"daemon.{name}.through_id", str(int(through_id)),
                 mind_store.now()))


def _terms(text: str) -> set:
    return {t for t in re.findall(r"[A-Za-z0-9_]{3,}", (text or "").lower())
            if t not in _STOP}


# ── 1. indexer: entities, relations, salience statistics ────────────────────
def indexer_pass(mind_id: str, batch: int = BATCH) -> dict:
    """Consume new events; mint entity/relation rows; bump memory salience.

    Entity identities are canonical (`entities.name` UNIQUE). Each relation
    records `event --mentions--> entity` with the event's stable `ext_id` as
    evidence, so every row traces to an immutable event (plan §4.2). Salience
    statistics: an L1/L2 memory sharing terms with a scanned user event gets
    a small bounded bump — access feedback feeding retrieval, never ranking
    raw L0 rows.
    """
    with mind_store._LOCK, mind_store._Conn(mind_id) as con:
        through = _checkpoint_get(con, "indexer")
        rows = [dict(r) for r in con.execute(
            "SELECT event_id, ext_id, role, text FROM events"
            " WHERE event_id > ? ORDER BY event_id ASC LIMIT ?",
            (through, int(batch)))]
        if not rows:
            return {"ok": True, "daemon": "indexer", "scanned": 0,
                    "relations": 0, "salience_bumps": 0,
                    "through_id": through}
        items = [dict(r) for r in con.execute(
            "SELECT item_id, text FROM memory_items"
            " WHERE archived=0 AND tier != 'L0' LIMIT ?",
            (CONSOLIDATE_POOL,))]
        new_relations = bumped = 0
        for row in rows:
            names = {m.group(0) for m in _ENTITY.finditer(row["text"] or "")}
            for name in sorted(names)[:20]:  # bounded per event too
                con.execute("INSERT OR IGNORE INTO entities (name) VALUES (?)",
                            (name[:120],))
                cur = con.execute(
                    "INSERT OR IGNORE INTO relations (ts, subject, predicate,"
                    " object, evidence) VALUES (?,?,?,?,?)",
                    (mind_store.now(), name[:120], "mentions", row["ext_id"],
                     f'["ev:{(row["ext_id"])[:60]}"]'))
                new_relations += cur.rowcount
            if row["role"] == "user":
                terms = _terms(row["text"])
                if not terms:
                    continue
                for item in items:
                    if terms & _terms(item["text"]):
                        con.execute(
                            "UPDATE memory_items SET salience = min(9.0,"
                            " salience + 0.1) WHERE item_id=?",
                            (item["item_id"],))
                        bumped += 1
        through = rows[-1]["event_id"]
        _checkpoint_set(con, "indexer", through)
        return {"ok": True, "daemon": "indexer", "scanned": len(rows),
                "relations": new_relations, "salience_bumps": bumped,
                "through_id": through}


# ── 2. contradiction hunter: open conflicts deterministically ───────────────
def contradiction_pass(mind_id: str, batch: int = BATCH) -> dict:
    """Compare ACTIVE assertions sharing a (subject_path, predicate).

    Two active claims on the same subject/predicate with different values and
    no supersession between them is an unresolved contradiction until a
    commit resolves it — recorded as a `conflicts` row; the desk's LEDGER
    renders `CONFLICT …` lines for open ones. Deterministic identity: the
    conflict id is the hash of the pair, so a re-run folds into the same row
    (idempotent), and both claims stay active until superseded.
    """
    with mind_store._LOCK, mind_store._Conn(mind_id) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT assertion_id, subject_path, predicate, object_value,"
            " supersedes_id FROM assertions WHERE status='active'"
            " ORDER BY subject_path, predicate, assertion_id LIMIT ?",
            (int(batch),))]
        groups: dict = {}
        for r in rows:
            groups.setdefault((r["subject_path"], r["predicate"]), []).append(r)
        opened = 0
        for (path, pred), group in groups.items():
            if len(group) < 2:
                continue
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    if a["supersedes_id"] == b["assertion_id"] or \
                            b["supersedes_id"] == a["assertion_id"]:
                        continue
                    if a["object_value"] == b["object_value"]:
                        continue
                    h = hashlib.sha256(
                        f"{path}|{pred}|{a['assertion_id']}"
                        f"|{b['assertion_id']}".encode("utf-8")).hexdigest()[:16]
                    cur = con.execute(
                        "INSERT OR IGNORE INTO conflicts (conflict_id, ts,"
                        " subject_path, a_ref, b_ref, kind, status)"
                        " VALUES (?,?,?,?,?,?, 'open')",
                        (f"cf-{h}", mind_store.now(), path,
                         f"as:{a['assertion_id']}", f"as:{b['assertion_id']}",
                         "contradiction"))
                    opened += cur.rowcount
        return {"ok": True, "daemon": "contradiction", "scanned": len(rows),
                "opened": opened}


def resolve_conflict(mind_id: str, conflict_id: str, resolved_commit: str) -> dict:
    """A commit closed a contradiction — the hunter marks it resolved."""
    with mind_store._Conn(mind_id) as con:
        cur = con.execute("UPDATE conflicts SET status='resolved',"
                          " resolved_commit=? WHERE conflict_id=?",
                          (resolved_commit, conflict_id))
    return {"ok": cur.rowcount > 0}


def open_conflicts(mind_id: str, limit: int = 50) -> list[dict]:
    with mind_store._Conn(mind_id) as con:
        rows = con.execute("SELECT conflict_id, ts, subject_path, a_ref,"
                           " b_ref, status FROM conflicts WHERE status='open'"
                           " ORDER BY ts DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


# ── 3. prefetcher: predict needed pages, log them, never mutate state ───────
def prefetch_pass(mind_id: str, batch: int = PREFETCH_POOL) -> dict:
    """Predict pages the next desks will want; log the prediction only.

    Sources, in bounded order: what was recently accessed (its neighbours and
    the same refs are likely again), then the open tasks' goals via
    `memory_search`. Predictions land in `memory_access` with op='prefetch'
    and full source attribution; the authoritative tables are untouched.
    `prefetch_stats` measures hit/waste by joining this log against later
    real accesses.
    """
    tasks = mind_store.task_list(mind_id)
    with mind_store._LOCK, mind_store._Conn(mind_id) as con:
        recent = [dict(r) for r in con.execute(
            "SELECT refs FROM memory_access WHERE op<>'prefetch'"
            " ORDER BY access_id DESC LIMIT ?", (int(batch),))]
    candidates: list[str] = []
    for r in recent:
        candidates += _parse_refs(r.get("refs"))
        if len(candidates) >= batch:
            break
    for goal in [t["goal"] for t in tasks if t.get("goal")]:
        for r in mind_store.memory_search(mind_id, goal, limit=3):
            candidates.append(f"mem:{r['item_id']}")
        if len(candidates) >= batch:
            break
    ordered: list[str] = []
    for ref in candidates:
        if ref and ref not in ordered:
            ordered.append(ref)
        if len(ordered) >= batch:
            break
    if not ordered:
        return {"ok": True, "daemon": "prefetch", "predicted": 0, "sources": 0}
    with mind_store._LOCK, mind_store._Conn(mind_id) as con:
        con.execute("INSERT INTO memory_access (ts, op, query, refs, hits)"
                    " VALUES (?,?,?,?,0)",
                    (mind_store.now(), "prefetch", "daemon.prefetcher",
                     repr(ordered)))
    return {"ok": True, "daemon": "prefetch", "predicted": len(ordered),
            "sources": len(recent)}


def _parse_refs(value) -> list[str]:
    import ast
    try:
        out = ast.literal_eval(str(value or ""))
        return [str(x) for x in out] if isinstance(out, (list, tuple)) else []
    except (ValueError, SyntaxError):
        return []


def prefetch_stats(mind_id: str) -> dict:
    """Hit rate and waste from the observability log alone (plan P5)."""
    with mind_store._Conn(mind_id) as con:
        preds = [dict(r) for r in con.execute(
            "SELECT access_id, refs FROM memory_access WHERE op='prefetch'"
            " ORDER BY access_id DESC LIMIT 20")]
    hits = waste = 0
    for p in preds:
        with mind_store._Conn(mind_id) as con:
            for ref in _parse_refs(p.get("refs")):
                row = con.execute(
                    "SELECT COUNT(*) FROM memory_access WHERE op<>'prefetch'"
                    " AND access_id > ? AND (query LIKE ? || '%' OR refs"
                    " LIKE '%' || ? || '%')",
                    (p["access_id"], ref, ref)).fetchone()[0]
                if row:
                    hits += 1
                else:
                    waste += 1
    total = hits + waste
    return {"prefetches": len(preds), "predicted_refs": total, "hits": hits,
            "waste": waste, "wasted_bytes": waste * 48,
            "hit_rate": round(hits / total, 4) if total else 0.0}


# ── 4. consolidator: dedupe, tier moves, doctrine drafts ────────────────────
def consolidator_pass(mind_id: str, batch: int = CONSOLIDATE_POOL) -> dict:
    """Merge duplicate extracts, move tiers, DRAFT doctrine (never apply it).

    - Duplicates: same normalised first-64-chars → keep the strongest
      (salience, then hits, then earliest insertion); archive the rest. Archive
      is a filter state, never a delete — and **L0 rows are excluded from the
      whole pass**, so raw evidence and pins survive consolidation by
      construction (plan P5 acceptance).
    - Tier moves: L2→L1 when salience ≥ 3 and hits ≥ 2; L1→L2 when salience
      ≤ 0.2 and no hits. Salience and hits are the daemon's statistics; no
      wall clock anywhere, so a pass is reproducible from the rows.
    - Doctrine: three or more saved items carrying the same metadata key
      become one versioned DRAFT (status 'draft'); promotion through the
      commit pipeline is the only route to 'approved'.
    """
    with mind_store._LOCK, mind_store._Conn(mind_id) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT rowid AS ord, item_id, tier, kind, text, salience, hits,"
            " archived FROM memory_items WHERE tier != 'L0'"
            " ORDER BY ord ASC LIMIT ?", (int(batch),))]
        merged = promoted = demoted = drafted = 0
        groups: dict = {}
        for r in rows:
            if r["archived"]:
                continue
            key = re.sub(r"\W+", " ", (r["text"] or "").lower()).strip()[:64]
            if key:
                groups.setdefault(key, []).append(r)
        for group in groups.values():
            if len(group) < 2:
                continue
            group.sort(key=lambda r: (-float(r["salience"]), -int(r["hits"]),
                                      r["ord"]))
            keeper = group[0]
            for dup in group[1:]:
                con.execute("UPDATE memory_items SET archived=1,"
                            " superseded_by=? WHERE item_id=?",
                            (keeper["item_id"], dup["item_id"]))
                con.execute("UPDATE memory_items SET hits=hits+? WHERE"
                            " item_id=? AND rowid=?",
                            (int(dup["hits"]), keeper["item_id"], keeper["ord"]))
                con.execute("UPDATE memory_items SET salience=min(9.0,"
                            " salience+0.5) WHERE item_id=? AND rowid=?",
                            (keeper["item_id"], keeper["ord"]))
                merged += 1
        for r in rows:
            if r["archived"] or r["tier"] == "L0":
                continue
            if (r["tier"] in ("L2", "L3")
                    and float(r["salience"]) >= 3.0 and int(r["hits"]) >= 2):
                con.execute("UPDATE memory_items SET tier='L1' WHERE item_id=?",
                            (r["item_id"],))
                promoted += 1
            elif (r["tier"] == "L1" and float(r["salience"]) <= 0.2
                    and int(r["hits"]) == 0):
                con.execute("UPDATE memory_items SET tier='L2' WHERE item_id=?",
                            (r["item_id"],))
                demoted += 1
        saved_rows = [dict(r) for r in con.execute(
            "SELECT metadata, text FROM memory_items WHERE kind='saved' AND"
            " archived=0 LIMIT ?", (int(batch),))]
        saved_groups: dict = {}
        for r in saved_rows:
            try:
                import json as _json
                key = str((_json.loads(r["metadata"]) or {}).get("key") or "")
            except (ValueError, SyntaxError, TypeError):
                key = ""
            if key:
                saved_groups.setdefault(key, []).append(r["text"])
        for key, texts in sorted(saved_groups.items()):
            if len(texts) < 3:
                continue
            title = f"procedure:{key}"
            body = " | ".join(" ".join(t.split())[:120] for t in texts[:10])
            tid = "doc-" + hashlib.sha256(
                f"{title}|v1|{body}".encode("utf-8")).hexdigest()[:16]
            cur = con.execute(
                "INSERT OR IGNORE INTO doctrine (doctrine_id, version, title,"
                " body, status, created) VALUES (?,?,?,?, 'draft', ?)",
                (tid, 1, title, body, mind_store.now()))
            drafted += cur.rowcount
        return {"ok": True, "daemon": "consolidator", "scanned": len(rows),
                "merged": merged, "promoted": promoted, "demoted": demoted,
                "doctrine_drafted": drafted}


def run_all(mind_id: str) -> dict:
    """All four passes, in dependency order. Convenience, not a dependency."""
    return {"indexer": indexer_pass(mind_id),
            "contradiction": contradiction_pass(mind_id),
            "prefetch": prefetch_pass(mind_id),
            "consolidator": consolidator_pass(mind_id)}
