import re
from pathlib import Path

from . import config

FRONT = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)


def _split(text: str):
    m = FRONT.match(text or "")
    if not m:
        return {}, (text or "").strip()
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip()
    return meta, (m.group(2) or "").strip()


def _truthy(v: str | None) -> bool:
    """Frontmatter booleans: `true`, `yes`, `on` and `1` in any case."""
    return str(v or "").strip().lower() in ("true", "yes", "on", "1")


def load() -> list[dict]:
    rows = []
    for root, kind in ((config.SKILLS_DIR, "skill"), (config.KNOWLEDGE_DIR, "knowledge")):
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.md")):
            try:
                meta, body = _split(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            first = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
            rows.append({
                "name": meta.get("name") or path.stem,
                "description": (meta.get("description") or first)[:200],
                "path": str(path),
                "body": body,
                "kind": kind,
                "tokens": max(1, len(body) // 4),
                "hidden": _truthy(meta.get("hidden")),
            })
    return rows


# The line above the list. It was inline in `index()`, which meant the prompt
# inventory in Settings > Prompts could only show it when a skill existed, and a
# named constant is the honest way to show the same text without copying it.
INDEX_PREAMBLE = ("Skills available on demand. When one looks relevant to the task, call "
                  "skill(name) to read it before acting, do not guess at what a skill says.")

def index(limit: int | None = None) -> str:
    rows = load()
    if not rows:
        return ""
    visible = [s for s in rows if not s["hidden"]]
    hidden = len(rows) - len(visible)
    limit = limit or config.SKILL_INDEX_LIMIT
    lines = [f"- {s['name']}: {s['description']}" for s in visible[:limit]]
    if len(visible) > limit:
        # How many are missing, not the pair that produced the number: this used to
        # interpolate `(len(rows), limit)` and reach the model as `- ((12, 8) more
        # not listed)`, a tuple repr where a count belongs.
        lines.append(f"- ({len(visible) - limit} more not listed)")
    if hidden:
        # One line that carries the rule instead of the names: the person
        # decides who sees a skill, so the index counts without ever naming.
        # It rides even when the visible list is empty, because a hidden
        # skill is exactly the thing the list cannot reveal.
        lines.append(f"- ({hidden} hidden, call skill(name) with a name the person gives)")
    return "\n".join([INDEX_PREAMBLE] + lines)


def read(name: str) -> str:
    wanted = str(name or "").strip().lower()
    # A hidden skill reads exactly like a visible one here, which is the whole
    # visibility mode: the name is the only door. The error listing stays
    # visible-only, because the refusal a call can produce must not become
    # the disclosure a hidden skill exists to avoid.
    for s in load():
        if s["name"].lower() == wanted:
            return s["body"] or "(this skill is empty)"
    names = ", ".join(s["name"] for s in load() if not s["hidden"]) or "none"
    return f"ERROR: no skill named '{name}'. Available: {names}"


def create(name: str, text: str, description: str = "", hidden: bool = False) -> dict:
    clean = str(name or "").strip()
    if not clean:
        return {"ok": False, "error": "name required"}
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", clean).strip("-") or "skill"
    path = config.SKILLS_DIR / f"{safe}.md"
    if path.exists():
        return {"ok": False, "error": f"'{safe}' already exists"}
    body = str(text or "").strip()
    desc = description.strip() or next((ln.lstrip("# ").strip() for ln in body.splitlines()
                                        if ln.strip()), clean)
    # The visibility flag is frontmatter, so the file is the config: an agent
    # installing a skill by hand writes the same four lines this writes, and
    # moving a skill between the two modes is one edit in one plain file.
    hidden_line = "hidden: true\n" if hidden else ""
    config.SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {clean}\ndescription: {desc}\n{hidden_line}---\n\n{body}\n",
                    encoding="utf-8")
    return {"ok": True, "name": clean, "path": str(path), "hidden": hidden}


def set_hidden(name: str, hidden: bool) -> dict:
    """Move one skill between the two visibility modes by editing its file.

    `hidden` is the skill's own frontmatter, so the switch is a rewrite of
    the file in place: no second store to drift, no JSON sidecar to lose. A
    file without a name in frontmatter is matched by its stem, the same rule
    `read` uses in reverse.
    """
    wanted = str(name or "").strip().lower()
    for s in load():
        if s["name"].lower() != wanted:
            continue
        path = Path(s["path"])
        if not hidden and not s["hidden"]:
            # Already visible: a file with no frontmatter is visible by
            # construction, so rewriting it to say nothing would only churn.
            return {"ok": True, "name": s["name"], "hidden": False}
        try:
            body = path.read_text(encoding="utf-8")
        except OSError as e:
            return {"ok": False, "error": str(e)}
        meta, rest = _split(body)
        # The name is always written from the row, whose own rule is
        # `meta.name or stem`: a file that never had frontmatter gains one it
        # can be flipped back from, and a frontmatter name round-trips as
        # itself.
        name_line = f"name: {s['name']}\n"
        desc_line = f"description: {meta['description']}\n" if meta.get("description") else ""
        hidden_line = "hidden: true\n" if hidden else ""
        # A knowledge note carries a topic instead of a description in some
        # imports; keep every other frontmatter key it already had, the
        # hidden line is the only change.
        extra = "\n".join(f"{k}: {v}" for k, v in meta.items()
                          if k not in ("name", "description", "hidden")) + "\n"
        extra = extra if extra.strip() else ""
        front = "---\n" + name_line + desc_line + extra + hidden_line + "---\n"
        try:
            path.write_text(front + ("\n" + rest if rest.strip() else ""), encoding="utf-8")
        except OSError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "name": s["name"], "hidden": hidden}
    return {"ok": False, "error": f"no skill named '{name}'"}


def remove(name: str) -> dict:
    wanted = str(name or "").strip().lower()
    for s in load():
        if s["name"].lower() == wanted:
            try:
                Path(s["path"]).unlink()
            except Exception as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True, "name": s["name"]}
    return {"ok": False, "error": f"no skill named '{name}'"}
