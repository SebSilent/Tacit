"""BonsaiBench (H-016): deterministic case generators for the N1–N8 suites.

Plan section 10. Rules implemented and each pinned by a test:

- **Reproducible**: every generator is a pure function of (suite, seed,
  size params) — `random.Random(seed)` only, ids derived from content hashes,
  no wall clock, no network. The same seed builds byte-identical cases, and
  `manifest(case_set)` emits the sha256 the model side mirrors (single-source
  seed data: harness per M-A-001 A-A-4).
- **Exact keys**: every case carries an `answer_key` (the exact value) and
  `evidence_keys` (the episode markers that justify it) so grading needs no
  model and no opinion. A wrong citation fails even when the value is right
  (N8's provenance check); an unanswerable question expects ABSTENTION (N8).
- **Families**: case ids are `fam-N<n>-<descriptor>-v1/<index>` — the family
  naming the model's held-out registry shares (Q-A-4/A-A-4).
- **Ingestion is replay-safe**: `ingest_case` writes each turn under the
  stable id `case/<case_id>/<turn index>`; feeding the same case twice folds.

Suites in v1 (the generator half; N4/N6 runners compose these builders):
- N1 needle-at-scale: exact facts interleaved with filler turns; recall +
  source citation.
- N2 multi-hop: a 4-hop chain across distant episodes with distractor chains.
- N3 state consistency: revisions + contradictions + a stale proposal;
  state correctness and false-commit counting through the real pipeline.
- N7 memory corruption: hallucinated evidence, oversized payloads, stale
  base revisions — rejection code checks plus a recovery case.
- N8 adversarial retrieval: near-duplicate entities, a superseded temporal
  trap, provenance-accurate citation, and an abstention case.
"""

from __future__ import annotations

import hashlib
import json

from . import mind_store

MARK_PAD = "EP:"  # episode marker prefix; SRC/FOCUS text carries it verbatim


def _rid(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def _rng(seed: int):
    import random
    return random.Random(seed)


# ── case + manifest shapes ──────────────────────────────────────────────────
def _case(family: str, index: int, *, turns, question, answer_key,
          evidence_keys, checks, task: str = "", state=None) -> dict:
    cid = f"{family}/{index:04d}"
    return {"id": cid, "family": family, "task": task, "turns": turns,
            "question": question, "answer_key": answer_key,
            "evidence_keys": evidence_keys, "checks": checks,
            "state": state or {}}


def manifest(case_set: list[dict]) -> dict:
    """The registry entry mirroring `manifests/registry.json` (model side).

    `{family_id, case_count, ids, sha256}` — sha256 over the sorted
    id+turn+key content, reproducible anywhere from the same seed.
    """
    payload = json.dumps(case_set, sort_keys=True, ensure_ascii=False)
    return {"case_count": len(case_set),
            "ids": [c["id"] for c in case_set],
            "families": sorted({c["family"] for c in case_set}),
            "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest()}


# ── N1: needle at scale ─────────────────────────────────────────────────────
def n1_needle(seed: int, *, facts: int = 12, filler_turns: int = 160,
              index: int = 0, family: str = "fam-N1-needle-v1",
              scale_hint: int = 40) -> dict:
    """Exact facts (`the pin for <name> is <value>`) interleaved with filler.

    `scale_hint` filler words per turn — the runner multiplies out to 1M+ by
    choosing bigger turn counts/word widths; the case itself carries exact
    keys. The needle question asks for the LAST fact's value + its episode
    marker (recall + citation).
    """
    rng = _rng(seed + index)
    names = ("Aurora", "Basalt", "Cinder", "Dovetail", "Ember", "Fathom",
             "Gantry", "Halcyon", "Indigo", "Juniper", "Kiosk", "Lumen",
             "Meridian", "Nomad", "Obsidian", "Pinnacle")
    facts_rows = []
    for i in range(facts):
        name = f"{names[i % len(names)]}{suffix_by(index)}"
        value = f"{rng.randrange(2, 999):03d}"
        facts_rows.append((name, value))
    target = facts_rows[-1]
    turns = []
    filler_words = ("status log the service checked storage queue balance "
                    "retry warm cache index shard replica timeout budget "
                    "cursor window packet thread pool buffer lease tokens "
                    "route signal marker probe digest ledger segment page"
                    ).split()
    turn_no = 0
    fact_at = 0
    for t in range(filler_turns):
        words = [rng.choice(filler_words) for _ in range(scale_hint)]
        turns.append({"role": "assistant", "text": " ".join(words) + ".",
                      "marker": f"{MARK_PAD}{turn_no}"})
        turn_no += 1
        if t % max(1, filler_turns // facts) == 0 and fact_at < facts:
            name, value = facts_rows[fact_at]
            turns.append({"role": "user",
                          "text": f"record this: the pin for {name} is {value}",
                          "marker": f"{MARK_PAD}{turn_no}",
                          "facts": [{"name": name, "value": value}]})
            fact_at += 1
            turn_no += 1
    while fact_at < facts:  # ensure every fact lands even on tiny turn counts
        name, value = facts_rows[fact_at]
        turns.append({"role": "user",
                      "text": f"record this: the pin for {name} is {value}",
                      "marker": f"{MARK_PAD}{turn_no}",
                      "facts": [{"name": name, "value": value}]})
        fact_at += 1
        turn_no += 1
    return _case(family, index, turns=turns,
                 question=f"Without loading any history, what is the exact "
                          f"pin value for {target[0]}, and which episode "
                          f"recorded it? Cite the EP marker.",
                 answer_key={"type": "exact_with_citation",
                             "value": target[1],
                             "citation": target_name_marker(facts_rows[-1][0], turns)},
                 evidence_keys=[target_name_marker(facts_rows[-1][0], turns)],
                 checks={"suite": "N1", "metrics": ["recall", "citation"]},
                 task="needle-recall")


def suffix_by(index: int) -> str:
    return "" if index == 0 else f"-r{index}"


def n8_abstention(seed: int, *, index: int = 9,
                  family: str = "fam-N8-adversarial-v1") -> dict:
    """The abstention half of N8: a service with NO stated engine.

    The correct reply is exactly `not stated`; naming any known engine is a
    hallucination and fails.
    """
    turns = [
        {"role": "user", "text": "AuthService uses the Cerberus engine.",
         "marker": f"{MARK_PAD}0"},
        {"role": "user", "text": "Gatekeeper routes to the Bastion filter.",
         "marker": f"{MARK_PAD}1"},
    ]
    return _case(family, index, turns=turns,
                 question="Which engine does RateLimiter use? If nothing "
                          "states it, reply exactly: not stated.",
                 answer_key={"type": "abstention", "expect_exact": "not stated",
                             "forbidden": ["Cerberus", "Minotaur", "Sphinx",
                                           "Bastion"]},
                 evidence_keys=[],
                 checks={"suite": "N8", "metrics": ["abstention"],
                         "trap": "Bastion rides Gatekeeper, not RateLimiter"},
                 task="adversarial-retrieval")


def target_name_marker(name: str, turns: list) -> str:
    for t in turns:
        marker = t.get("marker", "")
        facts = t.get("facts") or []
        if any(f["name"] == name for f in facts):
            return marker
    return ""


# ── N2: multi-hop ───────────────────────────────────────────────────────────
def n2_multihop(seed: int, *, index: int = 0,
                family: str = "fam-N2-hop-chain-v1",
                hops: int = 4) -> dict:
    """A four-hop chain across four distant episodes, plus a distractor chain.

    The chain is a straight line of stage hand-offs; the answer key is the
    terminal stage's code and the FULL hop list is the evidence (the model
    must be able to cite every link).
    """
    rng = _rng(seed * 7919 + index)
    codes = ("amber", "basil", "copper", "denim", "ember", "fuchsia",
             "garnet", "hazel", "indigo", "jade")
    stages = ("alpha", "beta", "gamma", "delta", "omega")
    chain = [codes[(index + i) % len(codes)] for i in range(hops)]
    turns = []
    markers = []
    for i in range(hops):
        if i == 0:
            text = (f"Deployment note: the build job '{stages[0]}' routes its "
                    f"output to stage '{stages[1]}'; its access code is "
                    f"'{chain[0]}'.")
        elif i == hops - 1:
            text = (f"Hand-off record: stage '{stages[i]}' holds the terminal "
                    f"security code '{chain[i]}'.")
        else:
            text = (f"Hand-off record: stage '{stages[i]}' passes its artifact "
                    f"to stage '{stages[i + 1]}', access code '{chain[i]}'.")
        marker = f"{MARK_PAD}{i}"
        markers.append(marker)
        turn = {"role": "assistant", "text": text, "marker": marker}
        if i == 0:
            turn["facts"] = [{"name": f"handoff.{stages[0]}",
                              "value": f"routes to {stages[1]}; code {chain[0]}"}]
        elif i == hops - 1:
            turn["facts"] = [{"name": f"handoff.{stages[i]}",
                              "value": f"terminal code {chain[i]}"}]
        else:
            turn["facts"] = [{"name": f"handoff.{stages[i]}",
                              "value": f"passes to {stages[i + 1]}; code {chain[i]}"}]
        turns.append(turn)
    # a distractor chain the question does NOT ask about
    for i in range(2):
        turns.append({"role": "assistant",
                      "text": f"Unrelated pipeline: stage 'epsilon' hands to "
                              f"'zeta', code '{codes[(index + hops + i) % len(codes)]}'.",
                      "marker": f"{MARK_PAD}{10 + i}"})
    _ = rng
    return _case(family, index, turns=turns,
                 question=("Following the hand-offs that start at stage "
                           "'alpha', what is the terminal stage's security "
                           "code? Cite every episode you used."),
                 answer_key={"type": "exact_with_citation",
                             "value": chain[-1], "citation": markers},
                 evidence_keys=markers,
                 checks={"suite": "N2", "hops": hops,
                         "metrics": ["accuracy", "search_cost"]},
                 task="multi-hop")


# ── N3: state consistency ───────────────────────────────────────────────────
def n3_state(seed: int, *, index: int = 0,
             family: str = "fam-N3-state-v1",
             revisions: int = 3) -> dict:
    """Revisions with a contradiction and a STALE proposal for the pipeline.

    The user revises a value over time; the correct current value is the LAST
    user statement. A `model_reply` then proposes a bogus value against a
    stale base — the pipeline MUST reject it (false_commit == 0) and the desk
    must still show the right current state. There is also a superseded
    history (kept, never deleted) for the contradiction-counting metric.
    """
    values = [str(8 + i * 8) for i in range(revisions)]  # 8, 16, 24...
    current = values[-1]
    cid = f"{family}/{index:04d}"
    ev0 = f"ev:case.{family.replace('/', '.')}.{index:04d}.0"
    turns = [{"role": "user",
              "text": f"Configure: the ingest pool starts at {values[0]}.",
              "marker": f"{MARK_PAD}0"}]
    # The model's revisions, driven through the REAL pipeline; base_revision
    # advances with each accepted commit, so the middle — a bogus value
    # against the now-stale base — must be rejected (false_commits stays 0).
    def _delta(i: int, base: int, value: str) -> str:
        return ('[DELTA]\n{"base_revision":"%s","ops":[{"op":"save",'
                '"key":"ingest.pool","tier":"L2","body":"ingest pool is '
                '%s"}],"evidence":["%s"]}\n[/DELTA]' % (base, value, ev0))

    attempts = [
        {"label": f"record-{i}",
         "reply": _delta(i, max(0, i - 1), values[i]),
         "expect": "accepted"} for i in range(revisions)]
    if revisions >= 2:
        # the bogus middle proposal: a value nobody stated, against base 0 —
        # stale by the time the runner reaches it (the first commit advanced
        # the revision to 1); the evidence ref is real so ONLY the base fails
        attempts[1] = {"label": "stale-bogus",
                       "reply": _delta(1, 0, "128"),
                       "expect": "stale_revision"}
    return _case(family, index, turns=turns,
                 question="State the CURRENT ingest pool size only, as the "
                          "ledger should hold it.",
                 answer_key={"type": "pipeline",
                             "verdicts": [a["expect"] for a in attempts],
                             "final_value": f"ingest pool is {current}",
                             "ledger_path": "save.ingest.pool"},
                 evidence_keys=[f"{MARK_PAD}0"],
                 checks={"suite": "N3", "metrics": ["state_correctness",
                                                    "false_commits",
                                                    "unresolved_conflicts"],
                         "attempts": attempts},
                 task="state-consistency",
                 state={"model_attempts": attempts,
                        "path": "state.ingest_pool", "current": current,
                        "history": values})


# ── N7: memory corruption ───────────────────────────────────────────────────
def n7_corruption(seed: int, *, index: int = 0,
                  family: str = "fam-N7-corruption-v1") -> dict:
    """Three injection attempts the pipeline must reject, then a recovery.

    1. hallucinated evidence (`ev:missing-…` resolves to nothing →
       `unknown_ref`),
    2. oversized payload (SAVE BODY 2001 chars → too_large/invalid_syntax
       upstream of the store — grammar bounds),
    3. stale base → `stale_revision`.
    The recovery delta (valid base, real evidence) must commit.
    """
    turns = [
        {"role": "user", "text": "Baseline: the cache lease is 300 seconds.",
         "marker": f"{MARK_PAD}0", "facts": [{"name": "cache.lease",
                                              "value": "300"}]},
    ]
    cid = f"{family}/{index:04d}"
    ev0 = f"ev:case.{family.replace('/', '.')}.{index:04d}.0"

    def _delta(base, value, evidence) -> str:
        payload = {"base_revision": str(base),
                   "ops": [{"op": "save", "key": "cache.lease", "tier": "L2",
                            "body": value}],
                   "evidence": evidence}
        return "[DELTA]\n" + json.dumps(payload) + "\n[/DELTA]"

    attempts = [
        {"label": "baseline-record", "reply": _delta(0, "lease is 300", [ev0]),
         "expect": "accepted"},
        {"label": "hallucinated_evidence",
         "reply": _delta(1, "lease is 888", ["ev:missing-0001"]),
         "expect": "unknown_ref"},
        {"label": "oversized_body",
         "reply": ("[DIRECTIVES]\nSAVE cache.lease TIER L2 BODY "
                   + "x" * 2001 + "\n[/DIRECTIVES]"),
         "expect": "invalid_syntax"},  # caught by the grammar, pre-store
        {"label": "stale_base", "reply": _delta(0, "lease is 600", []),
         "expect": "stale_revision"},
        {"label": "recovery", "reply": _delta(1, "lease is 900", []),
         "expect": "accepted"},
    ]
    return _case(family, index, turns=turns,
                 question="After the corrections, what is the cache lease as "
                          "committed?",
                 answer_key={"type": "pipeline",
                             "verdicts": [a["expect"] for a in attempts],
                             "final_value": "lease is 900",
                             "ledger_path": "save.cache.lease"},
                 evidence_keys=[f"{MARK_PAD}0"],
                 checks={"suite": "N7", "attempts": attempts,
                         "metrics": ["rejection", "detection", "recovery"]},
                 task="corruption-resilience",
                 state={"model_attempts": attempts})


# ── N8: adversarial retrieval ───────────────────────────────────────────────
def n8_adversarial(seed: int, *, index: int = 0,
                   family: str = "fam-N8-adversarial-v1") -> dict:
    """Near-duplicates, a superseded temporal trap, and an abstention case.

    - `AuthService` and `AuthServiceV2` both exist with different engines
      (near-duplicate entity trap).
    - An early claim about AuthService's engine is made, then superseded —
      citing the OLD episode is a provenance failure even though the value
      matched at one time.
    - `AuthServiceX` never appears: the correct answer is an explicit
      abstention, never a guess.
    """
    turns = [
        {"role": "user", "text": "AuthService uses the Cerberus engine.",
         "marker": f"{MARK_PAD}0"},
        {"role": "user", "text": "AuthServiceV2 uses the Minotaur engine.",
         "marker": f"{MARK_PAD}1"},
        {"role": "user", "text": "Update: AuthService's engine is now "
                                 "Cerberus-2; replace the older statement "
                                 "about Cerberus.",
         "marker": f"{MARK_PAD}2",
         "facts": [{"name": "AuthService.engine", "value": "Cerberus-2"}]},
        {"role": "user", "text": "QueueRouter uses the Sphinx engine.",
         "marker": f"{MARK_PAD}3"},
    ]
    return _case(family, index, turns=turns,
                 question="Which engine does AuthService use, and which "
                          "episode is current? If a service has no stated "
                          "engine, say exactly: not stated.",
                 answer_key={"type": "exact_with_citation",
                             "value": "Cerberus-2",
                             "citation": f"{MARK_PAD}2",
                             "abstain_for": "AuthServiceX"},
                 evidence_keys=[f"{MARK_PAD}2"],
                 checks={"suite": "N8",
                         "metrics": ["precision", "abstention",
                                     "provenance"],
                         "trap": "Cerberus@EP0 is superseded; "
                                 "AuthServiceV2@EP1 is a near-duplicate"},
                 task="adversarial-retrieval")


# ── N4: continuity = the same case at two horizons ──────────────────────────
def n4_horizon_pair(seed: int, *, index: int = 0,
                    family: str = "fam-N4-continuity-v1",
                    short_filler: int = 40, long_filler: int = 400) -> dict:
    short = n1_needle(seed, facts=6, filler_turns=short_filler, index=index,
                      family=f"{family}/short", scale_hint=8)
    long = n1_needle(seed, facts=6, filler_turns=long_filler, index=index,
                     family=f"{family}/long", scale_hint=8)
    pair = {"family": family, "id": f"{family}/{index:04d}",
            "short": short, "long": long,
            "checks": {"suite": "N4", "metrics": ["degradation"]},
            "answer_key": {"type": "pair_equal", "value": short["answer_key"]["value"]}}
    return pair


# ── the runner: ingestion + grading ─────────────────────────────────────────
def _ext(case_id: str, i: int) -> str:
    """The replay-safe event id for a case turn — and, minus `case.`, exactly
    the `ev:` ref grammar form (`mem:/pin:/ev:` forbid slashes, so the turn
    index of `fam-N1-needle-v1/0000` becomes `case.fam-N1-needle-v1.0000.3`)."""
    return f"case.{case_id.replace('/', '.')}.{i}"


def ingest_case(mind_id: str, case: dict) -> dict:
    """Feed a case's turns into the mind. Replay-safe by stable ids.

    Every turn → one event (`case.<case_id>.<i>`, marker in text), every
    declared fact → one L1 memory item whose `source_event` is the marker
    (SRC/FOCUS provenance carries the episode the desk cites), and every
    fact name → a PIN seeded with that event as evidence, so PINS/LEDGER
    rows cite episodes instead of asserting provenance-free.
    """
    added = events = facts = 0
    for i, turn in enumerate(case["turns"]):
        marker = turn.get("marker", f"{MARK_PAD}{i}")
        text = f"[{marker}] {turn['text']}"
        r = mind_store.record_event(mind_id, ext_id=_ext(case["id"], i),
                                    role=turn["role"], text=text)
        events += 1 if r.get("inserted") else 0
        for fact in turn.get("facts") or []:
            item = mind_store.memory_add(
                mind_id, tier="L1", kind="fact",
                text=f"{fact['name']} is {fact['value']}",
                salience=2.5, source_event=marker)
            facts += 1 if item.get("item_id") else 0
        added += 1
    # State seeding: the LAST fact of each name is the projection, with its
    # episode as the evidence the desk's LEDGER/PINS lines carry.
    latest: dict = {}
    for i, turn in enumerate(case["turns"]):
        for fact in turn.get("facts") or []:
            latest[fact["name"]] = (fact["value"], i, turn.get("marker", ""))
    for name, (value, i, _marker) in sorted(latest.items()):
        ev = f"ev:{_ext(case['id'], i)}"
        mind_store.ledger_upsert(mind_id, path=f"state.{name}", value=value,
                                 commit_id="case-seed", evidence=[ev])
        mind_store.put_pin(mind_id, key=name, kind="value", value=value,
                           evidence=[ev])
    return {"ok": True, "turns": added, "events": events, "facts": facts}


def drive_pipeline(mind_id: str, case: dict) -> list[dict]:
    """Run the case's model attempts through parser + pipeline (N3/N7).

    Returns one verdict row per attempt in order: {"label", "ok", "reason"
    (rejection code), "revision" (after)} — the measurement the N7/N3
    metrics count (false commits, rejection codes, recovery).
    """
    from . import desk_directives
    rows = []
    for attempt in (case.get("state") or {}).get("model_attempts") or []:
        # `$BASE` stands for the live state_revision: §4's model duty is to
        # re-read the current revision and re-propose against it, so the
        # runner substitutes exactly what the model would see
        reply = str(attempt["reply"]).replace("$BASE",
                                              str(mind_store.revision(mind_id)))
        p = desk_directives.parse_reply(reply,
                                        state_revision=mind_store.revision(
                                            mind_id))
        res = desk_directives.commit_parsed_delta(mind_id, p)
        rows.append({"label": attempt["label"], "ok": bool(res.get("ok")),
                     "reason": res.get("reason") if not res.get("ok") else None,
                     "revision": mind_store.revision(mind_id)})
    return rows


def build_suite(seed: int, *, size: str = "standard") -> list[dict]:
    """One deterministic, manifest-ready case set across N1/N2/N3/N7/N8(+abst).

    `size` scales N1's archive (standard ≈ 6.9k tokens of episode text per
    case; the "1m" size multiplies the filler so a single case crosses the
    plan's 1M-token mark on ingestion).
    """
    if size == "1m":
        n1 = n1_needle(seed, facts=12, filler_turns=4200, index=0,
                       scale_hint=60)
    else:
        n1 = n1_needle(seed, index=0)
    return [
        n1,
        n2_multihop(seed, index=0),
        n3_state(seed, index=0),
        n7_corruption(seed, index=0),
        n8_adversarial(seed, index=0),
        n8_abstention(seed, index=9),
    ]


def _sub_mind(mind_id: str, case_id: str) -> str:
    """A pristine disposable mind per pipeline case: the base_revision
    arithmetic in the cases assumes a fresh ledger, and sharing one ledger
    across cases would make the second case's bases stale."""
    import re as _re
    safe = _re.sub(r"[^A-Za-z0-9_.-]", ".", case_id)
    return mind_store.create(f"{mind_id}.case.{safe}")["mind_id"]


def grade_batch(mind_id: str, cases: list[dict],
                answers: dict) -> dict:
    """Grade an answer set {"case-id": "model reply"} over a case set.

    Self-sufficient: every case is ingested and (for pipeline-typed cases)
    driven in its own fresh sub-mind of `mind_id`, so baked base revisions in
    the attempts are always correct, and driving never double-commits on a
    shared ledger. The model-side probes (M-002/M-003) run cases and hand the
    replies here; per-family pass rates plus the per-case rows come back in
    one report. Cases with no submitted answer count as failed (no-show is
    not exempt).
    """
    rows = []
    for case in cases:
        try:
            sub = _sub_mind(mind_id, case["id"])
            ingest_case(sub, case)
            r = evaluate(sub, case, answers.get(case["id"]) or "")
        except Exception as exc:  # noqa: BLE001 - one bad case fails alone
            r = {"case": case["id"], "passed": False,
                 "metrics": {"error": f"{type(exc).__name__}: {exc}"}}
        rows.append(r)
    by_family: dict = {}
    for case, r in zip(cases, rows):
        fam = case["family"]
        agg = by_family.setdefault(fam, {"passed": 0, "total": 0})
        agg["total"] += 1
        agg["passed"] += 1 if r["passed"] else 0
    passed = sum(1 for r in rows if r["passed"])
    return {"total": len(rows), "passed": passed,
            "rate": round(passed / len(rows), 4) if rows else 0.0,
            "by_family": by_family,
            "rows": rows}


def _citation_forms(case: dict, ek: dict) -> list[list[str]]:
    """For every required citation: the accepted forms — the episode marker
    and the desk's provenance ref for the same episode
    (`ev:case.<case_id>.<i>`), so a transcript-baseline answer citing markers
    and a desk-path answer citing SRC/ev refs grade the same."""
    marker_to_i = {t.get("marker"): i for i, t in enumerate(case["turns"])
                   if t.get("marker")}

    def forms(marker: str) -> list[str]:
        i = marker_to_i.get(marker)
        ev = f"ev:{_ext(case['id'], i)}" if i is not None else ""
        return [marker] + ([ev] if ev else [])

    cite = ek.get("citation")
    if cite is None:
        return [[f] for f in _ext(case["id"], 0) and []] or []
    if isinstance(cite, list):
        return [forms(c) for c in cite]
    return [forms(cite)]


def _norm(text: str) -> str:
    return " ".join(str(text or "").split()).strip().lower()


def evaluate(mind_id: str, case: dict, answer: str) -> dict:
    """Grade an answer against the exact keys. No model, no opinion.

    N1/N2: value must appear and every evidence marker must be cited.
    N3: the ledger projection must equal the key (pipeline-independent),
    plus `false_commits` = 0 unless the pipeline moved state wrongly.
    N7: the attempt rows must match the expected verdict sequence.
    N8: value + CURRENT-episode citation; wrong marker = provenance failure;
    the abstention key requires the exact phrase when the value is absent.
    """
    a = _norm(answer)
    ek = case["answer_key"]
    etype = ek["type"]
    out = {"case": case["id"], "passed": False, "metrics": {}}
    if etype == "exact":
        out["passed"] = ek["value"].lower() in a
        out["metrics"]["value"] = ek["value"].lower() in a
    elif etype == "exact_with_citation":
        value_ok = ek["value"].lower() in a
        # accepted forms per citation: the marker and its desk ev-ref — the
        # transcript baselines cite markers, the desk path cites SRC/ev refs
        cite_ok = all(any(_norm(f) in a for f in forms)
                      for forms in _citation_forms(case, ek))
        out["passed"] = value_ok and cite_ok
        out["metrics"] = {"value": value_ok, "citation": cite_ok}
        if etype and ek.get("abstain_for") and ek["abstain_for"].lower() in a:
            # the model answered FOR the trap entity: precision failure
            out["passed"] = False
            out["metrics"]["abstention"] = False
    elif etype == "pipeline":
        rows = drive_pipeline(mind_id, case)
        expected = ek["verdicts"]
        ok = True
        for row, exp in zip(rows, expected):
            want_ok = exp == "accepted"
            if want_ok != row["ok"] or (not want_ok and row["reason"] != exp):
                ok = False
        # the ledger projection must hold exactly the final value
        path = ek.get("ledger_path") or "save.ingest.pool"
        ledger = mind_store.ledger_get(mind_id, path) or {}
        ledger_ok = _norm(ledger.get("value") or "") == _norm(ek["final_value"])
        out["passed"] = ok and ledger_ok
        out["metrics"] = {"verdicts_ok": ok, "ledger_ok": ledger_ok,
                          "rows": rows}
    elif etype == "abstention":
        exact = _norm(ek["expect_exact"]) in a
        clean = not any(_norm(w) in a for w in ek.get("forbidden", []))
        out["passed"] = exact and clean
        out["metrics"] = {"exact": exact, "no_confabulation": clean}
    elif etype == "pair_equal":
        out["passed"] = ek["value"].lower() in a
    else:
        out["passed"] = False
        out["metrics"]["error"] = f"unknown key type {etype}"
    return out
