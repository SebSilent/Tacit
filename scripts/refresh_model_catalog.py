#!/usr/bin/env python3
"""Regenerate the bundled provider and model catalog from models.dev.

`backend/model_catalog.json` is a snapshot, not a source of truth. The vendors
change context windows and add models monthly, so the file is refreshed by
running this script rather than edited by hand: a number typed from memory is a
number that was true on the day it was typed.

    python scripts/refresh_model_catalog.py            # fetch and rewrite
    python scripts/refresh_model_catalog.py --check    # fetch, report drift, write nothing

`--check` is for release hygiene and for tests that want to know whether the
snapshot is stale without touching the tree. The comparison ignores the
`fetched` date, so a fresh fetch of unchanged data is not reported as drift.

Only endpoints this program can speak to directly are kept: OpenAI-compatible
hosts, plus Anthropic's native Messages API (recognised by its base URL). For
vendors whose SDK carries a default base URL, models.dev stores none, so the
published value is in `BASE` below, checked against each vendor's own
documentation. A provider whose endpoint moves has to be fixed here, on purpose,
rather than silently inherited.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "backend" / "model_catalog.json"
SOURCE_URL = "https://models.dev/api.json"

SELECTED = [
    "openai", "anthropic", "google", "deepseek", "openrouter", "groq",
    "mistral", "xai", "togetherai", "fireworks-ai", "cerebras", "moonshotai",
    "zai", "zai-coding-plan", "alibaba", "alibaba-coding-plan",
    "alibaba-token-plan", "perplexity", "cohere", "deepinfra", "ollama-cloud",
    "lmstudio", "opencode", "meta",
]

NAME = {
    "google": "Google Gemini", "togetherai": "Together AI",
    "fireworks-ai": "Fireworks AI", "moonshotai": "Moonshot AI",
    "zai": "Z.AI", "zai-coding-plan": "Z.AI Coding Plan",
    "alibaba": "Alibaba (International)",
    "alibaba-coding-plan": "Alibaba Coding Plan",
    "alibaba-token-plan": "Alibaba Token Plan",
    "deepinfra": "DeepInfra", "lmstudio": "LM Studio",
    "opencode": "OpenCode", "meta": "Meta",
}

# models.dev omits a base URL for providers whose SDK hard-codes one. Each of
# these was checked with the vendor's own docs, then with an unauthenticated
# request: an auth challenge at `<base>/models` proves the path exists.
BASE = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    # The OpenAI-compatible surface, not the native generateContent one:
    # https://ai.google.dev/gemini-api/docs/openai
    "google": "https://generativelanguage.googleapis.com/v1beta/openai",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "xai": "https://api.x.ai/v1",
    "togetherai": "https://api.together.ai/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "perplexity": "https://api.perplexity.ai",
    # https://docs.cohere.com/docs/compatibility-api
    "cohere": "https://api.cohere.ai/compatibility/v1",
    "deepinfra": "https://api.deepinfra.com/v1/openai",
}

# Gemini is normally keyed as GEMINI_API_KEY in the docs this program follows;
# models.dev lists three spellings and this is the one the providers page fills.
ENV = {"google": "GEMINI_API_KEY"}

# Tacit's thinking vocabulary. A vendor name outside it is dropped rather than
# passed through, because a name the endpoint does not list is a silent no-op.
KNOWN = {"minimal", "low", "medium", "high", "xhigh", "max"}

# Providers whose documented reasoning surface is a budget or a boolean, with no
# named ladder. Only the ones whose mapping this program already implements get
# a ladder here: Anthropic and Gemini translate level names to budgets, and
# Cohere documents exactly none/high. Others keep their default and are left to
# the probe.
BUDGET_LADDER = {"anthropic": ["low", "medium", "high"],
                 "google": ["low", "medium", "high"],
                 "cohere": ["high"]}


def fetch(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def build(raw: dict, fetched: str) -> dict:
    providers: dict[str, dict] = {}
    models: dict[str, list[dict]] = {}
    for pid in SELECTED:
        if pid not in raw:
            raise SystemExit("models.dev no longer lists " + pid)
        v = raw[pid]
        base = str(BASE.get(pid) or v.get("api") or "").rstrip("/")
        env = ENV.get(pid) or (v.get("env") or [""])[0]
        key = "ollama_cloud" if pid == "ollama-cloud" else pid
        spec = {"name": NAME.get(pid) or v.get("name") or pid,
                "baseUrl": base, "api": "openai-completions", "env": env}
        alts = [e for e in (v.get("env") or []) if e and e != env]
        if alts:
            spec["env_alt"] = alts
        if v.get("doc"):
            spec["doc"] = v["doc"]
        providers[key] = spec

        rows = []
        for mid, m in (v.get("models") or {}).items():
            lim = m.get("limit") or {}
            ctx = int(lim.get("context") or 0)
            out = int(lim.get("output") or 0)
            outs = (m.get("modalities") or {}).get("output") or []
            if ctx <= 0 or out <= 0 or "text" not in outs:
                continue
            row = {"id": mid, "name": m.get("name") or mid,
                   "contextWindow": ctx, "maxTokens": out,
                   "reasoning": bool(m.get("reasoning"))}
            values: list = []
            off = False
            options = m.get("reasoning_options") or []
            for o in options:
                if o.get("type") != "effort":
                    continue
                for val in o.get("values") or []:
                    name = str(val).strip().lower()
                    if name in ("none", "off", "false"):
                        off = True
                    elif name in KNOWN and name not in values:
                        values.append(name)
            has_toggle = any(o.get("type") == "toggle" for o in options)
            has_budget = any(o.get("type") == "budget_tokens" for o in options)
            if not values and has_budget and pid in BUDGET_LADDER:
                values = list(BUDGET_LADDER[pid])
            if not values and has_toggle and (pid.startswith("ollama") or pid == "anthropic"):
                values = [False, True]
            if off and values and values != [False, True]:
                values = [False] + values
            if values:
                row["thinkingValues"] = values
                row["thinkingGraded"] = sum(1 for x in values if isinstance(x, str)) > 1
            rows.append(row)
        models[key] = rows

    # The local Ollama endpoint is not in models.dev because its models depend on
    # what a person pulled. It is still a provider worth offering; its models are
    # discovered from the endpoint and matched by their bare family id.
    providers["ollama"] = {"name": "Ollama (local)",
                           "baseUrl": "http://localhost:11434/v1",
                           "api": "openai-completions", "env": "",
                           "doc": "https://docs.ollama.com/"}
    models["ollama"] = []

    return {"source": "models.dev", "url": SOURCE_URL, "fetched": fetched,
            "providers": providers, "models": models}


def comparable(data: dict) -> dict:
    """The snapshot without its fetch date, for stale-detection that is not noise."""
    return {k: v for k, v in data.items() if k != "fetched"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="report whether the snapshot is stale; write nothing")
    parser.add_argument("--source", default=SOURCE_URL,
                        help="models.dev API URL, or a local copy of it")
    parser.add_argument("--fetched", default="",
                        help="date to record (default: today, ISO)")
    args = parser.parse_args(argv)

    if args.source.startswith(("http://", "https://")):
        raw = fetch(args.source)
    else:
        raw = json.loads(Path(args.source).read_text(encoding="utf-8-sig"))

    from datetime import date
    fetched = args.fetched or date.today().isoformat()
    data = build(raw, fetched)
    text = json.dumps(data, indent=1, ensure_ascii=False) + "\n"

    if args.check:
        current = json.loads(TARGET.read_text(encoding="utf-8"))
        if comparable(current) == comparable(data):
            print("catalog is current")
            return 0
        print("catalog is stale: models.dev has changes")
        return 1

    TARGET.write_text(text, encoding="utf-8")
    total = sum(len(r) for r in data["models"].values())
    print(f"wrote {TARGET} ({TARGET.stat().st_size} bytes): "
          f"{len(data['providers'])} providers, {total} models")
    return 0


if __name__ == "__main__":
    sys.exit(main())