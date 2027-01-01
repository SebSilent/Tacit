"""Search across every session's transcript, ranked, with exact spans.

Tacit stores plain files and claims no database (`README.md:36`), so this is a
scan rather than an index: it reads the session records under `~/.tacit/sessions`
and scores them in memory. That choice buys three things an inverted index would
have cost. A deleted session cannot haunt the results, because there is no row
to forget - the file is the index and the file is gone. A search never reports a
state the transcript does not have, because it reads the transcript. And the
install keeps one less file to get out of date.

The cost is work per query, so the scan is bounded three ways: sessions read,
characters per row, and a wall clock. A search that hits a bound says so in its
own answer rather than returning a quiet partial list.

Ranking follows what a person is usually looking for: the title of a session
outranks what the agent said inside it, what the person typed outranks both, and
tool chatter is last. A quoted phrase must appear; bare terms are ANDed, and
terms that sit near each other score above terms scattered across a document.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import config

# What a field contributes when a term lands in it.
WEIGHTS = {"title": 8, "user": 5, "assistant": 3, "reason": 2, "tool": 1}
# Bounds. A session folder with 400 conversations is a normal machine; a scan
# that reads all of them in a second is fine, one that takes ten is not.
MAX_SESSIONS = 600
MAX_CHARS = 20000
TIME_BUDGET_S = 2.0
# How wide a snippet is, and how close two terms have to sit to be "together".
SNIPPET = 160
NEAR = 200

# The scan's own clock, named so a test can run a long search in no time at all
# instead of patching the `time` module every caller shares.
_clock = time.monotonic

_CACHE: dict[str, tuple[float, list]] = {}


def _terms(query: str) -> tuple[list[str], list[str]]:
    """Split a query into required phrases and bare terms, lowercased."""
    text = str(query or "")
    phrases = [p.strip().lower() for p in re.findall(r'"([^"]+)"', text) if p.strip()]
    rest = re.sub(r'"[^"]*"', " ", text)
    words = [w for w in re.findall(r"[\w.\-]{2,}", rest.lower())]
    return phrases, words


def _rows_for(rec: dict) -> list[tuple[str, str, str]]:
    """(field, text, message id) for everything a session holds."""
    out: list[tuple[str, str, str]] = []
    title = str(rec.get("title") or "")
    if title.strip():
        out.append(("title", title[:MAX_CHARS], ""))
    for m in rec.get("messages") or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("mid") or "")
        role = str(m.get("role") or "")
        body = str(m.get("content") or "")
        if body.strip():
            out.append(("user" if role == "user" else "assistant", body[:MAX_CHARS], mid))
        reason = str(m.get("reason") or "")
        if reason.strip():
            out.append(("reason", reason[:MAX_CHARS], mid))
        for t in (m.get("tools") or []):
            if not isinstance(t, dict):
                continue
            chunk = f"{t.get('name', '')} {t.get('args', '')} {t.get('result', '')}"
            if chunk.strip():
                out.append(("tool", chunk[:MAX_CHARS], mid))
    return out


def _session_rows(path: Path) -> list:
    """The searchable rows of one session, re-read only when the file changed.

    The mtime is the whole cache key, because a cached *path* is the mistake this
    project has already paid for once (`tests/helpers.py:6-27`): the path is
    resolved by the caller and the entry is keyed by its string.
    """
    key = str(path)
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return []
    hit = _CACHE.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rec, dict):
        return []
    rows = (str(rec.get("id") or path.stem), str(rec.get("title") or ""),
            str(rec.get("project") or ""), float(rec.get("updated") or 0),
            _rows_for(rec))
    if len(_CACHE) > 400:                      # a scan is not a reason to grow
        _CACHE.clear()
    _CACHE[key] = (stamp, rows)
    return rows


def _find(hay: str, needle: str) -> list[tuple[int, int]]:
    """Every occurrence of `needle` in `hay`, as exact [start, end) offsets."""
    if not needle:
        return []
    out = []
    i = hay.lower().find(needle)
    while i >= 0:
        out.append((i, i + len(needle)))
        i = hay.lower().find(needle, i + len(needle))
    return out


def _score_row(row: tuple, phrases: list[str], words: list[str]) -> tuple[float, list[dict]]:
    """Score one (field, text, mid) row. A row missing any term scores nothing."""
    low = row[1].lower()
    for phrase in phrases:
        if phrase not in low:
            return 0.0, []
    weight = WEIGHTS.get(row[0], 1)
    score = 0.0
    hits = []
    for needle in list(phrases) + list(words):
        found = _find(row[1], needle)
        if not found:
            if words:                      # bare terms are required too
                return 0.0, []
            continue
        score += weight * min(len(found), 5)
        hits.append((needle, found))
    if len(words) > 1 and hits:            # a proximity bonus, not a gate
        firsts = [h[1][0][0] for h in hits]
        if max(firsts) - min(firsts) <= NEAR:
            score *= 1.5
    return score, hits


def _snippet(text: str, hits: list[dict]) -> tuple[str, int, list[tuple[int, int]]]:
    """A window around the first hit, with spans relative to that window."""
    if not hits:
        return text[:SNIPPET], 0, []
    first = hits[0][1][0][0]
    start = max(0, first - SNIPPET // 2)
    end = min(len(text), start + SNIPPET)
    window = text[start:end]
    spans = []
    for needle, occurrences in hits:
        for a, b in occurrences:
            if b <= start or a >= end:
                continue
            spans.append((max(0, a - start), min(len(window), b - start)))
    spans.sort()
    return window, start, spans


def search(query: str, limit: int = 20, project: str | None = None) -> dict:
    """Ranked hits across every session this machine holds.

    Returns `{"ok", "hits", "scanned", "truncated", "why"}`. `why` names the bound
    that stopped the scan when one did, so a short answer can be told apart from a
    search that ran out of time.
    """
    phrases, words = _terms(query)
    if not phrases and not words:
        return {"ok": False, "error": "a search needs at least one word or a quoted phrase",
                "hits": [], "scanned": 0, "truncated": False, "why": ""}
    limit = max(1, min(100, int(limit or 20)))
    started = _clock()
    files = sorted(Path(config.SESSIONS_DIR).glob("*.json"),
                   key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    hits: list[dict] = []
    scanned = 0
    truncated = ""
    for path in files[:MAX_SESSIONS]:
        if path.name == "index.json":
            continue
        if _clock() - started > TIME_BUDGET_S:
            truncated = "time"
            break
        rows = _session_rows(path)
        if not rows:
            continue
        sid, title, proj, updated, fields = rows
        if project and proj != str(project):
            continue
        scanned += 1
        best, best_row, best_hits = 0.0, None, []
        for row in fields:
            score, row_hits = _score_row(row, phrases, words)
            if score > best:
                best, best_row, best_hits = score, row, row_hits
        if not best_row:
            continue
        text = best_row[1]
        window, offset, spans = _snippet(text, best_hits)
        hits.append({"sid": sid, "title": title, "project": proj, "updated": updated,
                     "field": best_row[0], "mid": best_row[2], "score": round(best, 2),
                     "snippet": window, "start": offset, "spans": spans})
    if len(files) > MAX_SESSIONS and not truncated:
        truncated = "sessions"
    hits.sort(key=lambda h: (-h["score"], -(h["updated"] or 0)))
    return {"ok": True, "hits": hits[:limit], "scanned": scanned,
            "truncated": bool(truncated), "why": truncated}


def as_text(res: dict, query: str) -> str:
    """One search, rendered for a model. Honest about emptiness."""
    if not res.get("ok"):
        return f"ERROR: {res.get('error') or 'the search needs a term'}"
    hits = res.get("hits") or []
    if not hits:
        # The distinction matters to the agent: an empty store and a store with
        # nothing matching are different facts about this machine.
        return (f"no session matches \"{query}\""
                + (f" (searched {res['scanned']} session(s))" if res.get("scanned")
                   else " (no sessions stored yet)"))
    lines = [f"{len(hits)} match(es) for \"{query}\""
             + (f" [scan stopped early: {res['why']}]" if res.get("truncated") else "")]
    for h in hits:
        when = time.strftime("%Y-%m-%d", time.localtime(h["updated"])) if h["updated"] else "?"
        lines.append(f"- {h['title'] or h['sid']}  ({h['sid']}, {when}, in {h['field']})")
        marked = _mark(h["snippet"], h["spans"])
        lines.append(f"    …{marked}…")
    return "\n".join(lines)


def _mark(text: str, spans: list[tuple[int, int]]) -> str:
    """Wrap each matched span so the model can see what the query actually hit."""
    out = []
    cursor = 0
    for a, b in spans:
        if a < cursor:
            continue
        out.append(text[cursor:a])
        out.append(f"[{text[a:b]}]")
        cursor = b
    out.append(text[cursor:])
    return "".join(out)


# ── the agent's tool ────────────────────────────────────────────────────────
# One read-only tool, offered only while the switch is on. Searching another
# session is a different kind of reach from searching this one: the transcripts it
# surfaces may belong to other projects, so it is off by default and the person
# turns it on deliberately (`TACIT_SESSION_SEARCH`, or the `sessionSearch` pref).
TOOL_NAME = "session_search"

_SCHEMA = {"type": "function", "function": {
    "name": TOOL_NAME,
    "description": (
        "Search every session this machine holds, not just the current one, and "
        "return ranked snippets with the matched words marked. Use it when the "
        "task refers to work the person did before - a decision, a file path, an "
        "error message - that is not in this conversation. A quoted phrase must "
        "appear verbatim; bare words are all required."),
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string"},
        "limit": {"type": "integer"},
        "project": {"type": "string",
                    "description": "restrict to sessions opened in this folder"}},
        "required": ["query"]}}}


def available() -> bool:
    try:
        return bool(config.session_search_enabled())
    except Exception:  # noqa: BLE001
        return False


def extra_schemas(readonly: bool = False) -> list[dict]:
    """The schema to append, or none.

    Read-only callers keep it: this reads stored text and changes nothing, which
    is exactly what read-only permits.
    """
    return [dict(_SCHEMA)] if available() else []


def run(args: dict, ctx: dict | None = None) -> str:
    # The switch is enforced at the call as well as at the schema, because a model
    # that remembers the name from an earlier session can still emit it.
    if not available():
        return ("ERROR: cross-session search is off; the setting is `sessionSearch` "
                "(TACIT_SESSION_SEARCH)")
    args = args or {}
    res = search(str(args.get("query") or ""), int(args.get("limit") or 20),
                 project=args.get("project") or None)
    return as_text(res, str(args.get("query") or ""))
