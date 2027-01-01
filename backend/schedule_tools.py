"""The four scheduled-task tools, and the consent that lets them write.

The schemas are appended at request time, only when the schedule is switched on,
for the same reason the language-server tools are: a capability that is absent
must cost nothing, and the published per-profile figures are measured from the
registry (`backend/lsp/tools.py` says the same thing about the other set).

Consent is the other half. A task is an instruction the harness will run later,
with nobody watching, so the first creation from an agent ends the turn on a
question rather than writing the file. The answer is remembered as a pref, and
revoking it is a click in the panel - because a person who granted consent for
one reminder in March should not be discovering in July that the agent is still
entitled to add them.
"""

from __future__ import annotations

from . import config, scheduler

SCHEDULE_TOOL_NAMES = ("schedule_create", "schedule_list", "schedule_view",
                       "schedule_edit")


def available() -> bool:
    try:
        return bool(config.schedule_enabled())
    except Exception:  # noqa: BLE001
        return False


def _fn(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
_B = {"type": "boolean"}

SCHEMAS = [
    _fn("schedule_create",
        "Create a scheduled task: an instruction delivered at a time, or on a rule. "
        "title names the action, prompt is what gets delivered, dtstart is an ISO "
        "date or datetime, rrule is optional (RRULE:FREQ=DAILY|WEEKLY|MONTHLY|HOURLY|"
        "MINUTELY;INTERVAL=n;BYDAY=MO,FR;COUNT=n;UNTIL=<ISO>), target is this_session, "
        "new, or a session id. Refused until the person has allowed the agent to "
        "schedule work: ask them with ask() first.",
        {"title": _S, "prompt": _S, "dtstart": _S, "rrule": _S, "target": _S},
        ["title", "prompt", "dtstart"]),
    _fn("schedule_list",
        "Every scheduled task on this machine, with its next occurrence and whether "
        "it is active. Read across sessions: tasks belong to the harness, not to the "
        "conversation that made them.",
        {}, []),
    _fn("schedule_view",
        "One task in full: its rule, target, run count, last outcome and next firing.",
        {"id": _S}, ["id"]),
    _fn("schedule_edit",
        "Change a task. Pass active=false to pause it or true to resume, delete=true "
        "to remove it, or new title/prompt/dtstart/rrule/target values - a changed "
        "rule is revalidated and an impossible one is refused. Needs the same consent "
        "as creating.",
        {"id": _S, "active": _B, "delete": _B, "title": _S, "prompt": _S,
         "dtstart": _S, "rrule": _S, "target": _S},
        ["id"]),
]


def schemas() -> list[dict]:
    return [dict(s) for s in SCHEMAS]


def extra_schemas(readonly: bool = False) -> list[dict]:
    """The schemas to append, or none.

    A read-only caller gets nothing: `schedule_list` and `schedule_view` are
    harmless, but a sub-agent that can create a task has a way to make the
    harness run work later, and read-only means it may not.
    """
    return schemas() if available() and not readonly else []


def _consent() -> str:
    return "" if config.prefs().get("scheduleConsent") else (
        "CONSENT NEEDED: scheduling means the harness will run this instruction "
        "later with nobody watching. Call ask() and get the person's agreement "
        "first; once they allow it, the setting lives in Settings > Skills & Tools "
        "(scheduleConsent) and every later task is written without another ask.")


def run(name: str, args: dict, ctx: dict | None = None) -> str:
    if not available():
        return ("ERROR: scheduled tasks are off; the switch is `schedule` "
                "(TACIT_SCHEDULE)")
    args = args or {}
    session = (ctx or {}).get("session") or ""
    if name == "schedule_list":
        rows = scheduler.tasks()
        if not rows:
            return "no scheduled tasks"
        lines = [f"{len(rows)} scheduled task(s):"]
        for t in rows:
            lines.append(f"- {t['id']}  {t.get('title', '')}  "
                         f"{'paused' if not t.get('active') else 'next ' + str(t.get('next'))}"
                         f"  ({t.get('runs', 0)} run(s))")
        return "\n".join(lines)
    if name == "schedule_view":
        task = scheduler.get(str(args.get("id") or ""))
        if task is None:
            return f"ERROR: no task named {args.get('id')}"
        return "\n".join(f"{k}: {v}" for k, v in task.items() if k != "rule") + \
            f"\nrule: {task.get('rule')}"
    if name == "schedule_create":
        blocked = _consent()
        if blocked:
            return "ERROR: " + blocked
        res = scheduler.create(args.get("title"), args.get("prompt"),
                               args.get("dtstart"), args.get("rrule") or "",
                               args.get("target") or "new", session=session)
        if not res.get("ok"):
            return f"ERROR: {res.get('error')}"
        t = res["task"]
        return (f"scheduled {t['id']}: {t['title']} - next {t['next']} "
                f"(target {t['target']})")
    if name == "schedule_edit":
        blocked = _consent()
        if blocked:
            return "ERROR: " + blocked
        tid = str(args.get("id") or "")
        if args.get("delete"):
            return f"removed {tid}" if scheduler.remove(tid) else f"ERROR: no task named {tid}"
        patch = {k: v for k, v in args.items() if k in
                 ("title", "prompt", "dtstart", "rrule", "target", "active")}
        res = scheduler.edit(tid, patch)
        if not res.get("ok"):
            return f"ERROR: {res.get('error')}"
        t = res["task"]
        return f"{t['id']}: {'paused' if not t['active'] else 'next ' + str(t['next'])}"
    return f"ERROR: unknown scheduled-task tool '{name}'"
