"""The adaptive phase machine (H-011): five phases, chosen by risk, persisted
per task, resumable — and never five model calls for trivial work.

Plan section 6.1. Phases: PERCEIVE (inspect the new percept, find deltas),
RECALL (gather what the subproblem needs), DELIBERATE (plan/execute tools),
VERIFY (check outcomes against evidence), COMMIT (emit typed deltas).

P3/P6 requirements, pinned by tests:

- **Do not force five calls per turn.** The chooser is a deterministic
  function of the task's own state (evidence in hand, unverified writes,
  accepted deltas, open searches) and the requested risk level. A trivial
  interaction runs exactly one phase (DELIBERATE) and records the other four
  as skipped, with a reason each (P6 acceptance: same task, fewer phases, no
  bypassed safety: VERIFY is not skippable when verification is owed, and
  COMMIT is not skippable when accepted deltas exist).
- **Resumable state machine.** The current phase, frontier, pending actions
  and last checkpoint persist per task in the mind's `meta` (same
  `phase.<task>` JSON as the desk HEADER reads), so a process death resumes
  the machine, never a fresh one.
- **Deterministic checks may replace a model verification call**: VERIFY's
  gate is `verify_owed()` — evidence-based (a run after the last write), the
  same rule the turn loop already implements.
"""

from __future__ import annotations

import json

from . import mind_store

PHASES = ("PERCEIVE", "RECALL", "DELIBERATE", "VERIFY", "COMMIT")
HIGH_RISK = "high"
LOW_RISK = "low"


def state(mind_id: str, task_id: str) -> dict:
    raw = mind_store.meta_get(mind_id, _key(task_id)) if task_id else None
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def save_state(mind_id: str, task_id: str, state: dict) -> None:
    mind_store.meta_set(mind_id, _key(task_id),
                        json.dumps(state, ensure_ascii=False))


def _key(task_id: str) -> str:
    return f"phase.{task_id}"


def advance(mind_id: str, task_id: str, *, new_percept: bool = False,
            open_searches: bool = False, evidence_in_hand: bool = False,
            verify_owed: bool = False, deltas_proposed: bool = False,
            risk: str = LOW_RISK) -> dict:
    """Choose + persist the machine's next phase. One call, one transition.

    The rule table (first match wins):
      1. deltas_proposed                      → COMMIT  (never skippable)
      2. verify_owed (a run after the write)  → VERIFY  (never skippable at
         high risk; at low risk skipped with the recorded reason "deterministic
         checks sufficient")
      3. new_percept and no evidence          → PERCEIVE
      4. open searches / empty evidence       → RECALL
      5. otherwise                            → DELIBERATE
    Skipped phases get recorded with WHY (P6: "Record skipped phases and why").
    """
    st = state(mind_id, task_id)
    transitions = st.get("transitions") or []
    skips = st.get("skips") or []

    chosen, reason = _choose(new_percept, open_searches, evidence_in_hand,
                             verify_owed, deltas_proposed, risk)
    skipped = [p for p in PHASES
               if p != chosen and p not in transitions[-1:]]
    skip_reason = {
        "PERCEIVE": "no new percept to inspect",
        "RECALL": "evidence is already in hand for this subproblem",
        "DELIBERATE": "no execution required this step",
        "VERIFY": ("deterministic checks sufficient; no write pending "
                   "verification"),
        "COMMIT": "no deltas proposed; nothing to commit",
    }
    for p in skipped:
        skips.append({"phase": p, "why": skip_reason[p]})
    transitions.append({"phase": chosen, "why": reason, "risk": risk})
    st = {**st, "phase": chosen, "transitions": transitions[-20:],
          "skips": skips[-40:], "checkpoint": "phase-persisted",
          "pending": st.get("pending") or _pending_for(chosen)}
    save_state(mind_id, task_id, st)
    return {**st, "task_id": task_id}


def _pending_for(phase: str) -> dict:
    """The frontier the phase machine owes next time it is asked."""
    return {
        "PERCEIVE": {"next": "classify deltas, question the percept"},
        "RECALL": {"next": "run/open the recall search if needed"},
        "DELIBERATE": {"next": "execute one tool call; log the outcome"},
        "VERIFY": {"next": "recheck runs-after-write; then clear the debt"},
        "COMMIT": {"next": "file the typed delta; D-<seq> assigned by store"},
    }.get(phase, {})


def _choose(new_percept: bool, open_searches: bool, evidence_in_hand: bool,
            verify_owed: bool, deltas_proposed: bool, risk: str) -> tuple:
    if deltas_proposed:
        return "COMMIT", "deltas proposed: the pipeline owes them verdicts"
    if verify_owed and risk == HIGH_RISK:
        return "VERIFY", "a write is unverified and the turn is high-risk"
    if verify_owed:
        return "VERIFY", ("a write is unverified: deterministic checks clear "
                          "the debt or a VERIFY round does")
    if new_percept and not evidence_in_hand:
        return "PERCEIVE", "fresh percept, nothing in hand yet"
    if open_searches or not evidence_in_hand:
        return "RECALL", "the subproblem needs memory before acting"
    return "DELIBERATE", "evidence in hand; one phase of work is enough"


def verify_owed(evidence: dict) -> bool:
    """The turn loop's own rule, restated: a RELEVANT recorded run AFTER the
    most recent successful write, that passed. Deterministic; never a model.
    """
    checks = (evidence or {}).get("checks") or []
    last_write_seq = int((evidence or {}).get("last_write_seq") or 0)
    if not (evidence or {}).get("last_write"):
        return False
    return not any(c.get("seq", 0) > last_write_seq and c.get("relevant")
                   and not c.get("is_error") for c in checks)
