import json
import time
from typing import Iterator

import httpx

from .. import anthropic, config
from . import errors

REASON_KEYS = ("reasoning_content", "reasoning", "thinking")
TIMEOUT = httpx.Timeout(connect=20.0, read=900.0, write=60.0, pool=20.0)


def _temperature(model: dict | None, explicit) -> float | None:
    """Sampling temperature, in priority order: this call, the operator, the model, the default.

    None means send nothing, so the gateway picks. Kimi / Moonshot gateways manage temperature
    server-side for their thinking models, the reference client for this model family omits the
    key outright rather than sending a number. Our own default of 0.2 was measured to beat the
    vendor default on the hard set, but that arm ran while the thinking level was still being sent
    under a name the endpoint ignored, so it is not evidence about a thinking model: 0.2 stays the
    default and the omit is opt-in per model until it is measured again on a build that thinks.
    Two ways to disagree per model: a `temperature` on the model entry, or `TACIT_TEMPERATURE`
    for the whole install; both outrank the omit.
    """
    if explicit is not None:
        return float(explicit)
    if config.TEMPERATURE_SET:
        return float(config.TEMPERATURE)
    if (model or {}).get("temperature") is not None:
        return float(model["temperature"])
    if (model or {}).get("temperatureDefault") is False:
        return None
    return float(config.TEMPERATURE)


class EngineError(RuntimeError):
    """A provider failure that knows what kind it is.

    The classification happens here rather than at each raise site, because every
    site already carries the three things the classifier needs - the message, the
    status and the body - and a ladder that decided per call site would disagree
    with itself the first time someone added a seventh raise.
    """

    def __init__(self, message: str, status: int = 0, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body
        verdict = errors.classify(status, body, message)
        self.kind = verdict["kind"]
        self.retryable = bool(verdict["retryable"])
        self.summary = verdict["summary"]

    def describe(self) -> str:
        """The one line the interface shows: the category, then what came back."""
        return errors.describe({"kind": self.kind, "summary": self.summary}, str(self))


# The message-array invariant, enforced here at the transport boundary. A
# llama.cpp server running a `{%- if not loop.first %}{{- raise_exception(
# 'System message must be at the beginning.') }}` template answers HTTP 500 on
# POSITION alone: any system message at index > 0, or a second one anywhere,
# kills the whole request before the model is consulted, and the native
# Messages API takes system content only as a top-level parameter. The harness
# legitimately appends system rows mid-conversation (step guidance, task
# strips, compaction digests), so the payload is normalized here where every
# caller - turn loop, summariser, Assistant, evaluator - gets it for free,
# rather than each sender remembering.
MISPLACED_SYSTEM = "System message must be at the beginning."
_ALLOWED_ROLES = frozenset({"system", "user", "assistant", "tool"})


def normalize_messages(messages) -> list[dict]:
    """At most one system message, at index 0, every role one of the four.

    All system content is collapsed into one row at position 0: fragments keep
    their arrival order, joined with blank lines, identical fragments deduped.
    Non-system rows keep their relative order after it, tool rows included -
    the pairing between an assistant tool_calls row and its tool answers is
    untouched, because the invariant is about position, not shape. A `developer`
    row maps to `system` (the server rejects that role outright); any other
    unknown role is carried as a user turn instead of being dropped and instead
    of costing a round trip that dies at the renderer.
    """
    frags: list[str] = []
    seen: set[str] = set()
    rest: list[dict] = []
    for m in (messages or []):
        if not isinstance(m, dict):
            m = {"role": "user", "content": str(m or "")}
        role = str(m.get("role") or "").strip().lower()
        if role == "developer":
            role = "system"
        if role not in _ALLOWED_ROLES:
            role = "user"
        if role == "system":
            text = m.get("content")
            if not isinstance(text, str):
                text = str(text or "")
            text = text.strip()
            if text and text not in seen:
                seen.add(text)
                frags.append(text)
            continue
        rest.append({**m, "role": role})
    out: list[dict] = []
    if frags:
        out.append({"role": "system", "content": "\n\n".join(frags)})
    out.extend(rest)
    return out


def _pre(messages) -> list[dict]:
    """Normalize and refuse an empty array before any socket is opened."""
    out = normalize_messages(messages)
    if not out:
        raise EngineError("No messages provided.", 0, "")
    return out


def _target(ref: str | None):
    m = config.resolve_model(ref)
    if not m:
        # Say which name failed and what to do about it. Tacit will not pick a
        # model you did not: a wrong answer from a substitute is worse than no
        # answer, and a missing model is a five-second fix in Settings.
        asked = str(ref or "").strip()
        if asked:
            raise EngineError(
                f"'{asked}' is not a model you have configured, and no fallback is set "
                "for it. Pick a model for this session, or choose a fallback under "
                "Settings > General.", 0, "")
        raise EngineError("no model configured, add a provider in Settings", 0, "")
    if not m["baseUrl"]:
        raise EngineError(f"no endpoint for {m['ref']}", 0, "")
    return m


def _headers(model: dict) -> dict:
    h = {"Content-Type": "application/json"}
    if model["apiKey"]:
        h["Authorization"] = f"Bearer {model['apiKey']}"
    return h


def _payload(model: dict, messages: list[dict], stream: bool, tools=None,
             temperature=None, max_tokens=None, reasoning_effort=None) -> dict:
    body = {"model": model["model"], "messages": messages, "stream": stream}
    temp = _temperature(model, temperature)
    if temp is not None:
        body["temperature"] = temp
    budget = max_tokens if max_tokens is not None else model.get("maxTokens") or None
    if budget:
        body["max_tokens"] = int(budget)
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if stream:
        body["stream_options"] = {"include_usage": True}
    # The flag says the model thinks. The name it is sent under has to be one the
    # model actually lists, because a name it does not list is silently resolved to
    # that model's default rather than rejected. "none" is sent regardless: a model
    # that does not think ignores it, and a model that thinks by default is the only
    # kind that can be turned off this way.
    from .. import thinking
    effort = thinking.send(model, reasoning_effort)
    if effort and (model.get("reasoning") or effort == "none"):
        key = _thinking_key(model)
        # Ollama's off switch is a boolean, and it does not read the word "none".
        body[key] = False if (key == "thinking" and effort == "none") else effort
    return body


# Ollama's OpenAI-compatible endpoint ignores reasoning_effort and reads `thinking`
# instead. Measured on ollama_cloud/kimi-k2.7-code with one prompt and one shape:
# reasoning_effort=medium gave 0 reasoning characters and finish_reason=length, while
# thinking=medium gave 7,147 reasoning characters and finish_reason=stop. Same value,
# different key, opposite behaviour, so the level we pin has to be sent under the name
# the endpoint actually listens to, or every graded level is silently off.
THINKING_KEY = {"ollama", "ollama_cloud"}


def _thinking_key(model: dict) -> str:
    return "thinking" if str(model.get("provider") or "") in THINKING_KEY \
        else "reasoning_effort"


# P4.2 provider recovery: connection errors, 429 and the transient 5xx class
# (502/503/504) are retried with a short bounded backoff. These are failures of
# the transport, not of the payload, so resending is not the blind retry the
# 500-marker rule forbids. A 500 stays unconditionally un-retried here: the same
# body fails identically, and the only exception to that is the system-marker
# normalization resend below, which runs exactly once.
RETRY_ATTEMPTS = 3
RETRY_DELAYS = (0.5, 1.5)
RETRYABLE_STATUS = {429, 502, 503, 504}


def _retryable(exc: "EngineError") -> bool:
    """Whether sending this request again can buy anything.

    The verdict comes from the classifier the error already carries, so a 429
    whose body says *spend limit* is not retried just because the number is on
    the retry list. An error that arrived without a verdict (a plain RuntimeError
    from a transport, say) falls back to the status set it used to have.
    """
    verdict = getattr(exc, "retryable", None)
    if verdict is not None:
        return bool(verdict)
    status = int(getattr(exc, "status", 0) or 0)
    text = str(getattr(exc, "text", "") or "") or str(exc)
    if status == 0:
        return "connection error" in text.lower()
    return status in RETRYABLE_STATUS


def chat(messages: list[dict], *, ref: str | None = None, tools=None,
         temperature=None, max_tokens=None, reasoning_effort=None,
         timeout: float | None = None) -> dict:
    """One non-streaming call.

    ``reasoning_effort`` and ``timeout`` exist for the compaction summariser: it
    is the one call whose latency a person waits on with nothing else happening,
    so it asks the model not to think and does not wait out the full read timeout.
    A turn's own calls leave both unset and get the model's default and TIMEOUT.
    """
    model = _target(ref)
    messages = _pre(messages)
    if anthropic.flavour(model) == "anthropic":
        return _chat_anthropic(model, messages, tools, temperature, max_tokens,
                               reasoning_effort, timeout)
    url = f"{model['baseUrl']}/chat/completions"

    def _send_once(normalized: bool = False) -> dict:
        with httpx.Client(timeout=timeout or TIMEOUT) as client:
            r = client.post(url, headers=_headers(model), json=_payload(
                model, normalize_messages(messages) if normalized else messages,
                False, tools, temperature, max_tokens, reasoning_effort))
            r.raise_for_status()
            return r.json()

    for attempt in range(RETRY_ATTEMPTS):
        try:
            data = _send_once()
            break
        except httpx.HTTPStatusError as e:
            # The payload-is-at-fault marker is the one 500 that may resend, and
            # only once, because the normalizer exists for exactly this shape.
            if e.response.status_code == 500 and MISPLACED_SYSTEM in str(e.response.text or ""):
                try:
                    data = _send_once(normalized=True)
                    break
                except httpx.HTTPStatusError as e2:
                    raise EngineError(
                        f"HTTP {e2.response.status_code} after normalization: "
                        f"{e2.response.text[:400]}", e2.response.status_code,
                        e2.response.text[:400]) from e2
                except httpx.HTTPError as e2:
                    raise EngineError(f"connection error: {e2}") from e2
            err = EngineError(f"HTTP {e.response.status_code}: "
                              f"{e.response.text[:400]}",
                              e.response.status_code, e.response.text[:400])
            if attempt + 1 < RETRY_ATTEMPTS and _retryable(err):
                time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
                continue
            raise err from e
        except httpx.HTTPError as e:
            err = EngineError(f"connection error: {e}")
            if attempt + 1 < RETRY_ATTEMPTS and _retryable(err):
                time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
                continue
            raise err from e
    else:
        raise EngineError("request failed after retries", 0, "")

    try:
        choice = data["choices"][0]
        msg = choice["message"]
    except (KeyError, IndexError) as e:
        raise EngineError(f"unexpected response shape: {str(data)[:400]}") from e

    return {
        "message": msg,
        "content": msg.get("content") or "",
        "tool_calls": msg.get("tool_calls") or [],
        "finish_reason": choice.get("finish_reason") or "",
        "usage": _usage(data.get("usage")),
        "model": model,
    }


def _chat_anthropic(model: dict, messages: list[dict], tools, temperature,
                    max_tokens, reasoning_effort=None,
                    timeout: float | None = None) -> dict:
    """One non-streaming Messages API call, in the same shape `chat` returns.

    This is the path the compaction summariser uses, so a Claude user gets cached
    summaries too rather than silently falling back to a protocol the endpoint does
    not serve.
    """
    url = anthropic.endpoint(model)
    want_cache = anthropic.cache_enabled(model)
    for use_cache in ([True, False] if want_cache else [False]):
        body = anthropic.payload(model, messages, False, tools, temperature,
                                 max_tokens, reasoning_effort, cache=use_cache)
        body.pop("_cache_breakpoints", None)
        try:
            with httpx.Client(timeout=timeout or TIMEOUT) as client:
                r = client.post(url, headers=anthropic.headers(model),
                                json=anthropic.wire_body(body))
                if r.status_code >= 400:
                    text = r.text or ""
                    if use_cache and anthropic.is_cache_rejection(r.status_code, text):
                        continue          # retry once without the markers
                    raise EngineError(f"HTTP {r.status_code}: {text[:400]}",
                                      r.status_code, text[:400])
                data = r.json()
        except httpx.HTTPStatusError as e:
            raise EngineError(f"HTTP {e.response.status_code}: {e.response.text[:400]}",
                              e.response.status_code, e.response.text[:400]) from e
        except httpx.HTTPError as e:
            raise EngineError(f"connection error: {e}") from e

        text_parts, thinking_parts, calls = [], [], []
        signed = []
        for block in data.get("content") or []:
            kind = block.get("type")
            if kind == "text":
                text_parts.append(block.get("text") or "")
            elif kind in ("thinking", "redacted_thinking"):
                thinking_parts.append(block.get("thinking") or block.get("data") or "")
                # The signature rides with the block, so a tool-use continuation
                # can replay the signed thinking exactly as issued.
                if kind == "thinking" and block.get("signature"):
                    signed.append({"type": "thinking",
                                   "thinking": block.get("thinking") or "",
                                   "signature": block.get("signature")})
                elif kind == "redacted_thinking" and block.get("data"):
                    signed.append({"type": "redacted_thinking",
                                   "data": block.get("data")})
            elif kind == "tool_use":
                calls.append({"id": block.get("id") or "", "type": "function",
                              "function": {"name": block.get("name") or "",
                                           "arguments": json.dumps(block.get("input") or {})}})
        msg = {"role": "assistant", "content": "".join(text_parts)}
        if thinking_parts:
            msg["reasoning_content"] = "".join(thinking_parts)
        if signed:
            msg["thinking_blocks"] = signed
        if calls:
            msg["tool_calls"] = calls
        return {"message": msg, "content": msg["content"], "tool_calls": calls,
                "finish_reason": data.get("stop_reason") or "",
                "usage": anthropic.usage_of(data.get("usage")), "model": model}
    raise EngineError("anthropic request failed", 0, "")


def _usage(raw) -> dict:
    if not raw:
        return {"input": 0, "output": 0, "total": 0, "cache_read": 0, "cache_write": 0}
    # A turn re-sends its whole transcript on every step, so the fixed prefix and
    # everything before the last message is the same bytes each time. Whether the
    # provider actually charged for that again is the difference between a cheap
    # long session and an expensive one, and it is reported, then discarded here,
    # which is why the interface's cache figures were always blank.
    details = raw.get("prompt_tokens_details") or {}
    if not isinstance(details, dict):
        details = {}
    # ``input`` is the whole prompt, cache reads included, see
    # ``anthropic.usage_of`` for the basis this normalizes to. ``prompt_tokens``
    # already satisfies it: OpenAI's ``cached_tokens`` is a subset of that number,
    # so adding it here would bill the same bytes twice and compact too early.
    prompt = raw.get("prompt_tokens") or 0
    cache_read = (details.get("cached_tokens")
                  or raw.get("cache_read_input_tokens") or 0)
    cache_write = raw.get("cache_creation_input_tokens") or 0
    # A gateway that passes Anthropic's cache fields through an OpenAI-shaped body
    # reports them *outside* prompt_tokens. The tell is arithmetic: a subset can
    # never exceed the whole. Where it does, the cached bytes were left out of the
    # prompt count, so they are added rather than dropped, otherwise the meter
    # under-reads and the session never looks full enough to compact.
    if int(cache_read or 0) > int(prompt or 0):
        prompt = int(prompt or 0) + int(cache_read or 0) + int(cache_write or 0)
    return {
        "input": prompt,
        "output": raw.get("completion_tokens") or 0,
        "total": raw.get("total_tokens") or 0,
        # OpenAI-compatible providers report a cache read inside prompt details;
        # Anthropic-shaped ones report both directions at the top level.
        "cache_read": cache_read,
        "cache_write": cache_write,
    }


def _mark_openai_cache(body: dict) -> dict:
    """Add Anthropic-style breakpoints to an OpenAI-shaped body.

    Only for gateways that document passthrough. The stable prefix is the system
    message, so that is where the mark goes; the transcript is left alone, because a
    second mark there would be rewritten on every step and cost a cache write each
    time instead of a read.

    Returns a new body. Mutating the caller's message list would rewrite the live
    transcript the agent loop is holding, and the retry-without-markers path would
    then rebuild its "plain" request from the already-marked copy and fail again.
    """
    messages = list(body.get("messages") or [])
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "system":
            continue
        text = m.get("content")
        if isinstance(text, str) and text.strip():
            messages[i] = {**m, "content": [
                {"type": "text", "text": text,
                 "cache_control": {"type": "ephemeral"}}]}
        break
    return {**body, "messages": messages}


def _stream_anthropic(model: dict, messages: list[dict], tools, temperature,
                      max_tokens, reasoning_effort):
    """Stream one turn from the native Messages API, translated back to Tacit's events.

    A rejection of the cache markers is visible in the HTTP status line, before a
    single event has been streamed, so retrying without them is always safe: nothing
    has been yielded for the caller to see twice. Anything else is raised as itself.
    """
    url = anthropic.endpoint(model)
    want_cache = anthropic.cache_enabled(model)
    attempts = [True, False] if want_cache else [False]
    state = anthropic.StreamState()
    breakpoints = 0

    for index, use_cache in enumerate(attempts):
        body = anthropic.payload(model, messages, True, tools, temperature,
                                 max_tokens, reasoning_effort, cache=use_cache)
        breakpoints = body.pop("_cache_breakpoints", 0)
        state = anthropic.StreamState()
        rejected = False
        try:
            with httpx.Client(timeout=TIMEOUT) as client:
                with client.stream("POST", url, headers=anthropic.headers(model),
                                   json=anthropic.wire_body(body)) as r:
                    if r.status_code >= 400:
                        text = r.read().decode("utf-8", "replace")
                        if use_cache and breakpoints and anthropic.is_cache_rejection(
                                r.status_code, text):
                            rejected = True
                        else:
                            raise EngineError(f"HTTP {r.status_code}: {text[:400]}",
                                              r.status_code, text[:400])
                    else:
                        for line in r.iter_lines():
                            if not line:
                                continue
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            chunk = line[5:].strip()
                            if not chunk or chunk == "[DONE]":
                                continue
                            try:
                                ev = json.loads(chunk)
                            except json.JSONDecodeError:
                                continue
                            try:
                                yield from state.feed(ev)
                            except RuntimeError as exc:
                                raise EngineError(str(exc)) from exc
        except httpx.HTTPError as e:
            raise EngineError(f"connection error: {e}") from e
        if rejected and index + 1 < len(attempts):
            continue
        break

    calls = state.tool_calls()
    blocks = state.thinking_blocks()
    if blocks:
        yield {"type": "thinking_blocks", "blocks": blocks}
    if calls:
        yield {"type": "tool_calls", "calls": calls}
    yield {"type": "usage", "usage": state.usage}
    yield {"type": "done", "finish": state.stop_reason, "model": model,
           "cache_breakpoints": breakpoints}


def stream_chat(messages: list[dict], *, ref: str | None = None, tools=None,
                temperature=None, max_tokens=None, reasoning_effort=None) -> Iterator[dict]:
    model = _target(ref)
    messages = _pre(messages)
    if anthropic.flavour(model) == "anthropic":
        yield from _stream_anthropic(model, messages, tools, temperature,
                                     max_tokens, reasoning_effort)
        return
    url = f"{model['baseUrl']}/chat/completions"
    caching = anthropic.cache_enabled(model)
    body = _payload(model, messages, True, tools, temperature, max_tokens, reasoning_effort)
    if caching:
        body = _mark_openai_cache(body)

    # Retry only while nothing has been yielded: after the first event the round
    # is partially delivered, and a resend would replay a half-executed round
    # (P4.2). Establishment failures raise before any event, so they are safe.
    for attempt in range(RETRY_ATTEMPTS):
        started = False
        try:
            with httpx.Client(timeout=TIMEOUT) as client:
                with client.stream("POST", url, headers=_headers(model), json=body) as r:
                    if r.status_code >= 400:
                        text = r.read().decode("utf-8", "replace")
                        if caching and anthropic.is_cache_rejection(r.status_code, text):
                            # A gateway that does not implement passthrough rejects an
                            # unknown field. Retrying without the markers is the honest
                            # recovery: caching is an optimisation, not a requirement,
                            # and it must never be the reason a turn fails.
                            plain = _payload(model, messages, True, tools, temperature,
                                             max_tokens, reasoning_effort)
                            started = True
                            yield from _stream_openai(model, url, plain)
                            return
                        if r.status_code == 500 and MISPLACED_SYSTEM in text:
                            # The template invariant again, one send too late (a
                            # payload that slipped past the pre-send pass). The
                            # normalizer runs, the same request goes out exactly
                            # once more, and a second failure is surfaced with the
                            # server's answer - never looped.
                            plain = _payload(model, normalize_messages(messages), True,
                                             tools, temperature, max_tokens,
                                             reasoning_effort)
                            started = True
                            yield from _stream_openai(model, url, plain)
                            return
                        err = EngineError(f"HTTP {r.status_code}: {text[:400]}",
                                          r.status_code, text[:400])
                        if attempt + 1 < RETRY_ATTEMPTS and _retryable(err):
                            time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
                            continue
                        raise err
                    started = True
                    yield from _consume_openai_stream(r, model)
                    return
        except httpx.HTTPError as e:
            if not started and attempt + 1 < RETRY_ATTEMPTS:
                time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
                continue
            raise EngineError(f"connection error: {e}") from e
        except EngineError:
            raise
    raise EngineError("stream failed after retries", 0, "")


def _consume_openai_stream(r, model: dict | None = None):
    """Parse an OpenAI-shaped SSE stream into Tacit's events."""
    pending: dict[int, dict] = {}
    usage = None
    finish = ""
    
    # Use iter_raw for real httpx responses (handles invalid UTF-8 gracefully),
    # fall back to iter_lines for test fake responses.
    use_raw = hasattr(r, "iter_raw")
    
    if use_raw:
        # Real httpx response: read decompressed bytes and decode with error
        # handling. iter_bytes (not iter_raw) so content-encoding is honoured,
        # a gzip response iterated raw accumulates compressed bytes and only
        # becomes parseable at the very end, which reads as a stream that
        # "appears at the end only".
        buffer = b""
        for chunk in r.iter_bytes():
            buffer += chunk
            while b"\n" in buffer:
                line_bytes, buffer = buffer.split(b"\n", 1)
                try:
                    line = line_bytes.decode("utf-8", "replace").strip()
                except Exception:
                    continue
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    continue
                try:
                    ev = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if ev.get("usage"):
                    usage = ev["usage"]
                choices = ev.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
                delta = choice.get("delta") or {}
                content = delta.get("content")
                if isinstance(content, str) and content:
                    try:
                        yield {"type": "text", "delta": content}
                    except UnicodeError:
                        yield {"type": "text", "delta": content.encode("utf-8", "replace").decode("utf-8")}
                for k in REASON_KEYS:
                    val = delta.get(k)
                    if isinstance(val, str) and val:
                        try:
                            yield {"type": "reason", "delta": val}
                        except UnicodeError:
                            yield {"type": "reason", "delta": val.encode("utf-8", "replace").decode("utf-8")}
                        break
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    cur = pending.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        cur["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        cur["name"] += fn["name"]
                    if fn.get("arguments"):
                        cur["arguments"] += fn["arguments"]
    else:
        # Test fake response or other: use iter_lines
        for line in r.iter_lines():
            if not line:
                continue
            try:
                line = line.strip()
            except Exception:
                continue
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if chunk == "[DONE]":
                continue
            try:
                ev = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            if ev.get("usage"):
                usage = ev["usage"]
            choices = ev.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                try:
                    yield {"type": "text", "delta": content}
                except UnicodeError:
                    yield {"type": "text", "delta": content.encode("utf-8", "replace").decode("utf-8")}
            for k in REASON_KEYS:
                val = delta.get(k)
                if isinstance(val, str) and val:
                    try:
                        yield {"type": "reason", "delta": val}
                    except UnicodeError:
                        yield {"type": "reason", "delta": val.encode("utf-8", "replace").decode("utf-8")}
                    break
            for tc in delta.get("tool_calls") or []:
                idx = tc.get("index", 0)
                cur = pending.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    cur["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    cur["name"] += fn["name"]
                if fn.get("arguments"):
                    cur["arguments"] += fn["arguments"]
    
    if pending:
        yield {"type": "tool_calls", "calls": [
            {"id": v["id"] or f"call_{i}", "name": v["name"], "arguments": v["arguments"]}
            for i, (_, v) in enumerate(sorted(pending.items()))
        ]}
    yield {"type": "usage", "usage": _usage(usage)}
    yield {"type": "done", "finish": finish, "model": model}


def _stream_openai(model: dict, url: str, body: dict):
    """One plain OpenAI-shaped request, no cache markers."""
    try:
        with httpx.Client(timeout=TIMEOUT) as client:
            with client.stream("POST", url, headers=_headers(model), json=body) as r:
                if r.status_code >= 400:
                    text = r.read().decode("utf-8", "replace")
                    raise EngineError(f"HTTP {r.status_code}: {text[:400]}",
                                      r.status_code, text[:400])
                yield from _consume_openai_stream(r, model)
    except httpx.HTTPError as e:
        raise EngineError(f"connection error: {e}") from e


_CONTEXT_KEYS = ("contextWindow", "context_window", "context_length", "contextLength",
                 "max_model_len", "max_context_length", "max_context_tokens", "context_size",
                 "n_ctx")
_MAXTOKEN_KEYS = ("maxTokens", "max_tokens", "max_output_tokens", "max_completion_tokens")


def _meta_int(obj: dict, keys, depth: int = 0) -> int:
    """First positive integer found under any of `keys` (searching nested meta)."""
    if not isinstance(obj, dict) or depth > 2:
        return 0
    for k in keys:
        v = obj.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
        if isinstance(v, str):
            try:
                n = int(v.strip())
            except ValueError:
                continue
            if n > 0:
                return n
    for nested in ("meta", "arch", "details"):
        if isinstance(obj.get(nested), dict):
            found = _meta_int(obj[nested], keys, depth + 1)
            if found:
                return found
    return 0


def remote_model_details(base_url: str, api_key: str = "") -> list[dict]:
    """List a provider's models with whatever context window the endpoint exposes.

    OpenAI-compatible `/models` responses vary: some return bare ids, others add
    `context_length` (OpenRouter), `max_model_len` (vLLM) or similar. Where the
    endpoint says nothing, contextWindow/maxTokens are 0 and the UI stays blank.
    """
    url = f"{str(base_url).rstrip('/')}/models"
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        with httpx.Client(timeout=20.0) as client:
            r = client.get(url, headers=headers)
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPError as e:
        raise EngineError(f"probe failed: {e}") from e
    rows = data.get("data") or data.get("models") or []
    out = []
    for m in rows:
        if isinstance(m, str):
            out.append({"id": m, "contextWindow": 0, "maxTokens": 0})
        elif isinstance(m, dict):
            mid = m.get("id") or m.get("name") or ""
            if not mid:
                continue
            out.append({"id": mid,
                        "contextWindow": _meta_int(m, _CONTEXT_KEYS),
                        "maxTokens": _meta_int(m, _MAXTOKEN_KEYS)})
    return out


def remote_models(base_url: str, api_key: str = "") -> list[str]:
    return [m["id"] for m in remote_model_details(base_url, api_key)]
