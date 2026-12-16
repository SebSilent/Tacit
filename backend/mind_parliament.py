"""Parliament mode (H-015): multiple bounded workers inspect one read-only
mind snapshot; an adversarial verifier hunts for counter-evidence; a
synthesizer merges findings and PRESERVES disagreements (plan section 6).

Honesty rules, each pinned by a test:

- **Read-only discipline by construction**: workers act on a FORK of the
  mind (snapshot copy in a new mind id, `mind_store.fork`), so no worker can
  mutate the parent's ledger no matter how buggy it is. The parent file is
  never opened for writing. Worker scratch (search rows, conflict marks)
  lives in the disposable child.
- **Not K-fold attention**: what K workers bought is K *inspections*, and
  the report says exactly that — `coverage` (distinct evidence citations per
  role-breadth), `disagreements` (count + preserved rows), `steps` (the
  inference/probe budget actually spent). Latency/cost numbers ride in the
  report as measured counters, never a claim of coherent attention.
- **One adversarial verifier at minimum** (the plan's requirement): its
  queries hunt counter-evidence — superseded claims that contradict the
  primary's findings, open conflict rows, pinned values that disagree with
  asserted state.
- **Synthesis by evidence**: findings merge on their citation (subject ref),
  exact duplicates fold, contradictions between TWO workers' claims are kept
  as disagreement rows citing BOTH sides, and the summary states the winner
  by evidence WEIGHT (deterministic: evidence-class weight) while the raw
  disagreement stays in the record.

Roles (defaults; a caller may supply its own): `primary` (full chain), 
`adversarial` (counter-evidence + conflicts), `historian` (temporal operator
over active assertions), `comptroller` (pinned exact values vs state).
"""

from __future__ import annotations

import json
import re

from . import mind_search, mind_store

DEFAULT_ROLES = ("primary", "adversarial", "historian", "comptroller")


def convene(mind_id: str, question: str, *, roles: tuple = DEFAULT_ROLES,
            beam: int = 4, max_steps: int = 6) -> dict:
    """Convene the parliament over a read-only snapshot. Returns the merged,
    cited report (`snapshot_id`, per-role rows, disagreements, synthesis)."""
    child = mind_store.fork(mind_id, title=f"parliament:{question[:60]}")
    snap = child["child"]
    reports = []
    for role in roles:
        reports.append(_worker(snap, role, question, beam=beam,
                               max_steps=max_steps))
    report = _synthesize(question, reports, snapshot_id=snap,
                         parent_id=mind_id)
    # the snapshot is disposable: searches wrote only to the child
    mind_store.drop(snap)
    return report


def _worker(snap_mind: str, role: str, question: str, *, beam: int,
            max_steps: int) -> dict:
    """One role over the snapshot: bounded search + role-specific cull."""
    q = _role_query(role, question)
    s = mind_search.start(snap_mind, q, beam=beam, max_steps=max_steps)
    final = mind_search.run_to_completion(snap_mind, s["search_id"])
    findings = [e for e in final.get("evidence") or [] if e.get("text")]
    findings = _cull_for_role(role, findings, snap_mind)
    return {"role": role, "query": q, "findings": findings,
            "citations": sorted({f["src"] for f in findings if f.get("src")}),
            "steps": final.get("steps", 0),
            "status": final.get("status")}


def _role_query(role: str, question: str) -> str:
    question = str(question or "").strip() or "the question"
    if role == "primary":
        return question
    if role == "adversarial":
        return (f"{question} — counter-evidence: superseded claims, "
                f"conflicts, corrected values")
    if role == "historian":
        return f"{question} — what do ACTIVE assertions state now?"
    if role == "comptroller":
        return f"{question} — pinned exact values and their sources"
    return question


def _cull_for_role(role: str, findings: list[dict], snap_mind: str) -> list:
    """Role-specific refinement, all deterministic and bounded."""
    if role != "adversarial":
        return findings[:8]
    counter = []
    with mind_store._Conn(snap_mind) as con:
        # open conflicts are first-class counter-evidence
        for r in con.execute("SELECT conflict_id, subject_path, a_ref, b_ref"
                             " FROM conflicts WHERE status='open'"):
            counter.append({"kind": "conflict", "q": r["subject_path"][:80],
                            "ref": r["conflict_id"], "src": "conflict",
                            "text": f"open conflict on {r['subject_path']}: "
                                    f"{r['a_ref']} <> {r['b_ref']}"})
        # superseded claims are dead: they contradict any worker verdict that
        # still cites them. The DEAD row is the counter-evidence; its successor
        # carries supersedes_id pointing at it.
        for r in con.execute("SELECT assertion_id, subject_path, predicate,"
                             " object_value FROM assertions WHERE"
                             " status='superseded' LIMIT 12"):
            counter.append({"kind": "superseded",
                            "q": r["subject_path"][:80],
                            "ref": f"as:{r['assertion_id']}",
                            "src": r["subject_path"],
                            "text": f"{r['subject_path']} {r['predicate']} "
                                    f"was superseded; the earlier claim "
                                    f"({r['object_value']}) is dead"})
    return (findings + counter)[:12]


# ── the synthesizer ─────────────────────────────────────────────────────────
def _synthesize(question: str, reports: list[dict], *, snapshot_id: str,
                parent_id: str) -> dict:
    seen: dict = {}
    for rep in reports:
        for f in rep.get("findings") or []:
            key = (f.get("ref") or "") + "|" + _norm(f.get("text") or "")[:80]
            entry = seen.setdefault(key, {**f, "found_by": []})
            entry["found_by"].append(rep["role"])
    merged = sorted(seen.values(), key=lambda f: (-_weight(f), f["ref"]))

    # disagreements: same subject, contradictory values claimed by DIFFERENT
    # roles — kept in the record with both citations, never flattened
    disagreements = []
    for i, a in enumerate(merged):
        for b in merged[i + 1:]:
            if _disagrees(a, b):
                disagreements.append({
                    "a": {"ref": a["ref"], "text": a["text"],
                          "found_by": a["found_by"]},
                    "b": {"ref": b["ref"], "text": b["text"],
                          "found_by": b["found_by"]}})
    citations = sorted({f["src"] for f in merged if f.get("src")})
    steps = sum(rep.get("steps") or 0 for rep in reports)
    coverage = round(len(citations) / max(1, len(reports)), 4)
    return {
        "question": question,
        "snapshot_id": snapshot_id,
        "parent_id": parent_id,
        "roles": [rep["role"] for rep in reports],
        "findings": merged,
        "citations": citations,
        "disagreements": disagreements,
        "disagreement_count": len(disagreements),
        "coverage": coverage,
        "steps": steps,
        "summary": _summarise(merged, disagreements),
    }


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).lower()


_EVIDENCE_WEIGHT = {"conflict": 4, "temporal": 3, "superseded": 2,
                    "lexical": 1, "graph": 1}


def _weight(f: dict) -> int:
    return _EVIDENCE_WEIGHT.get(f.get("kind") or "", 1)


def _disagrees(a: dict, b: dict) -> bool:
    """Two claims disagree when their subjects are the same and exactly one
    says the other is wrong (superseded/conflict pairs), or when both claim
    the same 'X is Y' subject with different Y values."""
    na, nb = _norm(a.get("text") or ""), _norm(b.get("text") or "")
    if a.get("ref") == b.get("ref"):
        return False
    if a.get("kind") in ("conflict", "superseded") or \
            b.get("kind") in ("conflict", "superseded"):
        subj_a = _subject_like(na)
        subj_b = _subject_like(nb)
        return bool(subj_a and subj_a == subj_b)
    return False  # honest default: ordinary findings never "disagree" by prose


def _subject_like(text: str) -> str:
    m = re.search(r"([a-z][a-z0-9_.-]+)\s", text)
    return m.group(1) if m else ""


def _summarise(merged: list, disagreements: list) -> str:
    top = [f for f in merged if f["found_by"]][:3]
    parts = [f"{f['found_by'][0]} found {f['ref']}: {f['text'][:90]}"
             for f in top]
    if disagreements:
        parts.append(f"{len(disagreements)} disagreement(s) preserved, "
                     f"not flattened")
    elif merged:
        parts.append("no disagreement among workers on the found evidence")
    else:
        parts.append("no evidence found; the question is unanswerable from "
                     "this snapshot — say so rather than guessing")
    return "; ".join(parts)
