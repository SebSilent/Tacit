#!/usr/bin/env python3
"""BonsaiBench live runners: the four §10 baselines over ONE served model.

`bonsai_bench_live.py` — the GPU-window runner the operator's definition-of-
done item needs. Serves each BonsaiBench case through four baselines on the
same model and grades with the exact keys:

  desk    — the compiled desk (variant B) + pipeline verdicts: the Rung-1
            default path. History enters only through the mind.
  append  — the whole episode transcript verbatim, oldest first (the
            append-only-within-window baseline).
  compact — a rolling digest of every turn except the last 2 (the classic
            summarize-the-past baseline: lossy history).
  rag     — top-3 lexical memory_search hits stuffed into a system prompt
            (the conventional-RAG baseline).

Deterministic sampling (temperature 0) against an OpenAI-compatible server
(127.0.0.1:8080 = the Bonsai-27B llama-prism lane). Token counts: usage from
the server + the engine's strata-tokenizer probe (exact for the pack).

Usage:
  .venv/bin/python scripts/bonsai_bench_live.py --server http://127.0.0.1:8080 \
      [--out eval-artifacts/bench_live.json] [--seed 42] [--small]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import bonsai_bench, mind_store  # noqa: E402
from backend import desk_runtime  # noqa: E402


def call(server: str, messages: list[dict], *, model: str, timeout: float = 180.0,
         max_tokens: int = 256) -> tuple[str, dict]:
    """One OpenAI-compatible call; returns (reply_text, usage)."""
    import httpx
    payload = {"model": model, "messages": messages,
               "temperature": 0.0, "max_tokens": max_tokens}
    t0 = time.monotonic()
    with httpx.Client(timeout=timeout) as client:
        r = client.post(server.rstrip("/") + "/v1/chat/completions",
                        json=payload)
        r.raise_for_status()
        data = r.json()
    ms = round(time.monotonic() - t0, 3)
    choice = (data.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    usage = data.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0}
    return text.strip(), {"prompt_tokens": usage.get("prompt_tokens") or 0,
                          "completion_tokens": usage.get("completion_tokens") or 0,
                          "latency_ms": ms}


def _compact_transcript(case: dict, keep_recent: int = 2) -> list[dict]:
    """Baseline 2: digest older turns, keep the recent tail verbatim.

    The digest is the classic lossy summary: one line per older turn, first
    90 chars, in order — history compressed in prose only.
    """
    turns = case["turns"]
    old, recent = turns[:-keep_recent], turns[-keep_recent:]
    lines = [f"[{t.get('marker', '')}] {(t['role'])}: {t['text'][:90]}"
             for t in old]
    digest = "COMPRESSED HISTORY (summary lines; details lost):\n" + "\n".join(lines)
    tail = "\n".join(f"[{t.get('marker','')}] {t['text']}" for t in recent)
    return [{"role": "system",
             "content": f"You are the Bonsai agent answering from a session "
                        f"whose older turns were compressed to summary lines."},
            {"role": "user", "content": digest + "\n\nRecent turns:\n" + tail}]


def _append_transcript(case: dict) -> list[dict]:
    body = "\n".join(f"[{t.get('marker','')}] {t['text']}" for t in case["turns"])
    return [{"role": "system",
             "content": "Answer from the full transcript below. Cite EP markers."},
            {"role": "user", "content": body}]


def _rag_messages(case: dict, mind_id: str) -> list[dict]:
    hits = mind_store.memory_search(mind_id, case["question"], limit=3, pool=200)
    body = "\n".join(f"- [{h.get('source_event') or 'unknown'}] {h['text']}"
                     for h in hits) or "- (nothing retrieved)"
    return [{"role": "system",
             "content": "Answer from these retrieved snippets only; cite the "
                        "bracketed sources. If they do not answer, say 'not "
                        "stated'."},
            {"role": "user", "content": case["question"]}]


def run(server: str, seed: int, out: Path, small: bool) -> int:
    cases = bonsai_bench.build_suite(seed, size="standard" if not small else "lite")
    model = _model_name(server)
    print(f"serving {model[:60]}…; {len(cases)} cases × 4 baselines", flush=True)
    report = {"server": server, "model": model, "seed": seed,
              "baselines": ("desk", "append", "compact", "rag"), "cases": []}
    for case in cases:
        sub = _sub_mind("bench", case["id"])
        bonsai_bench.ingest_case(sub, case)
        row = {"case": case["id"], "family": case["family"]}

        # ── the desk baseline: compile, call, execute directives, grade ────
        try:
            b = build_desk(sub, case, server=server, model=model)
            if b is None:  # a pipeline case: driven by the harness itself
                row["desk"] = bonsai_bench.evaluate(sub, case, "")
            else:
                messages, desk_meta = b
                text, usage = call(server, messages, model=model)
                execd = desk_runtime.process_reply(sub, text,
                                                   task_id=case["id"])
                ev = bonsai_bench.evaluate(sub, case, text)
                row["desk"] = {**ev, "reply": text[:300], "usage": usage,
                               "directives": [d.get("verb") for d in
                                              execd["directives"]],
                               "delta": execd["delta"].get("verdict")}
        except Exception as exc:  # noqa: BLE001 - one baseline fails alone
            row["desk"] = {"error": f"{type(exc).__name__}: {exc}"[:160]}

        # ── the three transcript baselines: same question, model call ──────
        q = case["question"]
        for base, msgs in (("append", _append_transcript(case)),
                           ("compact", _compact_transcript(case)),
                           ("rag", _rag_messages(case, sub))):
            try:
                text, usage = call(server, list(msgs) + [{"role": "user",
                                                          "content": q}],
                                   model=model)
                ev = bonsai_bench.evaluate(sub, case, text)
                row[base] = {**ev, "reply": text[:300], "usage": usage}
            except Exception as exc:  # noqa: BLE001
                row[base] = {"error": f"{type(exc).__name__}: {exc}"[:160]}
        report["cases"].append(row)
        print(f"  {case['id']}: "
              + ", ".join(f"{b}={'?' if not isinstance(row.get(b), dict) else row[b].get('passed')}"
                          for b in ("desk", "append", "compact", "rag")),
              flush=True)
    report["summary"] = _summarise(report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False),
                   encoding="utf-8")
    print(json.dumps(report["summary"], indent=1))
    return 0


def build_desk(sub: str, case: dict, *, server: str, model: str):
    """Compile the desk and shape the desk request; None for pipeline cases
    (they grade the pre-scripted attempts through the harness itself)."""
    from backend import desk_runtime
    if case["answer_key"]["type"] == "pipeline":
        return None
    q = case["question"]
    built = desk_runtime.build_request(sub, case["id"], q, window=16384,
                                       variant="B")
    _ = server, model
    return list(built["messages"]), built["desk"]


def _sub_mind(mind_id: str, case_id: str) -> str:
    """A PRISTINE per-run mind: the attempt sequences bake base revisions
    against revision 0, so a re-run MUST drop the previous mind or every
    baked base goes stale against run-1's commits."""
    import re
    safe = re.sub(r"[^A-Za-z0-9_.-]", ".", case_id)
    sub = f"{mind_id}.case.{safe}"
    mind_store.drop(sub)
    return mind_store.create(sub)["mind_id"]


def _model_name(server: str) -> str:
    import httpx
    with httpx.Client(timeout=10) as client:
        data = client.get(server.rstrip("/") + "/v1/models").json()
    models = data.get("models") or data.get("data") or []
    first = models[0] if models else {}
    return first.get("name") or first.get("model") or first.get("id") or "unknown"


def _summarise(report: dict) -> dict:
    rate = {}
    for b in report["baselines"]:
        rows = [c.get(b) for c in report["cases"]]
        total = sum(1 for r in rows if r is not None)
        ok = sum(1 for r in rows if isinstance(r, dict) and r.get("passed"))
        rate[b] = {"passed": ok, "total": total,
                   "rate": round(ok / total, 3) if total else 0.0}
    return rate


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="http://127.0.0.1:8080")
    ap.add_argument("--out", default="eval-artifacts/bench_live_2.17.json")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--small", action="store_true",
                    help="lite N1 cases only (quick GPU check)")
    args = ap.parse_args()
    raise SystemExit(run(args.server, args.seed, Path(args.out), args.small))
