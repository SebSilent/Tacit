"""Scheduled tasks: an instruction delivered at a time, or on a rule.

Tacit has no cron and wants none of its sharp edges. This is one JSON file, one
daemon thread, and a deliberate subset of RFC 5545's recurrence rules: `DTSTART`
plus `RRULE` with `FREQ`, `INTERVAL`, `BYDAY`, `COUNT` and `UNTIL`. Anything
outside that subset is refused when the task is created, never discovered when it
is due - a rule that silently stops matching is the worst failure a scheduler can
have, because the person finds out on the day the reminder did not arrive.

Three rules shape the rest:

- **A restart delivers once, not retroactively.** Missed occurrences collapse to
  the latest one and the schedule resumes from now. A laptop closed over a weekend
  owes one message, not forty.
- **Delivery goes through the session's own front door.** A busy session takes the
  message into the prompt queue (Phase 1) rather than starting a second turn; an
  idle one starts a turn. Either way one session runs one turn.
- **Nothing runs that the person has not consented to.** The agent can offer a
  task, and the first creation ends the turn with a question instead of writing
  the file. The consent is a pref, remembered, and revocable from the panel.

Off by default: `TACIT_SCHEDULE` or the `schedule` pref. With it off there is no
thread, no schemas and no file.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta

from . import config

_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_STOP = threading.Event()
_LOOP = None                      # the server's event loop, handed over at start

# How often the thread looks. Twenty seconds is coarse enough to be free and
# fine enough that "at 09:00" means the same minute.
TICK_SECONDS_DEFAULT = 20
# Deliveries per task per tick, so a pathological rule cannot flood a session.
MAX_CATCHUP = 1

FREQS = ("MINUTELY", "HOURLY", "DAILY", "WEEKLY", "MONTHLY")
# The weekday letters are LLM's Monday-first pair, kept as RFC 5545 names.
WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


# ── the store ─────────────────────────────────────────────────────────────
def _read_raw() -> dict:
    try:
        rows = json.loads(config.SCHEDULE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"tasks": []}
    if not isinstance(rows, dict) or not isinstance(rows.get("tasks"), list):
        return {"tasks": []}
    return {"tasks": [t for t in rows["tasks"] if isinstance(t, dict) and t.get("id")]}


def _write_raw(doc: dict) -> None:
    path = config.SCHEDULE_FILE
    if not doc.get("tasks"):
        # An empty schedule is no file, the same rule the prompt queue follows.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os_replace(tmp, path)


def os_replace(src, dst) -> None:
    import os
    os.replace(src, dst)


def tasks() -> list[dict]:
    """Every task, in creation order, as copies."""
    with _LOCK:
        return [dict(t) for t in _read_raw()["tasks"]]


def get(task_id: str) -> dict | None:
    wanted = str(task_id or "")
    return next((t for t in tasks() if t["id"] == wanted), None)


def _save(task: dict) -> dict:
    with _LOCK:
        doc = _read_raw()
        rows = doc["tasks"]
        for i, t in enumerate(rows):
            if t.get("id") == task["id"]:
                rows[i] = task
                break
        else:
            rows.append(task)
        _write_raw({"tasks": rows})
    return dict(task)


def remove(task_id: str) -> bool:
    wanted = str(task_id or "")
    with _LOCK:
        doc = _read_raw()
        keep = [t for t in doc["tasks"] if t.get("id") != wanted]
        if len(keep) == len(doc["tasks"]):
            return False
        _write_raw({"tasks": keep})
    return True


# ── the rule subset ───────────────────────────────────────────────────────
def parse_when(text: str) -> datetime | None:
    """An ISO local datetime or date, or None. No timezone arithmetic anywhere."""
    s = str(text or "").strip().replace(" ", "T")
    if not s:
        return None
    try:
        if len(s) == 10:
            return datetime.combine(date.fromisoformat(s), datetime.min.time())
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def parse_rrule(text: str) -> tuple[dict | None, str]:
    """Validate one RRULE line. Returns (rule, error).

    Refusing here is the whole point: a rule this file cannot compute must never
    be stored and then quietly never fire.
    """
    s = str(text or "").strip().upper()
    if not s.startswith("RRULE:"):
        return None, "the rule must start with RRULE:"
    rule: dict = {"FREQ": "", "INTERVAL": 1, "BYDAY": [], "COUNT": 0, "UNTIL": None}
    for part in s[len("RRULE:"):].split(";"):
        if not part.strip():
            continue
        if "=" not in part:
            return None, f"not a key=value pair: {part}"
        key, value = part.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key == "FREQ":
            if value not in FREQS:
                return None, f"FREQ={value} is outside what Tacit computes ({', '.join(FREQS)})"
            rule["FREQ"] = value
        elif key == "INTERVAL":
            try:
                rule["INTERVAL"] = max(1, int(value))
            except ValueError:
                return None, f"INTERVAL={value} is not a whole number"
        elif key == "BYDAY":
            days = [d.strip() for d in value.split(",") if d.strip()]
            bad = [d for d in days if d not in WEEKDAYS]
            if bad:
                return None, f"BYDAY names unknown days: {', '.join(bad)}"
            rule["BYDAY"] = days
        elif key == "COUNT":
            try:
                rule["COUNT"] = max(0, int(value))
            except ValueError:
                return None, f"COUNT={value} is not a whole number"
        elif key == "UNTIL":
            until = parse_when(value.replace("Z", ""))
            if until is None:
                return None, f"UNTIL={value} is not an ISO date or datetime"
            rule["UNTIL"] = until.isoformat()
        else:
            return None, f"{key} is outside Tacit's rule subset"
    if not rule["FREQ"]:
        return None, "RRULE needs FREQ"
    if rule["FREQ"] == "WEEKLY" and not rule["BYDAY"]:
        return None, "FREQ=WEEKLY needs BYDAY, or the weekday it repeats on is a guess"
    return rule, ""


def next_after(task: dict, when: datetime) -> datetime | None:
    """The first occurrence strictly after `when`, or None when the rule is done."""
    rule = task.get("rule") or {}
    start = parse_when(task.get("dtstart") or "")
    if not rule.get("FREQ") or start is None:
        return None
    until = parse_when(rule.get("UNTIL") or "")
    interval = int(rule.get("INTERVAL") or 1)
    freq = rule["FREQ"]
    runs = int(task.get("runs") or 0)
    count = int(rule.get("COUNT") or 0)

    step = {"MINUTELY": timedelta(minutes=interval),
            "HOURLY": timedelta(hours=interval),
            "DAILY": timedelta(days=interval),
            "WEEKLY": timedelta(weeks=interval),
            "MONTHLY": None}[freq]

    cand = start
    if freq == "MONTHLY":
        # Month arithmetic by stepping, because "the 31st" does not exist every
        # month and a rule that skips a month silently is the failure this file
        # refuses to have.
        cand = _next_monthly(start, interval, when)
    elif freq == "WEEKLY":
        cand = _next_weekly(start, interval, [WEEKDAYS[d] for d in rule.get("BYDAY") or []], when)
    else:
        if cand <= when:
            n = int((when - cand) / step) + 1
            cand = start + step * n
    if until and cand > until:
        return None
    if count and runs >= count:
        return None
    return cand


def _next_monthly(start: datetime, interval: int, when: datetime) -> datetime | None:
    months = 0
    cand = start
    while cand <= when:
        months += interval
        y = start.year + (start.month - 1 + months) // 12
        m = (start.month - 1 + months) % 12 + 1
        day = min(start.day, _days_in(y, m))
        cand = start.replace(year=y, month=m, day=day)
        if months > 1200:                      # a century of misses is a bad rule
            return None
    return cand


def _next_weekly(start: datetime, interval: int, days: list[int], when: datetime) -> datetime:
    day_set = set(days if days else [start.weekday()])
    cand = start
    week = 0
    while True:
        base = start + timedelta(weeks=interval * week)
        for offset in range(7):
            probe = (base + timedelta(days=offset)).replace(
                hour=start.hour, minute=start.minute, second=0, microsecond=0)
            if probe.weekday() in day_set and probe > when:
                return probe
        week += 1
        if week > 520:
            return cand


def _days_in(year: int, month: int) -> int:
    if month == 12:
        return 31
    return (date(year, month + 1, 1) - date(year, month, 1)).days


# ── creating and changing ─────────────────────────────────────────────────
def create(title: str, prompt: str, dtstart: str, rrule: str = "",
           target: str = "new", session: str = "", now: datetime | None = None) -> dict:
    """Validate then store one task. Errors come back as text, never exceptions."""
    name = str(title or "").strip()[:120]
    body = str(prompt or "").strip()
    if not name:
        return {"ok": False, "error": "a title is required"}
    if not body:
        return {"ok": False, "error": "the instruction to deliver is required"}
    start = parse_when(dtstart)
    if start is None:
        return {"ok": False, "error": "dtstart must be an ISO date or datetime, e.g. 2026-01-05T09:00"}
    if rrule:
        rule, err = parse_rrule(rrule)
        if err:
            return {"ok": False, "error": err}
    else:
        # No rule means one occurrence, at dtstart. Said as a rule so the rest of
        # this file has one shape to compute.
        rule = {"FREQ": "DAILY", "INTERVAL": 1, "BYDAY": [], "COUNT": 1, "UNTIL": None}
    task = {"id": "t_" + uuid.uuid4().hex[:8], "title": name, "prompt": body[:4000],
            "rule": rule, "dtstart": start.isoformat(), "target": target or "new",
            "origin": session or "", "active": True, "created_at": round(time.time(), 3),
            "runs": 0, "last": None, "last_status": "", "next": ""}
    nxt = next_after(task, (now or datetime.now()) - timedelta(seconds=1))
    if nxt is None:
        return {"ok": False, "error": "that rule has no occurrence left from today"}
    task["next"] = nxt.isoformat(timespec="seconds")
    return {"ok": True, "task": _save(task)}


def edit(task_id: str, patch: dict, now: datetime | None = None) -> dict:
    """Change one task. `active` pauses and resumes; the rest revalidates."""
    task = get(task_id)
    if task is None:
        return {"ok": False, "error": f"no task named {task_id}"}
    patch = patch or {}
    if "active" in patch:
        task["active"] = bool(patch["active"])
    for field, limit in (("title", 120), ("prompt", 4000)):
        if patch.get(field):
            task[field] = str(patch[field]).strip()[:limit]
    if patch.get("target"):
        task["target"] = str(patch["target"])
    if patch.get("rrule") or patch.get("dtstart"):
        if patch.get("rrule"):
            rule, err = parse_rrule(str(patch["rrule"]))
            if err:
                return {"ok": False, "error": err}
            task["rule"] = rule
        if patch.get("dtstart"):
            start = parse_when(str(patch["dtstart"]))
            if start is None:
                return {"ok": False, "error": "dtstart must be an ISO date or datetime"}
            task["dtstart"] = start.isoformat()
        nxt = next_after(task, (now or datetime.now()) - timedelta(seconds=1))
        if nxt is None:
            return {"ok": False, "error": "that rule has no occurrence left from today"}
        task["next"] = nxt.isoformat(timespec="seconds")
    return {"ok": True, "task": _save(task)}


def run_now(task_id: str) -> dict:
    """Deliver one task immediately, without moving its schedule."""
    task = get(task_id)
    if task is None:
        return {"ok": False, "error": f"no task named {task_id}"}
    return {"ok": True, "delivered": _deliver(task, manual=True)}


# ── delivery ──────────────────────────────────────────────────────────────
def _resolve_target(task: dict):
    """The session that receives this delivery, created if the task asked for its own.

    `this` means the session the task was created in, which is what a person
    means by "remind me here every weekday". A named id that no longer exists is
    a refusal rather than a substitution: inventing a fresh session would deliver
    the instruction somewhere nobody is looking.
    """
    from . import store
    target = str(task.get("target") or "new")
    if target == "this":
        target = str(task.get("origin") or "") or "new"
    if target and target != "new":
        rec = store.get(target)
        if rec is not None:
            return rec, False
        # The named session is gone. A delivery that silently invented a new one
        # would put the instruction somewhere the person is not looking.
        return None, True
    rec = store.create(title=(task.get("title") or "Scheduled")[:60],
                       project=str(task.get("project") or ""))
    return rec, (rec is None)


def _deliver(task: dict, manual: bool = False) -> dict:
    """Hand one instruction to a session. Returns what happened, in words."""
    from . import session_queue, session_runtime, store
    if _LOOP is None and not manual:
        # The thread was started without the server's loop, so no turn can be
        # published to anyone. The schedule does not advance on this answer: a
        # delivery that could not happen must not consume the occurrence it
        # failed to make.
        return {"ok": False, "reason": "no loop"}
    rec, missing = _resolve_target(task)
    if rec is None:
        return {"ok": False, "reason": "gone" if missing else "no session"}
    sid = rec["id"]
    text = task.get("prompt") or ""
    try:
        if session_runtime.turn_running(sid) or session_state_busy(sid):
            res = session_queue.enqueue(sid, text, origin="schedule")
            how = "queued" if res.get("ok") else "refused"
        else:
            res = session_runtime.start_turn(sid, rec, text, origin="autonomous",
                                             loop=_LOOP)
            how = "started" if res.get("ok") else "refused"
    except Exception as e:  # noqa: BLE001 - a failed delivery is reported, not raised
        return {"ok": False, "reason": str(e)[:160]}
    return {"ok": bool(res.get("ok")), "how": how, "sid": sid,
            "error": (res or {}).get("error") or ""}


def session_state_busy(sid: str) -> bool:
    from . import session_state
    try:
        return bool(session_state.busy(sid))
    except Exception:  # noqa: BLE001
        return False


def tick(now: datetime | None = None) -> list[dict]:
    """Deliver everything due, once each. Returns what fired.

    `now` is injectable because a scheduler tested with sleeps is a scheduler
    whose timing was never actually tested.
    """
    if not config.schedule_enabled():
        return []
    now = now or datetime.now()
    fired = []
    for task in tasks():
        if not task.get("active"):
            continue
        nxt = parse_when(task.get("next") or "")
        if nxt is None or nxt > now:
            continue
        result = _deliver(task)
        if result.get("reason") == "no loop":
            continue          # the occurrence stands; nothing is consumed
        runs = int(task.get("runs") or 0) + 1
        task["runs"] = runs
        task["last"] = now.isoformat(timespec="seconds")
        task["last_status"] = result.get("how") or result.get("reason") or ""
        following = next_after(task, now)
        if following is None:
            task["active"] = False
            task["next"] = ""
        else:
            task["next"] = following.isoformat(timespec="seconds")
        _save(task)
        fired.append({"id": task["id"], "title": task.get("title"), **result})
    return fired


# ── the thread ────────────────────────────────────────────────────────────
def start(loop=None) -> dict:
    """Open the scheduler. Called from the lifespan, once, when the switch is on."""
    global _THREAD, _LOOP
    _LOOP = loop
    if not config.schedule_enabled():
        return {"ok": True, "running": False, "reason": "the schedule is off"}
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return {"ok": True, "running": True}
        _STOP.clear()
        _THREAD = threading.Thread(target=_loop, daemon=True, name="tacit-scheduler")
        _THREAD.start()
    # A machine that was off overnight owes one message per task, not one per
    # missed occurrence: catch up the latest and carry on from now.
    try:
        catch_up()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "running": True}


def catch_up(now: datetime | None = None) -> list[dict]:
    """Deliver tasks whose time passed while nothing was running."""
    return tick(now)


def stop() -> dict:
    global _THREAD
    _STOP.set()
    with _LOCK:
        t, _THREAD = _THREAD, None
    if t is not None and t.is_alive():
        t.join(timeout=2.0)
    return {"ok": True, "running": False}


def _loop() -> None:
    while not _STOP.wait(_tick_seconds()):
        try:
            tick()
        except Exception:  # noqa: BLE001 - a bad rule must not kill the thread
            continue


def _tick_seconds() -> float:
    try:
        return max(5.0, float(config.schedule_tick()))
    except Exception:  # noqa: BLE001
        return float(TICK_SECONDS_DEFAULT)


def status() -> dict:
    return {"enabled": bool(config.schedule_enabled()),
            "running": bool(_THREAD and _THREAD.is_alive()),
            "tasks": len(tasks()),
            "consent": bool(config.prefs().get("scheduleConsent"))}
