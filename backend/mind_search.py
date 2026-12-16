"""Resumable multi-hop search (H-014): large historical questions as
explicit, persisted search tasks over `.mind`.

Plan section 9. A search is a STATE MACHINE whose every step lands durably:
question, decomposed subquestions, frontier, visited refs, evidence with
citations, partial answer, confidence, next query and stopping condition all
live in the `searches` table — interrupting a process mid-search loses
nothing, and `step()` on a restored mind resumes EXACTLY (P6 acceptance).

The model is the heuristic/decomposition engine (plan §9); the harness owns
the state, the bounds and the termination. For v1 the harness also provides
the deterministic default decomposition ("chain" + "branch" strategies) so
the N2 acceptance — four hops solved with citations inside a fixed desk
budget — is provable without a model call; a model-guided search rides the
same state through directive handling (H-010's ASK/FOCUS become steps).

Bounds (all enforced per step): `beam` (frontier width), `max_steps`, a
per-step candidate cap, and a per-search evidence cap. Every number logged.
"""

from __future__ import annotations

import json
import re

from . import mind_store

MAX_BEAM = 8
MAX_STEPS = 12
MAX_EVIDENCE = 24

_TERM = re.compile(r"[A-Za-z0-9_]{3,}")


# ── lifecycle ───────────────────────────────────────────────────────────────
def start(mind_id: str, question: str, *, beam: int = MAX_BEAM,
          max_steps: int = MAX_STEPS, strategy: str = "auto") -> dict:
    """Open a search: decompose, seed the frontier, persist, return its id."""
    search_id = mind_store.new_id("srch")
    subqs = _decompose(question)
    state = {
        "question": question,
        "subquestions": subqs,
        "frontier": [_FrontierEntry(q=q).as_row() for q in subqs[:beam]],
        "visited": [],
        "evidence": [],
        "partial": "",
        "confidence": 0.0,
        "next_query": subqs[0] if subqs else question,
        "stop": "frontier-empty or confidence >= 0.9",
        "strategy": strategy,
    }
    with mind_store._LOCK, mind_store._Conn(mind_id) as con:
        con.execute(
            "INSERT INTO searches (search_id, ts, question, status, beam,"
            " max_steps, steps, state) VALUES (?,?,?,?,?,?,0,?)",
            (search_id, mind_store.now(), question, "running",
             int(beam), int(max_steps), json.dumps(state, ensure_ascii=False)))
    return get(mind_id, search_id)


def get(mind_id: str, search_id: str) -> dict | None:
    with mind_store._Conn(mind_id) as con:
        row = con.execute("SELECT * FROM searches WHERE search_id=?",
                          (search_id,)).fetchone()
    if row is None:
        return None
    return {"search_id": row["search_id"], "question": row["question"],
            "status": row["status"], "beam": row["beam"],
            "max_steps": row["max_steps"], "steps": row["steps"],
            **json.loads(row["state"])}


def cancel(mind_id: str, search_id: str) -> dict:
    with mind_store._Conn(mind_id) as con:
        cur = con.execute("UPDATE searches SET status='cancelled'"
                          " WHERE search_id=?", (search_id,))
    return {"ok": cur.rowcount > 0}


class _FrontierEntry:
    def __init__(self, q: str, kind: str = "query", depth: int = 0):
        self.q = q
        self.kind = kind  # query|expand|temporal
        self.depth = depth

    def as_row(self) -> dict:
        return {"q": self.q, "kind": self.kind, "depth": self.depth}


# ── decomposition (deterministic default; the model may replace via ASK) ────
def _decompose(question: str) -> list[str]:
    """Split the question into sub-queries without a model.

    Heuristic v1: sentence split on connectives (then/after/which/that chain
    markers), keep the meaningful trailing phrases, cap at 4 sub-questions;
    a single-clause question stays its own query. The frontier is the list;
    the runner pops oldest-first so chained hops resolve in order.
    """
    q = " ".join(str(question or "").split())
    clauses = re.split(r",?\s+(?:then|after that|afterwards|and then|which "
                       r"then|subsequently|following that)\s+", q, flags=re.I)
    subs = [c.strip(" .?") for c in clauses if c.strip(" .?")]
    if len(subs) == 1:
        subs = [q.rstrip(".? ")]
    return [s for s in subs if s][:4]


# ── one durable step ────────────────────────────────────────────────────────
def step(mind_id: str, search_id: str) -> dict:
    """Run ONE bounded step and persist. Returns the search state.

    Resume-exactness: `status='running'` plus the persisted frontier are the
    only preconditions — a process may die anywhere inside `step` and the
    next `step()` sees the last committed state (the single transaction).
    """
    with mind_store._LOCK, mind_store._Conn(mind_id) as con:
        row = con.execute("SELECT * FROM searches WHERE search_id=?",
                          (search_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "no such search"}
        state = json.loads(row["state"])
        if row["status"] != "running":
            state["steps"] = row["steps"]
            return {"ok": True, "search_id": search_id, "status": row["status"],
                    **state}
        steps = row["steps"]
        if steps >= row["max_steps"]:
            con.execute("UPDATE searches SET status='budget-exhausted',"
                        " state=?, steps=? WHERE search_id=?",
                        (json.dumps(state, ensure_ascii=False), steps,
                         search_id))
            return {"ok": True, "search_id": search_id,
                    "status": "budget-exhausted", **state}

        frontier = state.get("frontier") or []
        entry = frontier[0] if frontier else None
        hits = []
        if entry is not None:
            frontier = frontier[1:]  # pop oldest (BFS order)
            state["visited"].append(entry["q"][:120])
            # ── operators, each bounded ──────────────────────────────────
            if entry["kind"] == "query":
                hits = _run_query(mind_id, entry["q"], con)
            elif entry["kind"] == "expand":
                hits = _run_expand(mind_id, entry["q"], con)
            elif entry["kind"] == "temporal":
                hits = _run_temporal(mind_id, entry["q"], con)
            for h in hits:
                state["evidence"].append(h)
            state["evidence"] = state["evidence"][:MAX_EVIDENCE]
            # graph operator: found items seed expansion entries (bounded by
            # the beam, unvisited-only, depth-limited to 2 hops of expansion)
            for h in hits:
                if h.get("src"):
                    nxt = f"hops via {h['src']}"
                    if nxt not in [f["q"] for f in frontier] and \
                            entry["depth"] < 2 and len(frontier) < row["beam"]:
                        frontier.append(_FrontierEntry(nxt, kind="expand",
                                                       depth=entry["depth"] + 1)
                                        .as_row())
            # lexically-linked follow-up queries: the next subquestion enters
            # when the current one returned evidence (the chain continues)
            subqs = state.get("subquestions") or []
            remaining = [q for q in subqs if q not in
                         [f["q"] for f in frontier] and q not in state["visited"]]
            if hits and remaining and len(frontier) < row["beam"]:
                frontier.append(_FrontierEntry(remaining[0],
                                               kind="query",
                                               depth=0).as_row())
        state["frontier"] = frontier
        steps += 1
        state["steps"] = steps
        state["partial"], state["confidence"] = _assess(state)
        # terminal honesty: 'answered' only when EVERY clause is covered;
        # an empty frontier below full coverage is 'exhausted' (ran out of
        # road), and the step budget ends a still-running search as
        # 'budget-exhausted' at the top of the next step
        if state["confidence"] >= 0.9 and state["evidence"]:
            new_status = "answered"
        elif not frontier:
            new_status = "exhausted"
        else:
            new_status = "running"
        con.execute(
            "UPDATE searches SET state=?, steps=?, status=? WHERE search_id=?",
            (json.dumps(state, ensure_ascii=False), steps, new_status,
             search_id))
        return {"ok": True, "search_id": search_id, "status": new_status,
                **state}


def run_to_completion(mind_id: str, search_id: str) -> dict:
    """Convenience loop: step until terminal. Bounded by max_steps anyway."""
    out = {}
    for _ in range(MAX_STEPS + 1):
        out = step(mind_id, search_id)
        if out.get("status") != "running":
            break
    return out


# ── the three operators ─────────────────────────────────────────────────────
def _run_query(mind_id: str, q: str, con) -> list[dict]:
    """Lexical operator: memory_search over the item index, bounded."""
    found = mind_store.memory_search(mind_id, q, limit=6, pool=200)
    out = []
    for r in found:
        out.append({"kind": "lexical", "q": q[:120],
                    "ref": f"mem:{r['item_id']}",
                    "src": r["source_event"] or "",
                    "text": (r["text"] or "")[:200],
                    "score": r.get("score")})
    return out


def _run_expand(mind_id: str, q: str, con) -> list[dict]:
    """Graph operator: what links from the just-found evidence.

    v1 uses the lexical neighbours of the evidence's own entities — the
    relations table's mention graph (indexer) maps entity → events; pulling
    the OTHER events that mention the same entity is the hop.
    """
    out = []
    try:
        ev_ext = (re.search(r"via (ev:.+)|via (.+)", q) or [])
        anchor = (ev_ext.group(1) or ev_ext.group(2)) if ev_ext else ""
        row = con.execute("SELECT event_id, ext_id FROM events WHERE ext_id=?",
                          (anchor,)).fetchone()
        if row is None:
            row = con.execute(
                "SELECT event_id, ext_id FROM events WHERE ext_id LIKE"
                " '%' || ?", (anchor.rsplit(".", 1)[-1],)).fetchone()
        if row is not None:
            names = con.execute(
                "SELECT subject FROM relations WHERE object=? AND"
                " predicate='mentions'", (row["ext_id"],)).fetchall()
            for n in names[:4]:
                others = con.execute(
                    "SELECT object FROM relations WHERE subject=? AND"
                    " object<>? LIMIT 4", (n["subject"], row["ext_id"]))
                for other in others.fetchall():
                    ev = con.execute(
                        "SELECT ext_id, text, role FROM events WHERE"
                        " ext_id=?", (other["object"],)).fetchone()
                    if ev is not None:
                        out.append({"kind": "graph",
                                    "q": q[:120], "via": n["subject"],
                                    "ref": f"ev:{ev['ext_id']}"[:80],
                                    "src": ev["ext_id"],
                                    "text": (ev["text"] or "")[:200]})
    except Exception:  # noqa: BLE001 - the graph is best-effort
        return []
    return out[:6]


def _run_temporal(mind_id: str, q: str, con) -> list[dict]:
    """Temporal operator: assertions active NOW (valid_to empty or future)."""
    out = []
    term = (_TERM.findall(q) or [""])[0]
    rows = con.execute(
        "SELECT assertion_id, subject_path, predicate, object_value FROM"
        " assertions WHERE status='active' AND (subject_path LIKE ?"
        " OR predicate LIKE ?) ORDER BY assertion_id DESC LIMIT 6",
        (f"%{term}%", f"%{term}%")).fetchall()
    for r in rows:
        out.append({"kind": "temporal",
                    "q": q[:120],
                    "ref": f"as:{r['assertion_id']}",
                    "src": r["subject_path"],
                    "text": f"{r['subject_path']} {r['predicate']} = "
                            f"{r['object_value']}"})
    return out


# ── assessment ──────────────────────────────────────────────────────────────
def _assess(state: dict) -> tuple[str, float]:
    """Deterministic partial answer + confidence: chain DISCIPLINE, not
    term-overlap.

    A subquestion counts as covered only when it was ISSUED (in `visited`) —
    a lexical hit on an unissued clause is a coincidence of vocabulary, not
    an answered hop, and reading confidence off it would end a 3-hop chain
    after its first step. So: coverage = issued-with-evidence / total;
    the partial answer lines up issued clauses with their best finding.
    """
    subqs = state.get("subquestions") or []
    evidence = state.get("evidence") or []
    issued = state.get("visited") or []
    if not subqs:
        return "", 0.0
    covered = 0
    fragments = []
    for sq in subqs:
        terms = set(t.lower() for t in _TERM.findall(sq))
        issued_it = sq in issued  # exact match: the frontier entry WAS the clause
        best = ""
        if issued_it:
            for e in evidence:
                if terms & {t.lower() for t in _TERM.findall(e.get("text", ""))}:
                    best = e["text"][:120]
                    break
        fragments.append(best if issued_it else "?")
        if issued_it and best:
            covered += 1
    answer = " | ".join(f"{sq} → {b}" for sq, b in zip(subqs, fragments))
    return answer, round(covered / len(subqs), 4)


def citations(mind_id: str, search_id: str) -> list[str]:
    """The N2-style citation list: episode markers behind every finding."""
    r = get(mind_id, search_id)
    if not r:
        return []
    return [e["src"] for e in r.get("evidence", []) if e.get("src")]
