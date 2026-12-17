"""The Desk Compiler (H-008, BONSAI_HARNESS_AGENT_PLAN.md section 5): turn `.mind`
state + the current percept + the phase + the model profile into the bounded,
deterministic request the model receives.

The central invariant (plan section 0):

> **The context is never accumulated; it is recompiled.**

Rules this module implements and the tests pin down:

1. **Deterministic.** The same `.mind` revision + same percept + same
   phase/profile renders byte-identical output. There is no wall clock and no
   ordering that depends on one anywhere in the render: sections order by
   insertion (contract §1), rows order by their own keys, and recency rank uses
   the store's insertion order (rowid), never "seconds since now".
2. **No transcript replay.** The compiler reads only indexed stores — ledger,
   pins, memory items, scratch. Historical text enters exclusively through
   selection and expansion.
3. **Every section is independently token-accounted** (real estimates when the
   tokenizer is present, else the heuristic, flagged per row).
4. **The compiler refuses to overflow.** Total request budget = desk tokens +
   tool-schema tokens + reserved output + transport overhead + safety margin;
   above the window it raises `DeskOverflow` rather than shipping a desk that
   cannot be served.
5. **Truncation is explicit and logged.** Expansions, periphery stubs and
   scratch drop first, each into `dropped`. Ledger entries, pins and the
   percept are never silently cut: if mandatory content cannot fit, the compile
   is refused with the reason.
6. **Periphery is addressable.** Unselected memory appears as `STUB mem:<id>`
   lines so the model can FOCUS it (the needle test).
7. **Tool schemas ride the native `tools` parameter** (contract review point
   R-3): the TOOLS section names what is callable; the schemas' token cost is
   charged to the budget so it cannot disappear from accounting.
8. **Provenance rides every memory block** (`SRC <source>` line).

Transport: the desk renders as ONE system message (contract §1; the engine
folds system rows anyway — see `ai.engine.normalize_messages` — so one row is
what the wire actually sees).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from . import mind_store, tokens

# Desk v1 section order (BONSAI_DESK_V1_CONTRACT.md §1). HEADER,
# OPERATING_CONTRACT and PERCEPT are always present; other sections are
# omitted when empty.
SECTION_ORDER = ("HEADER", "OPERATING_CONTRACT", "LEDGER", "PINS",
                 "EXPANDED_MEMORY", "PERIPHERY", "TOOLS", "PERCEPT", "SCRATCH")
ALWAYS_PRESENT = ("HEADER", "OPERATING_CONTRACT", "PERCEPT")

# The frozen shared interface (BONSAI_DESK_V1_CONTRACT.md v1.0; the FROZEN
# Desk v1 @ line in the channel is the reference the model side gates on).
# A different hash here means the desk format moved — the header carries the
# desk_version, the canonical hash carries this constant, and the wire stays
# one system row.
CONTRACT_VERSION = "v1.0"
CONTRACT_HASH = "4bcd923ba5a6ff99dafad9c3ee6aa4fd799caf012333880813a54cdeb7d89458"
DESK_VERSION = "1.0"

# Frozen §2 OPERATING_CONTRACT wording — byte-stable, from the contract file.
# (< 200 words per the §2 rule; the harness STANDING remains the fallback for
# the legacy capsule path in bonsai_harness.py, not for desks.)
OPERATING_CONTRACT_V1 = (
    "You are the reasoning engine of the Bonsai desk system. The desk above is your entire\n"
    "working state for this invocation; previous transcripts are not available. Before\n"
    "answering the CURRENT OBJECTIVE: (1) treat LEDGER/PINS as current, evidence-backed state;\n"
    "(2) if a needed page is only a PERIPHERY stub, request it — do not guess its contents;\n"
    "(3) persist durable state by proposing SAVE/PIN operations, never by narrating memory;\n"
    "(4) when present, emit at most one [DIRECTIVES] block and at most one [DELTA] block per\n"
    "turn (§3 grammar) — omit both when empty; (5) cite evidence refs in state deltas; (6) if\n"
    "a proposal was rejected in LEDGER, do not repeat it unchanged — fix or withdraw it;\n"
    "(7) never claim a write succeeded before LEDGER confirms it.")

# Transport profiles. Variant A (contract §1 proposal): whole desk incl.
# PERCEPT as the one system row. Variant B: desk-minus-PERCEPT as the system
# row, PERCEPT verbatim as the leading user row. M-005 measured that the
# `ternary-bonsai-27b` chat template 500s on A (`No user query found`), so the
# profile → variant map defaults B for it; callers can override per phase.
PROFILE_VARIANTS = {"ternary-bonsai-27b": "B"}
_VARIANT_A, _VARIANT_B = "A", "B"

# Shared address grammar (contract §1): every reference the desk emits is one
# of these prefixes, so FOCUS/PIN/SAVE validation can be syntax-only.
MEM_PREFIX, PIN_PREFIX, EV_PREFIX = "mem:", "pin:", "ev:"

# Phase allocations (the plan P2 budget matrix, v1 defaults): fractions of the
# per-seat request budget that each variable section may occupy. Fixed
# sections (HEADER, contract, percept) are charged first and never trimmed;
# what remains is split by these weights, and overflow refuses rather than
# trimming the mandatory rail.
_SECTION_WEIGHTS = {
    "LEDGER": 0.30,
    "PINS": 0.15,
    "SCRATCH": 0.12,
    # expansion takes a fraction of the variable budget; the periphery seat is
    # the REMAINDER (withheld-first), not a fraction of its own — every item
    # the desk did not expand must stay addressable while anything still fits
    "EXPANDED_MEMORY": 0.25,
}

_DEFAULT_RESERVE = {"output_reserve": 1024, "request_overhead": 64,
                    "safety_margin": 256}

# The candidate scan is bounded so a 1M-token archive cannot make the compiler
# itself the bottleneck (P2 acceptance: compile WITHOUT loading the archive).
# The scan is an index read with LIMIT — the archive text never enters the
# desk beyond what the seats below select and the stub summariser clips to 48
# chars per line.
_CANDIDATE_SCAN_LIMIT = 5000


class DeskOverflow(RuntimeError):
    """The desk cannot be served inside the budget. Raised, never trimmed
    away silently: mandatory content (ledger/pins/percept) cannot fit."""


def _fold(name: str, body: str) -> str:
    return f"=== {name} ===\n{body}\n=== /{name} ==="


def _clip_lines(lines, cap, source: str) -> tuple[list, list]:
    """Keep lines until `cap` tokens are spent; returns (kept, dropped)."""
    kept, dropped, used = [], [], 0
    for line in lines:
        cost = tokens.estimate_tokens(line)
        if used + cost > cap:
            dropped.append({"section": source, "line": line[:160]})
            continue
        kept.append(line)
        used += cost
    return kept, dropped


def _tokens(text: str) -> int:
    return tokens.estimate_tokens(text)


def _summarise(text: str, width: int = 100) -> str:
    one = " ".join(str(text or "").split())
    return one[:width]


def _memory_candidates(mind_id: str) -> list[dict]:
    """All active, desk-eligible memory items in deterministic order.

    L0 rows are excluded here by design: raw episodes are DB/blob-only and are
    never replayed wholesale into context (plan memory tiers) — their indexing
    for retrieval is H-009's work. Salience first, then insertion (rowid): no
    clock is consulted, so the same database state always selects the same
    records.
    """
    with mind_store._Conn(mind_id) as con:
        rows = con.execute(
            "SELECT rowid AS ord, item_id, ts, tier, kind, text, salience,"
            " source_event, blob_hash FROM memory_items"
            " WHERE archived=0 AND tier != 'L0'"
            " ORDER BY salience DESC, ord ASC LIMIT ?",
            (_CANDIDATE_SCAN_LIMIT,)).fetchall()
    return [dict(r) for r in rows]


def _scratch(mind_id: str) -> list[tuple[str, str]]:
    # read WITHOUT the expiry sweep: an expiry passing is not a mind-state
    # change, and the desk must be a function of the database state only
    with mind_store._Conn(mind_id) as con:
        rows = con.execute("SELECT key, value FROM scratch"
                           " ORDER BY key ASC").fetchall()
    return [(r["key"], r["value"]) for r in rows]


def _expand(mind_id: str, ref: str, depth: str) -> tuple[str, str]:
    """One reference to its complete block at the requested depth (H-010 seed).

    The returned block is complete: `@<ref> DEPTH`, the provenance `SRC` line
    and the body. `mem:` expands a memory item (full = body, summary = one
    line, stub = a pointer line); `pin:` expands the exact value; unknown refs
    render a `STUBS-UNAVAILABLE` marker rather than guessing content.
    """
    if ref.startswith(MEM_PREFIX):
        with mind_store._Conn(mind_id) as con:
            row = con.execute(
                "SELECT item_id, tier, kind, text, source_event, blob_hash"
                " FROM memory_items WHERE item_id=?",
                (ref[len(MEM_PREFIX):],)).fetchone()
        if row is None:
            return f"STUBS-UNAVAILABLE {ref}", "unavailable"
        if row["tier"] == "L0":
            # raw episodes never render verbatim: the pointer says where the
            # bytes live, an expansion tool (H-010) decides what to do with it
            return (f"@{ref} DEPTH stub\n"
                    f"SRC {row['source_event'] or 'unknown'}\n"
                    f"L0 raw episode; body in blob {row['blob_hash'] or '?'}"), "L0"
        body = row["text"] if depth == "full" else _summarise(row["text"])
        if depth == "stub":
            body = f"STUB {ref} TIER {row['tier']} SUM {_summarise(row['text'])}"
        return (f"@{ref} DEPTH {depth}\nSRC {row['source_event'] or 'unknown'}\n"
                f"{body}"), row["tier"]
    if ref.startswith(PIN_PREFIX):
        for p in mind_store.get_pins(mind_id):
            if f"{PIN_PREFIX}{p['key']}" == ref:
                return (f"@{ref} DEPTH {depth}\n"
                        f"SRC pin {p['kind']} {p['key']}\n"
                        f"pin {p['key']} KIND {p['kind']} VALUE {p['value']}"), "pin"
        return f"STUBS-UNAVAILABLE {ref}", "unavailable"
    return f"STUBS-UNAVAILABLE {ref}", "unavailable"


def compile_desk(mind_id: str, task_id: str, percept: str, phase: str,
                 model_profile: str, budget, tool_schemas=None,
                 scratch_revision=None, variant: str | None = None,
                 paged=None) -> dict:
    """Compile one desk. See the module docstring for the guarantees.

    `budget` is an int (total request token ceiling — the model's real window
    by contract) or a dict overriding the reserve parts. The result carries:
    rendered (the one system message), user_message (variant B carries the
    percept here instead of a PERCEPT system section), sections, tokens,
    dropped (explicit truncation log), revision, counts, tools/reserved token
    totals, the canonical hash, and the profile/variant actually used.
    """
    reserve = dict(_DEFAULT_RESERVE)
    if isinstance(budget, dict):
        reserve.update(budget)
        window = int(reserve.pop("window", 0))
    else:
        window = int(budget)
    if window <= 0:
        raise DeskOverflow("window budget must be positive")

    revision = mind_store.revision(mind_id)
    percept = str(percept or "")
    sections: dict = {}
    dropped: list = []

    # ── HEADER (mandatory, never trimmed) ────────────────────────────────
    sections["HEADER"] = "\n".join(
        [f"session: {mind_id}", f"task: {task_id or ''}", f"phase: {phase}",
         f"model_profile: {model_profile}", f"state_revision: {revision}",
         f"desk_version: {DESK_VERSION}"])

    # ── OPERATING_CONTRACT (mandatory; frozen §2 wording) ────────────────
    sections["OPERATING_CONTRACT"] = OPERATING_CONTRACT_V1

    # ── PERCEPT (mandatory, verbatim, never paraphrased) ─────────────────
    sections["PERCEPT"] = percept

    fixed_tokens = sum(_tokens(sections[name]) for name in ALWAYS_PRESENT)
    variable_budget = max(0, window - fixed_tokens
                          - int(reserve["output_reserve"])
                          - int(reserve["request_overhead"])
                          - int(reserve["safety_margin"]))

    # ── LEDGER: the projection, path order, never silently trimmed ───────
    # Verdict lines come first (contract §4): the model reconciles its own
    # proposals before it touches anything else in this section.
    ledger_lines = []
    for v in mind_store.recent_commit_verdicts(mind_id):
        if v["kind"] == "commit":
            ledger_lines.append(f"DELTA D-{v['seq']} VERDICT accepted "
                                f"(rev {v['revision']})")
        else:
            ledger_lines.append(f"DELTA D-{v['reject_id']} VERDICT "
                                f"rejected({v['reason']}) {v['detail']}")
    ledger_rows = mind_store.ledger_all(mind_id)
    ledger_lines += [
        f"{r['path']} = {r['value']} [{r['status']}] (rev {r['revision']}"
        + (f", evidence {', '.join(json.loads(r['evidence']))}"
           if r["evidence"] and r["evidence"] != "[]" else "") + ")"
        for r in ledger_rows]
    ledger_cap = int(variable_budget * _SECTION_WEIGHTS["LEDGER"])
    kept, drop = _clip_lines(ledger_lines, ledger_cap, "LEDGER")
    dropped += drop
    if kept:
        sections["LEDGER"] = "\n".join(kept)
    if dropped and any(d["section"] == "LEDGER" for d in dropped):
        # explicit, never silent: a trimmed ledger says so in its own section
        sections["LEDGER"] = (sections.get("LEDGER", "")
                              + ("\n" if sections.get("LEDGER") else "")
                              + f"[ledger truncated: {len(drop)} line(s) dropped"
                              f" — call FOCUS led:<path> to page one back]")

    # ── PINS: exact values, key order, never silently trimmed ────────────
    pins = mind_store.get_pins(mind_id)
    pins.sort(key=lambda p: p["key"])
    pin_lines = [f"pin {p['key']} KIND {p['kind']} VALUE {p['value']}"
                 + (f" (EVIDENCE {', '.join(json.loads(p['evidence']))})"
                    if p["evidence"] != "[]" else "") for p in pins]
    pins_cap = int(variable_budget * _SECTION_WEIGHTS["PINS"])
    kept, drop = _clip_lines(pin_lines, pins_cap, "PINS")
    dropped += drop
    if kept:
        sections["PINS"] = "\n".join(kept)
    if dropped and any(d["section"] == "PINS" for d in dropped):
        sections["PINS"] = (sections.get("PINS", "")
                            + ("\n" if sections.get("PINS") else "")
                            + f"[pins truncated: {len(drop)} dropped — "
                            f"call PIN <key>]")

    # ── EXPANDED_MEMORY: top blocks by salience, every block provenanced ─
    # Allocation order (why: the needle acceptance requires that a seat that
    # ran out still leaves every unseen item ADDRESSABLE — so expansion takes
    # a fixed fraction of the variable budget and periphery gets the rest):
    #   fixed rail → ledger/pins/scratch (their weights, actual cost) →
    #   expansion seat (fraction, kept-blocks only) → periphery remainder,
    #   withheld-first, redundant-after.
    candidates = _memory_candidates(mind_id)
    expanded_cap = int(variable_budget
                       * _SECTION_WEIGHTS.get("EXPANDED_MEMORY", 0.25))
    kept_blocks, dropped_blocks = [], []
    used = 0
    # the caller may pass `paged`: (ref, depth) pairs the model explicitly
    # requested (its FOCUS/PERIPHERY paging). They expand FIRST — the model's
    # own requests outrank salience-ordered candidates — and an unresolvable
    # page becomes a STUBS-UNAVAILABLE note in the section, never a silent
    # drop. All of it inside the same budget law.
    paged_pairs = [(str(r), str(d)) for r, d in (paged or [])][:8]
    paged_unavailable = []
    for ref, depth in paged_pairs:
        block, _tier = _expand(mind_id, ref, depth or "full")
        cost = _tokens(block)
        if not block.startswith("STUBS-UNAVAILABLE") and used + cost <= expanded_cap:
            kept_blocks.append(block)
            used += cost
        elif block.startswith("STUBS-UNAVAILABLE"):
            kept_blocks.append(f"STUBS-UNAVAILABLE {ref} (paged; not found)")
            used += _tokens(f"STUBS-UNAVAILABLE {ref} (paged; not found)")
            paged_unavailable.append(ref)
        else:
            dropped_blocks.append(ref)
            _ = paged_unavailable
    for item in candidates:
        ref = f"{MEM_PREFIX}{item['item_id']}"
        block, _tier = _expand(mind_id, ref, "full")
        cost = _tokens(block)
        if used + cost <= expanded_cap:
            kept_blocks.append(block)
            used += cost
        else:
            dropped_blocks.append(ref)
    dropped += [{"section": "EXPANDED_MEMORY", "line": ref} for ref in dropped_blocks]
    if kept_blocks:
        sections["EXPANDED_MEMORY"] = "\n\n".join(kept_blocks)

    # ── PERIPHERY: addressable stubs for what was not expanded ───────────
    # The periphery seat is the remainder of the variable budget after the
    # weighted sections actually took theirs. Ordering rule: every item the
    # expansion seat withheld gets its stub FIRST — the periphery exists so
    # the model can see (and FOCUS) what the desk did not load (plan section 5,
    # property 6). Stubs for already-expanded items are redundancy and pay
    # only with what remains; if even withheld stubs cannot all fit, the
    # highest-salience withheld items win their stubs (the needle acceptance
    # checks the LOWEST-salience item, so its presence proves the floor).
    used_so_far = (sum(_tokens(sections.get(n, "")) for n in
                       ("LEDGER", "PINS", "SCRATCH") if n in sections)
                   + sum(_tokens(b) for b in kept_blocks))
    periphery_cap = max(0, variable_budget - used_so_far)

    def _stub(it: dict) -> str:
        return (f"STUB {MEM_PREFIX}{it['item_id']} TIER {it['tier']}"
                f" SUM {_summarise(it['text'], 48)}")

    expanded_ids = {b.split()[0][1:] for b in kept_blocks}  # "@mem:<id>"
    withheld = [it for it in candidates
                if f"mem:{it['item_id']}" not in expanded_ids]
    stub_lines = [_stub(it) for it in withheld] + \
                 [_stub(it) for it in candidates if f"mem:{it['item_id']}"
                  in expanded_ids]
    periphery_kept, drop = _clip_lines(stub_lines, periphery_cap, "PERIPHERY")
    dropped += drop
    if periphery_kept:
        sections["PERIPHERY"] = "\n".join(periphery_kept)
    # a clipped periphery says so; withheld refs stay in `dropped` so the
    # next desk (or a harness prefetch) can retry with a bigger budget
    clipped = [d for d in drop if d["section"] == "PERIPHERY"]
    if clipped:
        sections["PERIPHERY"] = (sections.get("PERIPHERY", "")
                                 + ("\n" if periphery_kept else "")
                                 + f"[periphery truncated: {len(clipped)} stubs "
                                 f"dropped from the tail — widen the budget]")

    # ── TOOLS: names of what is callable this phase (R-3) ────────────────
    tool_names = []
    for schema in (tool_schemas or []):
        try:
            tool_names.append(schema["function"]["name"])
        except (KeyError, TypeError):
            continue
    if tool_names:
        sections["TOOLS"] = "\n".join(f"callable: {n}" for n in sorted(tool_names))

    # ── SCRATCH: the bounded frontier, key order ─────────────────────────
    scratch_cap = int(variable_budget * _SECTION_WEIGHTS["SCRATCH"])
    scratch_lines = [f"{k}: {v}" for k, v in _scratch(mind_id)]
    kept, drop = _clip_lines(scratch_lines, scratch_cap, "SCRATCH")
    dropped += drop
    if kept:
        sections["SCRATCH"] = "\n".join(kept)
    # R-6 duty split: the model keeps SCRATCH under 1000 chars; the hard 2000
    # is the HARNESS's cap — enforced here with an explicit, logged truncation
    if len(sections.get("SCRATCH", "")) > 2000:
        over = len(sections["SCRATCH"])
        sections["SCRATCH"] = sections["SCRATCH"][:2000] + "\nSCRATCH … [truncated]"
        dropped.append({"section": "SCRATCH",
                        "line": f"{over} chars exceeded the R-6 hard cap"})

    # ── assemble + account ───────────────────────────────────────────────
    # Transport variant (contract §1): A = desk incl. PERCEPT as the one
    # system row; B = desk-minus-PERCEPT as the system row and the percept
    # verbatim as the leading user row — the llama-prism ternary-bonsai-27b
    # template refuses A outright (`No user query found`, measured M-003).
    used_variant = variant or PROFILE_VARIANTS.get(model_profile, _VARIANT_A)
    if used_variant == _VARIANT_B:
        percept_text = sections.pop("PERCEPT")
        rendered = "\n\n".join(_fold(name, sections[name])
                               for name in SECTION_ORDER if name in sections)
        user_message = percept_text
    else:
        rendered = "\n\n".join(_fold(name, sections[name])
                               for name in SECTION_ORDER if name in sections)
        user_message = ""
    section_tokens = {name: _tokens(text)
                      for name, text in sections.items()}
    desk_tokens = _tokens(rendered)
    user_tokens = tokens.estimate_tokens(user_message) if user_message else 0
    tools_tokens = tokens.estimate_tools_tokens(tool_schemas)
    reserved_total = (desk_tokens + user_tokens + tools_tokens
                      + int(reserve["output_reserve"])
                      + int(reserve["request_overhead"]))
    if reserved_total + int(reserve["safety_margin"]) > window:
        raise DeskOverflow(
            f"desk {desk_tokens}t + user {user_tokens}t + tools {tools_tokens}t "
            f"+ output {reserve['output_reserve']}t + overhead "
            f"{reserve['request_overhead']}t + margin "
            f"{reserve['safety_margin']}t exceeds window {window}")

    # ── canonical hash: the structured desk object, variant-independent ──
    # (A-A-2, binding: the hash covers content incl. contract_hash, never the
    # wire string; PERCEPT stays in `sections` for the hash even in variant B)
    hash_sections = dict(sections)
    if used_variant == _VARIANT_B:
        hash_sections["PERCEPT"] = percept_text
    canonical = json.dumps({"v": 1, "contract_hash": CONTRACT_HASH,
                            "sections": hash_sections},
                           sort_keys=True, ensure_ascii=False)
    h = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    return {
        "rendered": rendered,
        "user_message": user_message,
        "variant": used_variant,
        "sections": hash_sections,
        "tokens": {"per_section": section_tokens,
                   "desk": desk_tokens,
                   "user": user_tokens,
                   "tools": tools_tokens,
                   "output_reserve": int(reserve["output_reserve"]),
                   "request_overhead": int(reserve["request_overhead"]),
                   "safety_margin": int(reserve["safety_margin"]),
                   "reserved_total": reserved_total,
                   "window": window,
                   "window_free": max(0, window - reserved_total),
                   "exact": tokens.exact()},
        "dropped": dropped,
        "revision": revision,
        "counts": {"ledger": len(ledger_lines), "pins": len(pin_lines),
                   "memory_candidates": len(candidates),
                   "expanded": len(kept_blocks),
                   "periphery": len(periphery_kept)},
        "hash": f"desk-v1:{h}",
        "contract": {"version": CONTRACT_VERSION, "hash": CONTRACT_HASH},
        "phase": phase,
        "model_profile": model_profile,
        "task_id": task_id or "",
    }
