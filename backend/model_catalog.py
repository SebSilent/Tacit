"""Built-in provider and model catalog, generated from models.dev.

A model used to enter the registry by id alone, carrying zeros for its context
window, no thinking capability and no limits. The compactor then planned against
a window it did not know, the context gauge was blind, and the thinking picker
offered nothing beyond "default" until a probe was paid for. That was a blank
form filled one field at a time, when every one of those numbers is published.

The data in ``model_catalog.json`` is a generated snapshot of
https://models.dev/api.json, the same catalog the OpenCode harness reads. It is
regenerated rather than hand-edited: a number typed from memory is a number that
was true on the day it was typed, and these change monthly. The snapshot keeps
``source``, ``url`` and ``fetched`` at the top so its age is visible.

The providers are limited to endpoints this program can speak to directly over
the OpenAI-compatible or native Anthropic wire. Base URLs for the vendors whose
SDK defaults to one were checked against the vendor's own documentation on the
snapshot date, because models.dev does not store them.

This module is the fallback source for model numbers, and nowhere does it
override something the machine already knows. It is consulted in three places:

* the Providers panel offers the provider list, so adding Anthropic or DeepSeek
  is picking a name rather than remembering a base URL and an API flavour;
* a model added by name is enriched from its matching entry before it is saved;
* ``config.resolve_model`` and ``config.model_list`` fill a registry row that
  still states nothing, so a registry written before this module existed gains
  the numbers without a migration that rewrites the user's file.

Precedence is fixed in one direction: a value the provider reported, a probe
measured, or the person typed always wins. ``thinkingSource`` says where a
thinking ladder came from, and "catalog" is the published claim, distinct from
"probe" (measured) and "show" (read from the endpoint). None of the entries here
pretend to be measured.

Models are matched by id, then by a dated or tagged variant of an id, then by
the vendored id an aggregator such as OpenRouter puts in front of it.
"""

from __future__ import annotations

import json
from pathlib import Path

CATALOG_SOURCE = "catalog"
DATA_FILE = Path(__file__).with_name("model_catalog.json")

_DATA = json.loads(DATA_FILE.read_text(encoding="utf-8"))
PROVIDERS: dict[str, dict] = _DATA.get("providers") or {}
MODELS: dict[str, list[dict]] = _DATA.get("models") or {}
SOURCE = _DATA.get("source") or "models.dev"
FETCHED = _DATA.get("fetched") or ""
CATALOG_URL = _DATA.get("url") or "https://models.dev/api.json"


def _norm(value) -> str:
    """Lowercase an id and flatten the separators vendors use interchangeably.

    ``claude-sonnet-4.5``, ``claude_sonnet_4_5`` and ``qwen3:8b`` all normalize
    to the hyphen form, which is what makes a catalog id match the spellings
    providers and people actually type.
    """
    text = str(value or "").strip().lower()
    for ch in ("_", ".", " ", ":"):
        text = text.replace(ch, "-")
    return text.strip("-")


def _pid(provider_id) -> str:
    """The catalog's own spelling of a provider id.

    Model ids are matched case-insensitively and across separators; provider ids
    were matched exactly. A provider someone typed as `Alibaba` therefore never met
    the catalog's `alibaba`, every model under it kept a zero window, and a zero
    window is not a generous default: it is the 120,000-character fallback, about
    30k tokens, which folded a 1M-token model every prompt or two. The same miss
    withheld the reasoning flag and the thinking ladder, so the model was treated
    as a non-thinker as well.
    """
    text = str(provider_id or "").strip()
    if text in MODELS or text in PROVIDERS:
        return text
    # Separators as well as case: a provider typed `alibaba_coding_plan` is the
    # catalog's `alibaba-coding-plan`, and model ids have always been matched that
    # way. Without it the whole provider missed the catalog, every model under it
    # kept a zero window, and the budget fell back to about 30k tokens.
    low = _norm(text)
    for key in MODELS:
        if _norm(key) == low:
            return key
    for key in PROVIDERS:
        if _norm(key) == low:
            return key
    return text


def provider(provider_id: str | None) -> dict | None:
    """The catalog entry for a provider id, or None for one we do not know."""
    return PROVIDERS.get(_pid(provider_id))


def provider_list() -> list[dict]:
    """Providers in catalog order, each with the id the registry keys on."""
    return [{"id": pid, **dict(spec)} for pid, spec in PROVIDERS.items()]


def models_for(provider_id: str | None) -> list[dict]:
    """The catalog's model rows for one provider, in the order they were written."""
    return [dict(m) for m in MODELS.get(_pid(provider_id), [])]


def all_models(query: str | None = None) -> list[dict]:
    """Every catalog model with its provider attached, optionally filtered.

    The filter matches the id or the display name, so the settings list can be
    searched by either. It is a substring test, not a fuzzy one: a person typing
    "sonnet" wants the Sonnet rows, and nothing else is surprising.
    """
    needle = str(query or "").strip().lower()
    out = []
    for pid in MODELS:
        for m in MODELS[pid]:
            if needle and needle not in str(m.get("id", "")).lower() \
                    and needle not in str(m.get("name", "")).lower():
                continue
            out.append({"provider": pid, **dict(m)})
    return out


def _keys(row: dict) -> tuple[str, str]:
    """Both spellings of a row id: the whole thing, and its vendor-less tail.

    Aggregators list `openai/gpt-oss-120b`; a local Ollama pull is `gpt-oss:120b`
    with no vendor at all. Matching the tail as well is what lets the second find
    the first without a second copy of every number.
    """
    whole = _norm(row.get("id"))
    return whole, whole.rpartition("/")[2]


def _best(rows: list[dict], want: str) -> dict | None:
    """The row whose id matches `want` exactly, else the longest prefix match.

    Prefix matching covers dated snapshots (`claude-sonnet-4-5-20250929`) and
    Ollama tags (`qwen3:8b`, normalized to `qwen3-8b`). Ties go to the longest
    catalog id so `gpt-5-mini` is not answered by `gpt-5`.
    """
    exact = [m for m in rows if want in _keys(m)]
    if exact:
        return exact[0]
    hits = []
    for m in rows:
        for key in _keys(m):
            if key and (want.startswith(key + "-") or want.startswith(key + "/")):
                hits.append((len(key), m))
                break
    if not hits:
        return None
    return max(hits, key=lambda pair: pair[0])[1]


def find(provider_id: str | None, model_id: str | None) -> dict | None:
    """Resolve a model id to its catalog entry, following aggregator prefixes.

    Order: the provider's own rows, then an aggregator's vendored id stripped to
    its tail (`anthropic/claude-sonnet-4.5`), then any provider's rows by the id
    alone. The last step is limited to known providers: a typo in a provider name
    must not borrow another vendor's numbers just because the model id matches.
    """
    want = _norm(model_id)
    if not want:
        return None
    pid = _pid(provider_id)
    rows = MODELS.get(pid) or []
    hit = _best(rows, want)
    if hit:
        return dict(hit)
    if "/" in want:
        tail = want.rpartition("/")[2]
        hit = _best(rows, tail)
        if hit:
            return dict(hit)
        # The vendored prefix names the real vendor: try that provider first.
        vendor = want.partition("/")[0]
        hit = _best(MODELS.get(_pid(vendor)) or [], tail)
        if hit:
            return dict(hit)
        for other in MODELS.values():
            hit = _best(other, tail)
            if hit:
                return dict(hit)
    if pid not in PROVIDERS:
        return None
    for other_id, other in MODELS.items():
        if other_id == pid:
            continue
        hit = _best(other, want)
        if hit:
            return dict(hit)
    return None


def defaults_for(provider_id: str | None, model_id: str | None) -> dict:
    """A model entry shaped the way a registry row stores model config."""
    hit = find(provider_id, model_id)
    if not hit:
        return {}
    out = {
        "name": hit.get("name") or hit.get("id"),
        "contextWindow": int(hit.get("contextWindow") or 0),
        "maxTokens": int(hit.get("maxTokens") or 0),
        "reasoning": bool(hit.get("reasoning")),
    }
    values = hit.get("thinkingValues")
    if values:
        out["thinkingValues"] = list(values)
        out["thinkingDefault"] = hit.get("thinkingDefault")
        out["thinkingSource"] = CATALOG_SOURCE
        out["thinkingGraded"] = bool(hit.get("thinkingGraded"))
    return out


def enrich(provider_id: str | None, row: dict | None) -> dict:
    """Fill a registry model row from the catalog, changing nothing it states.

    A non-zero window, an explicit reasoning flag and a saved thinking ladder are
    all left exactly as they are, because each of them is either a measured fact
    or a decision the person made. Only blanks are filled.
    """
    out = dict(row or {})
    defaults = defaults_for(provider_id, out.get("id"))
    if not defaults:
        return out
    # A row with neither number came from the blank form, so its reasoning flag
    # is the form's default rather than a decision. The catalog may raise it to
    # true there; it never lowers a row that states its own numbers.
    blank = not out.get("contextWindow") and not out.get("maxTokens")
    if not out.get("contextWindow"):
        out["contextWindow"] = defaults["contextWindow"]
    if not out.get("maxTokens"):
        out["maxTokens"] = defaults["maxTokens"]
    if out.get("reasoning") is None or (blank and defaults["reasoning"]):
        out["reasoning"] = defaults["reasoning"]
    if not out.get("thinkingValues") and defaults.get("thinkingValues"):
        out["thinkingValues"] = list(defaults["thinkingValues"])
        if out.get("thinkingDefault") is None:
            out["thinkingDefault"] = defaults.get("thinkingDefault")
        out["thinkingSource"] = out.get("thinkingSource") or CATALOG_SOURCE
        out["thinkingGraded"] = bool(defaults.get("thinkingGraded"))
    return out


def add_defaults(provider_id: str | None, model_id: str) -> dict:
    """A fresh model row for a model just added, with the catalog's numbers.

    The add-model form has a reasoning checkbox ticked by default, so its false
    value carries no information and the catalog's answer wins for a known
    model. A person who really wants reasoning off for a known model edits the
    registry; the form is not evidence.
    """
    defaults = defaults_for(provider_id, model_id)
    row = {
        "id": model_id,
        "name": defaults.get("name") or model_id,
        "reasoning": bool(defaults.get("reasoning")),
        "contextWindow": int(defaults.get("contextWindow") or 0),
        "maxTokens": int(defaults.get("maxTokens") or 0),
    }
    if defaults.get("thinkingValues"):
        row["thinkingValues"] = list(defaults["thinkingValues"])
        row["thinkingDefault"] = defaults.get("thinkingDefault")
        row["thinkingSource"] = CATALOG_SOURCE
        row["thinkingGraded"] = bool(defaults.get("thinkingGraded"))
    return row