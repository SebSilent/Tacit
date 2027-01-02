"""The copy pass, enforced where the copy lives.

`scripts/check_prose.py` reads whole files line by line, which is the right instrument for
documentation and the wrong one for a script: a UI string is a fragment inside a template
literal, next to markup, next to a comment that is prose for the maintainer. This file pulls
out the pieces a person actually reads and runs the *same* denylist the script uses, imported
rather than restated, so a rule added to the brief bites the interface on the same commit.

Why a test on top of the script: the script's `--all` mode reports warnings and never fails
on them, and it is run by hand. The sweep of Phase 9 is worth exactly as much as the thing
that keeps it swept.
"""

import importlib.util
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# The brief itself, loaded from the script so the two cannot disagree about what is banned.
_spec = importlib.util.spec_from_file_location("check_prose", ROOT / "scripts" / "check_prose.py")
check_prose = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_prose)
BANNED = check_prose.BANNED
WARNINGS = check_prose.WARNINGS

FILES = sorted((ROOT / "static").glob("*.js")) + [ROOT / "static" / "index.html"]

# Where a string reaches a person. Attributes are the easy half; the rest are the calls the
# app uses to say something, each of which ends up on screen or in a screen reader.
ATTRS = re.compile(r'\b(title|placeholder|aria-label|alt)="([^"]{2,})"')
CALLS = re.compile(r"\b(?:toast|note|setNote|prompt|alert)\(\s*(['\"`])(.*?)\1", re.S)
CONFIRM = re.compile(r"\b(?:title|body):\s*(['\"`])(.*?)\1", re.S)
TEXTSET = re.compile(r"\.(?:textContent|innerText)\s*=\s*(['\"`])(.*?)\1", re.S)
VISIBLE = re.compile(r"<(button|option|label|span class=\"ho-sub[^\"]*\")\b[^>]*>(.*?)</\1>", re.S)

TAGS = re.compile(r"<[^>]+>")
SUBST = re.compile(r"\$\{[^{}]*\}")


def strings():
    """[(file, line, text)] for every literal a person can read in the interface."""
    out = []
    for f in FILES:
        src = f.read_text(encoding="utf-8")
        rel = f.name
        found = ([(m, m.group(2)) for m in ATTRS.finditer(src)]
                 + [(m, m.group(2)) for m in CALLS.finditer(src)]
                 + [(m, m.group(2)) for m in CONFIRM.finditer(src)]
                 + [(m, m.group(2)) for m in TEXTSET.finditer(src)]
                 + [(m, m.group(2)) for m in VISIBLE.finditer(src)])
        for m, raw in found:
            if not raw:
                continue
            text = SUBST.sub(" ", TAGS.sub(" ", raw)).strip()
            if len(text) < 2:
                continue
            out.append((rel, src[:m.start()].count("\n") + 1, text))
    return out


def banned_rules():
    return [(re.compile(p.replace("\\u2014", "\u2014"), re.I), why) for p, why, _ in BANNED]


def warning_rules():
    return [(re.compile(p, re.I), why) for p, why in WARNINGS]


class TestExtractor(unittest.TestCase):
    def test_it_actually_reads_the_interface(self):
        """A vacuous pass here would be worse than no test: it would say the copy is clean."""
        got = strings()
        self.assertGreater(len(got), 120,
                           f"only {len(got)} UI strings found; the extractors no longer match "
                           f"how the interface builds text")
        joined = " ".join(t for _, _, t in got)
        for probe in ("Save", "Delete", "Close", "session"):
            self.assertIn(probe.lower(), joined.lower(), f"'{probe}' never appears")

    def test_the_denylist_is_the_script_s(self):
        self.assertTrue(BANNED, "the brief's banned list came back empty")
        self.assertTrue(WARNINGS, "the brief's warning list came back empty")
        # A rule that only exists here would drift from the brief it is supposed to enforce.
        self.assertGreaterEqual(len(BANNED), 20,
                                "fewer banned patterns than the brief holds; the import broke")


class TestUiStringsHoldTheBrief(unittest.TestCase):
    def test_no_ui_string_carries_a_banned_pattern(self):
        hits = []
        for rel, line, text in strings():
            for rx, why in banned_rules():
                if rx.search(text):
                    hits.append((rel, line, why, text[:60]))
        self.assertEqual(hits, [], "banned patterns in strings a person reads:\n"
                         + "\n".join(f"  {r}:{l} {w}: {t!r}" for r, l, w, t in hits))

    def test_no_ui_string_argues_with_itself(self):
        """The two warning classes are failed here even though the script only reports them.

        In documentation they need judgment. In a tooltip there is no argument to preserve:
        the sentence can simply state the thing.
        """
        hits = []
        for rel, line, text in strings():
            for rx, why in warning_rules():
                if rx.search(text):
                    hits.append((rel, line, why, text[:60]))
        self.assertEqual(hits, [], "judgment-pattern warnings in UI strings:\n"
                         + "\n".join(f"  {r}:{l} {w}: {t!r}" for r, l, w, t in hits))

    def test_the_em_dash_budget_across_ui_strings(self):
        """At most one em dash per 500 words of interface copy."""
        words = sum(len(t.split()) for _, _, t in strings())
        dashes = sum(t.count("\u2014") + t.count("&mdash;") for _, _, t in strings())
        # The brief's budget is one per 500 words. The interface is at zero today, so the
        # ratchet is the tighter of the two: a first em dash is a decision to make, not a
        # free allowance the ratio happens to grant.
        self.assertEqual(dashes, 0, f"{dashes} em dashes across {words} words of UI copy")
        self.assertLessEqual(dashes, max(1, words // 500),
                             f"{dashes} em dashes exceeds the one-per-500-words budget")

    def test_a_control_names_an_action(self):  # noqa: C901
        """Buttons say what will happen when you press them, in the imperative.

        'Changes will be saved' describes a future the reader has to interpret; 'Save
        changes' is the same fact from the side they can act on. The check is on the
        shape of the phrase rather than a list of approved labels, so a new button is
        covered the day it appears.
        """
        offenders = []
        for f in FILES:
            src = f.read_text(encoding="utf-8")
            for m in VISIBLE.finditer(src):
                text = SUBST.sub(" ", TAGS.sub(" ", m.group(2))).strip()
                if len(text) < 2:
                    continue
                if re.search(r"\b(will|shall|is going to)\b", text, re.I):
                    offenders.append((f.name, src[:m.start()].count("\n") + 1, text[:60]))
        self.assertEqual(offenders, [], "controls that describe a future instead of naming an action:\n"
                         + "\n".join(f"  {r}:{l} {t!r}" for r, l, t in offenders))


class TestErrorsSayTheProblemAndTheRecovery(unittest.TestCase):
    """An error that names only the failure is a dead end the reader has to leave."""

    # The transport's own categories, from tests/test_error_classes.py: an error string is
    # allowed to claim a cause only if the category that produced it can actually know it.
    def test_every_error_path_says_something(self):
        missing = []
        for f in FILES:
            src = f.read_text(encoding="utf-8")
            for m in re.finditer(r"toast\(\s*([^,)]{1,80})", src):
                arg = m.group(1).strip()
                if not arg or arg in ("", "' '", '" "'):
                    missing.append((f.name, src[:m.start()].count("\n") + 1))
        self.assertEqual(missing, [], f"toast() calls with nothing to say: {missing}")

    # A failure the interface reports itself can name a cause only when the transport
    # actually knows one. `tests/test_error_classes.py` is the list of what it knows:
    # auth, billing, rate limit, context length, network, provider refusal and unknown.
    # What it cannot know is *why* on the user's side of the wire, so copy that points at
    # a firewall, a proxy or DNS is inventing a diagnosis.
    INVENTED_CAUSE = re.compile(
        r"because (?:the|your|a)\s+(?:network|connection|firewall|proxy|dns|internet|router|vpn)",
        re.I)

    def test_no_error_invents_a_cause_the_transport_cannot_know(self):
        src = "\n".join(f.read_text(encoding="utf-8") for f in FILES)
        for m in re.finditer(r"(?:toast|note|setNote)\(\s*(['\"`])(.*?)\1", src, re.S):
            if self.INVENTED_CAUSE.search(m.group(2)):
                self.fail(f"an error claims a cause the transport cannot know: {m.group(2)[:70]!r}")

    def test_a_failure_the_interface_names_alone_offers_a_way_out(self):
        """Problem and recovery, or say nothing beyond the server's own line.

        Strings that are only a prefix for a server message (`r.error || ...`) are exempt:
        the recovery there is the server's to give, and this file does not pretend to
        improve it by rewriting the wrapper.
        """
        RECOVERY = re.compile(
            r"\b(try|check|wait|retry|reopen|refresh|run|set|add|save|close|restart|use|pick|"
            r"install|enable|disable|open|give|shorten|remove|start)\b", re.I)
        offenders = []
        for f in FILES:
            src = f.read_text(encoding="utf-8")
            for m in re.finditer(r"toast\(\s*(['\"`])(.*?)\1(\s*\+[^,)]+)?", src, re.S):
                text = m.group(2)
                if m.group(3):
                    continue   # the detail is the server's to give
                if not re.search(r"\b(failed|could not|couldn.t|error|unavailable|refused)\b",
                                 text, re.I):
                    continue
                if not RECOVERY.search(text):
                    offenders.append((f.name, src[:m.start()].count("\n") + 1, text[:60]))
        self.assertEqual(offenders, [],
                         "error toasts with a problem and no way out:\n"
                         + "\n".join(f"  {r}:{l} {t!r}" for r, l, t in offenders))


if __name__ == "__main__":
    unittest.main()
