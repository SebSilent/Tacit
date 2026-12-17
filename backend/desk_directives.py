"""Directive + commit-delta parsing (H-010): the model's output side of Desk v1.

Implements the frozen contract §3 (BONSAI_DESK_V1_CONTRACT.md @ 4bcd923b…):

    [DIRECTIVES] ... [/DIRECTIVES]   — FOCUS/PERIPHERY/DISMISS/SAVE/PIN/ASK/WAKE
    [DELTA] json [/DELTA]            — base_revision + ops + evidence

Rules (from the contract, each pinned by a test):

- **Parse to typed structures; never execute text.** Every directive becomes a
  dict with a closed `verb` and validated fields; unknown verbs and malformed
  lines are violations, not code.
- **Strict vs tolerant parsing both run, always, and both are logged.** M-003
  measured the stock model at 0/10 protocol-valid replies (9/10 unclosed
  fences) with fine semantic comprehension — so the tolerant counter must be
  able to see what the model MEANT while the strict verdict stays the law.
  That measurement surface is why neither mode is optional.
- **Bounds are enforced at parse time** (plan §2.2): directive count, payload
  lengths, closed vocabularies, reference grammar. SAVE/PIN here still create
  *proposals* — commit authority belongs to H-012.
- **WAKE is denied in v1** (capability-gated off) with the exact §4 reason.
- Duplicate requests inside one invocation dedupe (plan §2.2).

The output shape is what the commit pipeline and the trajectory record
(MANIFESTS.md §3) consume: one `Result` per directive with a stable id, the
parsed value, and an explicit ok/error verdict.
"""

from __future__ import annotations

import json
import re

from . import mind_store

# Closed vocabularies from the frozen contract §3.
DIRECTIVE_VERBS = ("FOCUS", "PERIPHERY", "DISMISS", "SAVE", "PIN", "ASK", "WAKE")
DEPTHS = ("full", "summary", "stub")
SAVE_TIERS = ("L1", "L2", "L3")
PIN_KINDS = mind_store.PIN_KINDS
DELTA_OPS = ("save", "pin", "drop_scratch")

REF_VALUE = (r"mem:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
             r"|pin:[a-z0-9][a-z0-9_.-]{0,63}"
             r"|ev:[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
DELTA_KEY = r"[a-z0-9][a-z0-9_.-]{0,63}"

_VIOLATIONS = ("unclosed_fence", "unknown_verb", "invalid_syntax",
               "too_large", "bad_ref", "bad_kind", "bad_tier",
               "bad_depth", "bad_filter", "wrong_base_revision",
               "duplicate_directive", "invalid_op", "unknown_ref",
               "duplicate_key", "invalid_delta_json", "empty_delta_ops",
               "bad_evidence")
VIOLATIONS = tuple(_VIOLATIONS)

MAX_DIRECTIVES = 24
MAX_BLOCKS = 2  # at most one [DIRECTIVES] + one [DELTA]

_DIRECTIVE_LINE = re.compile(r"^([A-Z]+)\s*(.*)$")
_DELTA_JSON = re.compile(r"^\s*\{.*\}\s*$")
_FILTER_CLAUSE = re.compile(r"^(?P<k>tier|tag|recent|query)=(?P<v>.+)$")


class Parsed:
    """The typed parse of a model reply: blocks, violations, both modes.

    `directives` — accepted directive dicts (strict), each
      {"verb", …fields, "line"}.
    `delta` — the parsed DELTA object or None.
    `violations` — every violation found, strict or tolerant:
      {"code", "detail", "line"}.
    `tolerant_directives` — directives the tolerant mode could still read from
      malformed input (e.g. an unclosed block's inner lines).
    `counts` — {blocks, directive_lines, accepted, tolerant, violations}.
    """

    def __init__(self):
        self.directives: list[dict] = []
        self.delta: dict | None = None
        self.violations: list[dict] = []
        self.tolerant_directives: list[dict] = []
        self.counts = {"blocks": 0, "directive_lines": 0, "accepted": 0,
                       "tolerant": 0, "violations": 0}

    @property
    def strict_ok(self) -> bool:
        # a block-free reply is a legal no-op (contract §3), so "strict" is
        # about violated duties, not block presence
        return not self.violations

    def summary(self) -> dict:
        return {"strict_ok": self.strict_ok,
                "accepted": len(self.directives),
                "tolerant": len(self.tolerant_directives),
                "violations": [{"code": v["code"]} for v in self.violations],
                "delta_ok": self.delta is not None}


def _viol(parsed: Parsed, code: str, detail: str, line: str = "") -> None:
    parsed.violations.append({"code": code, "detail": detail[:200],
                              "line": line[:160]})


def _fences(text: str) -> tuple[list[str], list[str]]:
    """Split the reply into block bodies (in order) and stray violations.

    Unclosed blocks (the stock model's dominant failure) return their body
    with `unclosed_fence` reported by the caller — tolerant reads proceed,
    strict fails.
    """
    bodies, stray = [], []
    tokens_re = re.compile(r"^\s*\[/?DIRECTIVES\]\s*$|^\s*\[/DELTA\]\s*$"
                           r"|^\s*\[DELTA\]\s*$")
    open_tag = None
    buf: list[str] = []
    for raw in str(text or "").splitlines():
        line = raw.rstrip()
        is_open = re.match(r"^\s*\[(DIRECTIVES|DELTA)\]\s*$", line)
        if open_tag is None:
            if is_open:
                open_tag, buf = is_open.group(1), []
                continue
            if tokens_re.match(line):
                stray.append(line.strip())
            continue
        if is_open:
            # a second open while one is already open
            _close(open_tag, buf, bodies, stray, unclosed=True)
            open_tag, buf = is_open.group(1), []
            continue
        if re.match(rf"^\s*\[/{open_tag}\]\s*$", line):
            _close(open_tag, buf, bodies, stray)
            open_tag, buf = None, []
            continue
        buf.append(line)
    if open_tag is not None:
        _close(open_tag, buf, bodies, stray, unclosed=True)
    return bodies, stray


def _close(tag: str, buf: list[str], bodies: list, stray: list,
           unclosed: bool = False) -> None:
    if unclosed:
        stray.append(f"<unclosed:[{tag}]>")
    bodies.append({"tag": tag, "lines": list(buf), "unclosed": unclosed})


def _check_ref(ref: str, parsed: Parsed, line: str) -> bool:
    if not re.fullmatch(REF_VALUE, ref):
        _viol(parsed, "bad_ref", f"ref `{ref[:60]}` not in mem:/pin:/ev: grammar",
              line)
        return False
    return True


def _parse_directive(parsed: Parsed, line: str, tolerant: bool = False) -> dict | None:
    """One directive line → typed dict | None (violation recorded)."""
    line = line.strip()
    if not line:
        return None
    m = _DIRECTIVE_LINE.match(line)
    if not m:
        _viol(parsed, "invalid_syntax", "not `<VERB> <args…>`", line)
        return None
    verb, rest = m.group(1), m.group(2).strip()
    if verb not in DIRECTIVE_VERBS:
        _viol(parsed, "unknown_verb", verb[:40], line)
        return None
    out: dict = {"verb": verb}
    try:
        if verb == "FOCUS":
            parts = rest.split()
            if len(parts) != 3 or parts[1] != "DEPTH" or parts[2] not in DEPTHS:
                raise ValueError("expected `FOCUS <ref> DEPTH full|summary|stub`")
            if not _check_ref(parts[0], parsed, line):
                return None
            out.update({"ref": parts[0], "depth": parts[2]})
        elif verb == "PERIPHERY":
            parts = rest.split()
            depth = "stub"
            if len(parts) == 3 and parts[1] == "DEPTH":
                depth = parts[2]
                parts = parts[:1]
            if len(parts) != 1 or not parts[0]:
                raise ValueError("expected `PERIPHERY <filter> [DEPTH stub|summary]`")
            if depth not in ("stub", "summary"):
                raise ValueError("PERIPHERY DEPTH is stub|summary")
            clause = _FILTER_CLAUSE.match(parts[0])
            if not clause:
                raise ValueError("filter is one clause: tier=|tag=|recent=|query=")
            key = clause.group("k")
            val = clause.group("v")
            if key == "tier" and val not in SAVE_TIERS:
                raise ValueError("tier filter is L1|L2|L3")
            if key == "recent":
                if not val.isdigit():
                    raise ValueError("recent=<k> is an integer")
            out.update({"filter": parts[0], "depth": depth})
        elif verb == "DISMISS":
            if not rest or " " in rest:
                raise ValueError("expected `DISMISS <ref>`")
            if not _check_ref(rest, parsed, line):
                return None
            out.update({"ref": rest})
        elif verb == "SAVE":
            m2 = re.match(rf"^({DELTA_KEY})\s+TIER\s+(L[123])\s+BODY\s+(.+)$",
                          rest)
            if not m2:
                raise ValueError("expected `[key] TIER L1|L2|L3 BODY <text>`")
            key, tier, body = m2.group(1), m2.group(2), m2.group(3)
            if not (1 <= len(body) <= 2000) or "\n" in body:
                raise ValueError("BODY is 1..2000 chars, no newlines")
            out.update({"key": key, "tier": tier, "body": body})
        elif verb == "PIN":
            m2 = re.match(rf"^({DELTA_KEY})\s+KIND\s+(\w+)\s+VALUE\s+(.+)$", rest)
            if not m2:
                raise ValueError("expected `[key] KIND <kind> VALUE <text>`")
            key, kind, value = m2.group(1), m2.group(2), m2.group(3)
            if kind not in PIN_KINDS:
                _viol(parsed, "bad_kind", kind[:40], line)
                return None
            if len(value) > 200:
                _viol(parsed, "too_large", f"PIN VALUE {len(value)} > 200", line)
                return None
            out.update({"key": key, "kind": kind, "value": value})
        elif verb == "ASK":
            if not rest:
                raise ValueError("expected `ASK <query>`")
            out.update({"query": rest[:500]})
        elif verb == "WAKE":
            if not rest:
                raise ValueError("expected `WAKE <engram-id>`")
            out.update({"engram_id": rest[:80],
                        "verdict": "denied",
                        "reason": "WAKE-DENIED neural-memory-unavailable-v1"})
    except ValueError as exc:
        _viol(parsed, "invalid_syntax", str(exc), line)
        return None
    return out


def _parse_delta(parsed: Parsed, lines: list[str], state_revision: int,
                 tolerant: bool = False) -> dict | None:
    body = "\n".join(lines).strip()
    if not body:
        _viol(parsed, "invalid_delta_json", "empty DELTA body")
        return None
    try:
        raw = json.loads(body)
    except json.JSONDecodeError as exc:
        _viol(parsed, "invalid_delta_json", str(exc)[:160])
        return None
    if not isinstance(raw, dict):
        _viol(parsed, "invalid_delta_json", "DELTA JSON is not an object")
        return None
    base = raw.get("base_revision")
    try:
        base_rev = int(base)
    except (TypeError, ValueError):
        _viol(parsed, "wrong_base_revision", f"non-integer `base_revision`: {base}")
        return None
    # the contract: base_revision must equal the revision the model READ in
    # this desk's HEADER (state_revision). Tolerance counts the mismatch.
    if base_rev != int(state_revision):
        _viol(parsed, "wrong_base_revision",
              f"base {base_rev} != desk state_revision {state_revision}")
    ops = raw.get("ops")
    if not isinstance(ops, list):
        _viol(parsed, "invalid_op", "`ops` must be a list")
        ops = []
    clean_ops: list[dict] = []
    seen_keys: set = set()
    for op in ops:
        if not isinstance(op, dict):
            _viol(parsed, "invalid_op", f"op not an object: {str(op)[:60]}")
            continue
        kind = op.get("op")
        if kind not in DELTA_OPS:
            _viol(parsed, "invalid_op", f"unknown op `{str(kind)[:40]}`")
            continue
        key = op.get("key")
        if not isinstance(key, str) or not re.fullmatch(DELTA_KEY, key):
            _viol(parsed, "invalid_op", f"bad key `{str(key)[:60]}`")
            continue
        if key in seen_keys:
            _viol(parsed, "duplicate_key", key)
            continue
        seen_keys.add(key)
        copy = dict(op)
        if kind == "save":
            if op.get("tier") not in SAVE_TIERS:
                _viol(parsed, "bad_tier", str(op.get("tier"))[:40])
                continue
            if not (isinstance(op.get("body"), str)
                    and 1 <= len(op["body"]) <= 2000):
                _viol(parsed, "too_large", "save body must be 1..2000 chars")
                continue
            copy["body"] = copy["body"]
        elif kind == "pin":
            if op.get("kind") not in PIN_KINDS:
                _viol(parsed, "bad_kind", str(op.get("kind"))[:40])
                continue
            value = op.get("value")
            if not isinstance(value, str) or not value.strip():
                _viol(parsed, "invalid_op", "pin value required")
                continue
            if len(value) > 200:
                _viol(parsed, "too_large", f"pin value {len(value)} > 200")
                continue
        clean_ops.append(copy)
    evidence = raw.get("evidence")
    clean_ev: list[str] = []
    if evidence is not None:
        if not isinstance(evidence, list):
            _viol(parsed, "bad_evidence", "evidence must be a list of refs")
        else:
            for e in evidence:
                if isinstance(e, str) and re.fullmatch(REF_VALUE, e):
                    clean_ev.append(e)
                else:
                    _viol(parsed, "bad_evidence", str(e)[:60])
    if not ops:
        _viol(parsed, "empty_delta_ops", "a DELTA arrived with no ops")
    out = {"base_revision": base_rev, "ops": clean_ops,
           "evidence": clean_ev,
           "ok": not any(v["code"] in ("invalid_op", "duplicate_key",
                                       "bad_kind", "bad_tier", "bad_evidence",
                                       "too_large", "invalid_delta_json")
                         for v in parsed.violations)}
    return out


def parse_reply(text: str, *, state_revision: int = 0) -> Parsed:
    """Full parse of a model reply under the frozen §3 grammar.

    `state_revision` is what this desk's HEADER declared; the strict rule is
    base_revision == state_revision (mismatch is a counted violation — the
    model must re-read and re-propose, per §4's model obligations).
    """
    parsed = Parsed()
    bodies, stray = _fences(text)
    seen: dict = {}
    for body in bodies:
        parsed.counts["blocks"] += 1
        if body["tag"] == "DIRECTIVES":
            for line in body["lines"]:
                parsed.counts["directive_lines"] += 1
                d = _parse_directive(parsed, line)
                if body["unclosed"]:
                    # strict law: an unclosed block is invalid → nothing in it
                    # executes. The tolerant counter still records what the
                    # model MEANT, which is the pre/post-C1 measurement the
                    # M-003 probe data hinges on. Failures were counted above.
                    if d is not None and json.dumps(
                            d, sort_keys=True, ensure_ascii=False) not in seen:
                        seen[json.dumps(d, sort_keys=True,
                                        ensure_ascii=False)] = True
                        parsed.tolerant_directives.append(d)
                    continue
                if d is None:
                    continue
                key = json.dumps(d, sort_keys=True, ensure_ascii=False)
                if key in seen:
                    _viol(parsed, "duplicate_directive",
                          f"{d['verb']} duplicated in this reply", line)
                    continue
                seen[key] = True
                if len(parsed.directives) >= MAX_DIRECTIVES:
                    _viol(parsed, "too_large",
                          f"more than {MAX_DIRECTIVES} directives")
                    continue
                parsed.directives.append(d)
        elif body["tag"] == "DELTA":
            if parsed.delta is not None:
                _viol(parsed, "invalid_syntax", "second [DELTA] block")
                continue
            parsed.delta = _parse_delta(parsed, body["lines"], state_revision)
        if body["unclosed"]:
            _viol(parsed, "unclosed_fence", f"[{body['tag']}] never closed")
    # A reply with no blocks is a LEGAL no-op (contract §3 "omit when empty"):
    # nothing was omitted that was promised, so no violation is counted.
    if parsed.counts["blocks"] > MAX_BLOCKS:
        _viol(parsed, "too_large", "more than one [DELTA] or [DIRECTIVES]")
    parsed.counts["accepted"] = len(parsed.directives)
    parsed.counts["tolerant"] = len(parsed.tolerant_directives)
    parsed.counts["violations"] = len(parsed.violations)
    return parsed


# ── the commit pipeline boundary (H-012): parse verdict → store verdict ─────
def commit_parsed_delta(mind_id: str, parsed: Parsed,
                        proposed_by: str = "model") -> dict:
    """Apply a parsed [DELTA] through the store's pipeline, or file the parse
    failure itself as a rejection so the next desk shows a VERDICT either way.

    Omitting the block is LEGAL (contract §3 "omit when empty") and files
    nothing: a rejection is for a violated duty (malformed/invalid delta),
    never for an honest no-op. D-numbering is harness-owned: the model never
    names D ids; `commits.seq` is the number (D-<seq>) every verdict line
    and every manifest cite.
    """
    if parsed.delta is None:
        if parsed.violations:
            codes = sorted({v["code"] for v in parsed.violations})
            mind_store.record_rejection(
                mind_id, reject_id=mind_store.new_id("rej"),
                reason=codes[0], detail="; ".join(codes),
                delta=None, proposed_by=proposed_by)
            return {"ok": False, "verdict": "rejected", "reason": codes[0],
                    "detail": "; ".join(codes)}
        return {"ok": None, "verdict": "none",
                "reason": "no delta block in reply"}
    if not parsed.delta.get("ok"):
        codes = sorted({v["code"] for v in parsed.violations})
        detail = ("; ".join(codes) or "invalid delta")
        mind_store.record_rejection(
            mind_id, reject_id=mind_store.new_id("rej"),
            reason=codes[0] if codes else "invalid_op",
            detail=detail, delta=parsed.delta, proposed_by=proposed_by)
        return {"ok": False, "verdict": "rejected", "reason":
                codes[0] if codes else "invalid_op", "detail": detail}
    return mind_store.apply_commit(
        mind_id, commit_id=mind_store.new_id("d"),
        delta={"ops": parsed.delta["ops"],
               "evidence": parsed.delta.get("evidence") or []},
        base_revision=parsed.delta["base_revision"],
        proposed_by=proposed_by)


# ── reference expansion (the FOCUS/PERIPHERY engine; contract §4) ───────────
def expand_ref(mind_id: str, ref: str, depth: str = "full") -> tuple[str, str, bool]:
    """Resolve `mem:`/`pin:` refs. Returns (block, tier, available).

    Delegates to desk_compiler's `_expand` when available (single source of
    truth for block formatting); unknown/unsafe refs are DENIED with the
    contract's `FOCUS-DENIED <ref> <reason>` form, not guessed.
    """
    from . import desk_compiler
    if not re.fullmatch(REF_VALUE, ref):
        return f"FOCUS-DENIED {ref} bad_ref", "denied", False
    if ref.startswith("ev:"):
        return f"FOCUS-DENIED {ref} evidence-refs-resolve-through-SRC-lines", \
            "denied", False
    block, tier = desk_compiler._expand(mind_id, ref, depth)
    available = not block.startswith("STUBS-UNAVAILABLE")
    return block, tier, available


def expand_periphery(mind_id: str, filt: str, depth: str = "stub",
                     limit: int = 12) -> list[str]:
    """`PERIPHERY <filter>` — a bounded stub listing by clause (contract §3).

    One clause or an AND of two (`tier=L1&query=pool`). The candidate pool is
    the compiler's (bounded scan), the semantics per clause are fixed, and the
    result is capped by `limit` either way. `depth=full` returns whole blocks
    (FOCUS-grade); `depth=stub` returns one-line stubs.
    """
    from . import desk_compiler

    def _select(clause: str) -> list[dict]:
        m = _FILTER_CLAUSE.match(clause)
        if not m:
            return []
        k, v = m.group("k"), m.group("v").strip()
        if k == "tier":
            return [r for r in desk_compiler._memory_candidates(mind_id)
                    if r["tier"] == v]
        if k == "recent":
            k_n = int(v) if v.isdigit() else limit
            rows = desk_compiler._memory_candidates(mind_id)
            return sorted(rows, key=lambda r: -r["ord"])[:k_n]
        if k == "query":
            direct = [r for r in desk_compiler._memory_candidates(mind_id)
                      if v.lower() in (r["text"] or "").lower()]
            return direct or mind_store.memory_search(mind_id, v, limit=limit)
        return []  # tag= needs the relations API; empty until H-006 links it

    chosen = [_select(c.strip()) for c in filt.split("&")
              if c.strip() and len(filt.split("&")) <= 2]
    rows = []
    if chosen:
        inter = {r["item_id"] for r in chosen[0]}
        for sel in chosen[1:]:
            inter &= {r["item_id"] for r in sel}
        seen_ids: set = set()
        for sel in chosen:
            for r in sel:
                if r["item_id"] in inter and r["item_id"] not in seen_ids:
                    seen_ids.add(r["item_id"])
                    rows.append(r)
    out: list[str] = []
    seen: set = set()
    for r in rows:
        if len(out) >= limit:
            break
        ref = f"mem:{r['item_id']}"
        if ref in seen:
            continue
        seen.add(ref)
        if depth == "full":
            block, _t, _a = expand_ref(mind_id, ref, "full")
            out.append(block)
        else:
            out.append(f"STUB {ref} TIER {r['tier']} "
                       f"SUM {desk_compiler._summarise(r['text'], 48)}")
    return out
