"""What a provider failure actually was, and whether sending it again can help.

`HTTP 429` is one status code covering two unrelated situations: the account is
rate limited, in which case waiting and resending is right; and the account has no
money in it, in which case resending is a delay before the same answer. Tacit's
retry ladder used to see only the number, so a spend-cap refusal burned its backoff
and then reached the person as a generic 429 - the message they got named the
symptom, not the thing they could fix.

`classify` returns a small kind, whether a resend is worth it, and one sentence for
the interface. The patterns are ported from Hermes' error classifier
(`agent/api_error_summary.py`, plus the spend-cap rows its commits added) and
extended with the shapes this harness has seen from local servers. An error that
matches nothing stays `unknown` and keeps the generic wording: inventing a category
would be a guess wearing a label.
"""

from __future__ import annotations

import re

# The kinds, in the order the checks run.
BILLING = "billing"
RATE_LIMIT = "rate_limit"
CONTEXT_LENGTH = "context_length"
AUTH = "auth"
SERVER = "server"
NETWORK = "network"
PAYLOAD = "payload"
UNKNOWN = "unknown"

KINDS = (BILLING, RATE_LIMIT, CONTEXT_LENGTH, AUTH, SERVER, NETWORK, PAYLOAD, UNKNOWN)

# What the person can act on, in one line each.
SUMMARY = {
    BILLING: "the provider refused on account limits (credit, quota or a spend cap); "
             "resending will not help until that changes",
    RATE_LIMIT: "the provider is rate limiting this key; backing off and retrying",
    CONTEXT_LENGTH: "the request is over the model's input ceiling; the transcript has to fold",
    AUTH: "the provider rejected the credentials for this endpoint",
    SERVER: "the provider failed the request on its side",
    NETWORK: "the request never reached the provider",
    PAYLOAD: "the provider rejected the request shape",
    UNKNOWN: "the provider returned an error this harness could not classify",
}

_BILLING = re.compile(
    r"insufficient (?:credit|funds|quota)|quota (?:exceeded|exhausted|reached)"
    r"|spend limit|spend-cap|billing|credit balance|payment required"
    r"|usage limit (?:reached|exceeded)|out of (?:credit|budget)|exceeded your current quota",
    re.I)
_RATE = re.compile(r"rate ?limit|too many requests|requests? per (?:minute|second|day)"
                   r"|overloaded|throttl|capacity", re.I)
_CONTEXT = re.compile(
    r"input length should be|maximum context length|prompt is too long"
    r"|context (?:window|length)|context_length_exceeded|too many tokens"
    r"|reduce your prompt|requested tokens", re.I)
_AUTH = re.compile(r"invalid api key|incorrect api key|unauthorized|authentication"
                   r"|api key (?:expired|invalid)|forbidden: .*key|no auth", re.I)
_SERVER = re.compile(r"bad gateway|service unavailable|gateway time-?out"
                     r"|internal server error|upstream (?:error|connect)", re.I)
_NETWORK = re.compile(r"connection (?:error|refused|reset|aborted)|timed out"
                      r"|reset by peer|temporarily unavailable|name or service not known"
                      r"|eof occurred|incomplete read", re.I)
_PAYLOAD = re.compile(r"unknown model|model not found|does not exist|invalid model"
                      r"|unsupported (?:parameter|tool|modalit)|field required"
                      r"|json schema|messages\.\d|extra fields|unexpected item|list should"
                      r"|required keyword|empty stream|invalid (?:request|argument)", re.I)


def classify(status: int = 0, body: str = "", message: str = "") -> dict:
    """One verdict for one failure. Text wins over status where both speak.

    Order matters: a 429 body that says *spend limit* is a billing problem wearing
    a rate-limit status, and retrying it is a waste of the person's minute.
    """
    text = f"{body or ''}\n{message or ''}"
    status = int(status or 0)
    if _BILLING.search(text) or status == 402:
        return {"kind": BILLING, "retryable": False, "summary": SUMMARY[BILLING]}
    if _CONTEXT.search(text):
        # Not a resend problem: the request has to get smaller first, which is the
        # fold's job, not the transport's.
        return {"kind": CONTEXT_LENGTH, "retryable": False, "summary": SUMMARY[CONTEXT_LENGTH]}
    if _AUTH.search(text) or status in (401, 403):
        return {"kind": AUTH, "retryable": False, "summary": SUMMARY[AUTH]}
    if _RATE.search(text) or status == 429:
        return {"kind": RATE_LIMIT, "retryable": True, "summary": SUMMARY[RATE_LIMIT]}
    if _NETWORK.search(text):
        return {"kind": NETWORK, "retryable": True, "summary": SUMMARY[NETWORK]}
    if status == 0:
        # No status and no transport phrase: this never left the harness (no
        # provider configured, no endpoint, a bad ref). Calling it a network
        # failure would send the person looking at their cable.
        return {"kind": UNKNOWN, "retryable": False, "summary": SUMMARY[UNKNOWN]}
    if _PAYLOAD.search(text) or status in (404, 405, 406, 413, 415, 422):
        return {"kind": PAYLOAD, "retryable": False, "summary": SUMMARY[PAYLOAD]}
    if _SERVER.search(text) or status in (500, 502, 503, 504, 529):
        # A 500 that says nothing else is not retried: the same body fails
        # identically, and this harness has already learned that once.
        return {"kind": SERVER, "retryable": status in (502, 503, 504, 529),
                "summary": SUMMARY[SERVER]}
    return {"kind": UNKNOWN, "retryable": False, "summary": SUMMARY[UNKNOWN]}


def describe(verdict: dict, raw: str = "") -> str:
    """The line the interface shows: the category first, then what was returned.

    The raw text is kept underneath every category, including the ones this file
    is confident about. A person pasting the line into a provider's status page, or
    into a bug report, needs the status the endpoint actually sent - the category is
    an interpretation, and an interpretation that cannot be checked is a claim.
    """
    kind = (verdict or {}).get("kind") or UNKNOWN
    summary = (verdict or {}).get("summary") or SUMMARY[UNKNOWN]
    detail = str(raw or "").strip().replace("\n", " ")
    if detail:
        return f"{kind}: {summary} - {detail[:200]}"
    return f"{kind}: {summary}"
