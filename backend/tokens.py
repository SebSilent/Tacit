"""Token accounting for Tacit.

Everything the harness injects into a prompt, the base prompt, the skill index,
tool schemas, MCP tool schemas, memory blocks, has a visible cost. This module
is the one place that estimates those costs so the UI and the agent loop agree.

No tokenizer is assumed. If ``tiktoken`` happens to be installed we use it and
report exact counts; otherwise we fall back to a conservative character
heuristic and every count is an *estimate*. Callers must never present an
estimate as exact, use :func:`label` which carries the distinction for you.
"""

from __future__ import annotations

import json
import time

# Conservative: real BPE tokenizers average ~4 chars/token on prose but fewer
# on code and JSON, so we round up rather than down.
CHARS_PER_TOKEN = 4

_ENCODER = None
_ENCODER_TRIED = False


def _encoder():
    global _ENCODER, _ENCODER_TRIED
    if not _ENCODER_TRIED:
        _ENCODER_TRIED = True
        try:
            import tiktoken  # type: ignore

            _ENCODER = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _ENCODER = None
    return _ENCODER


def exact() -> bool:
    """True when counts come from a real tokenizer rather than the heuristic."""
    return _encoder() is not None


def estimate_tokens(text) -> int:
    """Estimated tokens in ``text`` (exact if a tokenizer is available)."""
    if text is None:
        return 0
    if not isinstance(text, str):
        if isinstance(text, bool) or not text:
            return 0          # 0, False, empty containers carry no tokens
        text = str(text)
    if not text:
        return 0
    enc = _encoder()
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            pass
    return max(1, (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)


def estimate_tool_schema_tokens(tool: dict) -> int:
    """Cost of one tool definition, as it lands in the request ``tools`` array."""
    try:
        return estimate_tokens(json.dumps(tool, ensure_ascii=False))
    except Exception:
        return estimate_tokens(str(tool))


def estimate_tools_tokens(tools) -> int:
    return sum(estimate_tool_schema_tokens(t) for t in (tools or []))


def estimate_message_tokens(message: dict) -> int:
    if not isinstance(message, dict):
        return estimate_tokens(str(message))
    total = 0
    content = message.get("content")
    if isinstance(content, str):
        total += estimate_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                total += estimate_tokens(part.get("text") or "")
    for call in message.get("tool_calls") or []:
        fn = (call or {}).get("function") or {}
        total += estimate_tokens(fn.get("name") or "")
        total += estimate_tokens(fn.get("arguments") or "")
    return total + 4  # per-message envelope (role, separators)


def estimate_messages_tokens(messages) -> int:
    return sum(estimate_message_tokens(m) for m in (messages or []))


def format_token_count(n) -> str:
    """Compact human-readable count: 950, 1.2k, 18.7k, 1.4M."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "0"
    n = max(0, n)
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return f"{n / 1_000_000:.1f}M".replace(".0M", "M")


def label(n) -> str:
    """Formatted count with the estimate/exact distinction made visible."""
    return format_token_count(n) if exact() else f"~{format_token_count(n)}"


def estimate_of(text, unit: str = "tokens") -> str:
    """One-liner for logs and tool output, e.g. ``~1.2k tokens (estimate)``."""
    n = estimate_tokens(text)
    suffix = "" if exact() else " (estimate)"
    return f"{label(n)} {unit}{suffix}"


TOK_COUNT_CLI = r"/home/silent/Projects/LLM/bonsai_model/probes/tok_count.py"


def exact_for(model: str | None = None, text: str | None = None, *,
              sections: bool = False, timeout: float = 60.0) -> dict | None:
    """Exact token counts from the model's reference tokenizer (I-001).

    Shells out to the model agent's `tok_count` probe, which wraps the
    engine's own strata_tokenizer for the served pack — no estimates, no
    fallback inside the probe. Returns the parsed first entry
    `{"name","text_sha256","tokens","bytes"[,"sections"]}` or None when the
    probe is absent, unavailable, or fails (any failure means "no exact
    count now", never a number pretending to be).

    Deliberately NOT a hot-path meter: one subprocess per call plus a pack
    load. This is the acceptance-run instrument behind contract §2.1 ("token-
    counted using the best available model tokenizer"); per-invocation
    accounting stays with `account_request` and its estimates until someone
    wires this behind a batch interface.
    """
    import os
    import subprocess
    cli = os.environ.get("TACIT_TOK_COUNT_CLI", TOK_COUNT_CLI)
    if not (cli and os.path.isfile(cli) and os.access(cli, os.X_OK)):
        return None
    if text is None:
        return None
    argv = [cli]
    if sections:
        argv.append("--sections")
    if model:
        argv += ["--model", model]
    try:
        proc = subprocess.run(argv, input=str(text).encode("utf-8"),
                              capture_output=True, timeout=timeout)
        if proc.returncode != 0:
            return None
        entries = []
        for line in proc.stdout.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        for e in entries:
            if "tokens" in e:
                return e
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def account_request(messages, *, tools=None, max_tokens=None, window=0,
                    kind: str = "step", budget_chars: int = 0) -> dict:
    """The cost of ONE model request, composed before it is sent.

    This is the number budget fairness is judged on (P0.2/H-003): tokens the
    messages carried, tokens the tool schemas carried, output the turn reserved,
    and the verbatim conversation rows (assistant/tool) that rode along — which
    is the count the Bonsai desk is meant to keep near zero and a transcript
    replay drives up. `window` is the model's real context limit, so
    ``window - reserved_total`` is the margin the next output actually has.
    All figures are estimates unless ``exact`` is True (tiktoken present);
    estimates are per-text heuristics and are never provider-exact.
    """
    msgs = estimate_messages_tokens(messages)
    tks = estimate_tools_tokens(tools)
    try:
        reserve = int(max_tokens or 0)
    except (TypeError, ValueError):
        reserve = 0
    row = {
        "kind": str(kind),
        "at": round(time.time(), 3),
        "window": int(window or 0),
        "budget_chars": int(budget_chars or 0),
        "messages_tokens": int(msgs),
        "tools_tokens": int(tks),
        "output_reserve": reserve,
        "reserved_total": int(msgs + tks + reserve),
        "message_count": len(messages or []),
        "conversation_rows": sum(
            1 for m in (messages or [])
            if isinstance(m, dict) and m.get("role") in ("assistant", "tool")),
        "exact": exact(),
    }
    if row["window"]:
        row["window_free"] = max(0, row["window"] - row["reserved_total"])
    return row
