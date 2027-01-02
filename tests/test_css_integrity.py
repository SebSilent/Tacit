"""The stylesheet's shape, checked the way a CSS parser would check it.

Phase 11 trimmed rules out of `static/style.css`, and the first attempt did it by deleting
spans by index while mutating the file - which shifted every later offset and produced
declarations like `font-family: var(-irection: column;`. The browser's answer was a sheet that
parsed to 382 rules instead of 889, and no existing test noticed, because each one reads the
region it cares about. This file reads the whole thing.

It also holds the two ratchets the phase produced: the transcript's containment, and a byte
ceiling that a new theme has to be argued against rather than absorbed.
"""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CSS_PATH = ROOT / "static" / "style.css"
CSS = CSS_PATH.read_text(encoding="utf-8")
MARKUP = "".join(
    p.read_text(encoding="utf-8")
    for p in sorted((ROOT / "static").glob("*.js")) + sorted((ROOT / "static").glob("*.html"))
) + (ROOT / "site" / "assets" / "demo.js").read_text(encoding="utf-8")

# 173,841 B is the file's size entering Phase 11 (20 themes, 958 rule bodies). After the
# trim it is 171,858 B, so the ceiling is the plan's own line - bytes down or hold - written
# as a number rather than as an aspiration, and the 1,983 B the trim bought is the room a
# future change has to fit in or account for.
#
# The plan's acceptance line for this phase was "style bytes go down or hold while theme
# count goes up", read against the file before the theme work (148,480 B with 4 themes). That
# reading is not reachable and the number is kept here rather than quietly dropped: each
# theme block is ~1.5 KB of tokens, sixteen of them were added, and the only way to pay for
# that in comments would be to delete the prose that says why each token exists - which is
# the opposite of what the rest of this plan is for. What the phase did instead: trim the
# dead rules the theme churn exposed (1,983 B), remove the 20 hand-copied swatch gradients
# (Phase 10), and make the switch cost 1.2 ms instead of 111 ms.
#
# The narrow top bar then cost 2,508 B: a wrapping bar below 820px, two controls shed at phone
# width, and the arithmetic of why the breakpoint is 820 rather than the drawer's 760. Those
# bytes bought a shell that stops pushing four controls 182px past a phone viewport, so they
# were spent rather than absorbed - which is what this number is for.
#
# The ceiling is today's measurement (177,474 B after the visual pass) plus about one
# theme's worth of tokens.
# The room is
# deliberate and it is exactly one world; `test_the_ceiling_is_not_already_spent` fails when it
# is gone, which is the condition every note in test_frontend_weight.py keeps naming.
STYLE_CEILING = 181_000

RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
DECL_LINE = re.compile(r"^\s*([-a-zA-Z]+)\s*:\s*[^;{}]+;\s*$")
CLASS = re.compile(r"\.([a-zA-Z][\w-]*)")


def masked():
    """The sheet with comments blanked to spaces, so offsets still line up with CSS."""
    return re.sub(r"/\*.*?\*/", lambda m: " " * len(m.group(0)), CSS, flags=re.S)


class TestSheetParses(unittest.TestCase):
    def test_braces_balance(self):
        text = masked()
        depth = 0
        for ch in text:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                self.assertGreaterEqual(depth, 0, "a } closed a block that was never open")
        self.assertEqual(depth, 0, "an unclosed block: the browser drops the rest of the file")

    def test_no_declaration_lives_outside_a_block(self):
        """The exact shape a shifted-offset deletion produces: a value at the top level."""
        text = masked()
        depth = 0
        stray = []
        for i, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if "{" in line:
                depth += line.count("{")
            if stripped and depth == 0 and DECL_LINE.match(line) and not stripped.startswith("@"):
                stray.append((i, stripped[:60]))
            if "}" in line:
                depth -= line.count("}")
        self.assertEqual(stray, [], f"declarations outside any rule: {stray}")

    def test_no_rule_is_empty(self):
        # An at-rule's own braces hold nested blocks, not declarations, so its body is
        # legitimately blank to a regex that cannot tell a prelude from a selector.
        empties = [" ".join(s.split())[:50] for s, b in RULE.findall(masked())
                   if not b.strip() and not s.strip().startswith("@")]
        self.assertEqual(empties, [], f"rules with no declarations: {empties}")

    def test_no_selector_list_ends_on_a_comma(self):
        bad = [" ".join(s.split())[:50] for s, _ in RULE.findall(masked())
               if s.strip().endswith(",")]
        self.assertEqual(bad, [], f"a selector list runs into the block: {bad}")

    def test_the_sheet_is_a_plausible_number_of_rules(self):
        """382 rules parsed where 889 exist was the corruption signal; catch it structurally."""
        bodies = len(RULE.findall(masked()))
        self.assertGreater(bodies, 800,
                           f"only {bodies} rule bodies; the file lost structure")


class TestNoUnreachableRules(unittest.TestCase):
    """A rule nobody can match is either dead weight or a bug in the markup.

    Classes built by interpolation (`conf-${level}`, `br-${role}`, `state-${s}`) are matched
    by prefix, because the literal name never appears in source and a naive scan reports the
    whole family as dead. That is how `.br-role-user` hid for so long: the sheet styled a
    name the renderer never emitted.
    """

    # Names that exist for a state the JS sets imperatively rather than in markup text.
    DYNAMIC = {
        "open", "active", "on", "off", "done", "err", "run", "warn", "empty", "picked",
        "dragging", "editing", "live", "dim", "sm", "primary", "danger", "small",
        "icon-only", "landing", "auto-zone", "alert", "compact", "roomy", "pinned",
    }

    def classes(self):
        return set(CLASS.findall(masked()))

    def test_every_class_is_reachable(self):
        unreachable = []
        for c in self.classes():
            if c in MARKUP or c in self.DYNAMIC:
                continue
            # a family built by template: `foo-${x}` emits `foo-<anything>`
            if re.search(re.escape(c.split("-")[0]) + r"-[\w$]*\$\{", MARKUP):
                continue
            if f'"{c}"' in MARKUP or f"'{c}'" in MARKUP:
                continue
            unreachable.append(c)
        self.assertEqual(unreachable, [],
                         "classes the sheet styles and nothing emits: " + ", ".join(sorted(unreachable)))


class TestTranscriptContainment(unittest.TestCase):
    def test_rows_are_contained_and_the_scroller_is_not(self):
        msg = re.search(r"\n\.msg \{([^}]*)\}", CSS)
        self.assertIsNotNone(msg, ".msg has no rule")
        body = msg.group(1)
        self.assertIn("content-visibility: auto", body,
                      "transcript rows stopped skipping off-screen work")
        self.assertRegex(body, r"contain-intrinsic-size:\s*auto\s+\d+px",
                         "the row estimate lost `auto`, so a remembered height is thrown away "
                         "and the scrollbar moves every time you pass a row")
        for sel in (".messages", "#messages"):
            rule = re.search(re.escape(sel) + r"\s*\{([^}]*)\}", CSS)
            if rule:
                self.assertNotIn("content-visibility", rule.group(1),
                                 f"{sel} is the scroller: containing it hides its own contents")

    def test_the_transcript_subtree_animates_no_geometry(self):
        """A theme change repaints the visible rows; it must not re-lay them out."""
        offenders = []
        for sel, body in RULE.findall(masked()):
            s = " ".join(sel.split())
            if not re.search(r"^\.(msg|tool-card|report-card|work-|reason-|tool-rail)", s):
                continue
            for decl in re.findall(r"transition\s*:\s*([^;]+)", body):
                if re.search(r"\b(width|height|top|left|right|bottom|margin|padding|inset)\b", decl):
                    offenders.append((s[:40], decl[:50]))
        self.assertEqual(offenders, [], f"transcript rules transitioning geometry: {offenders}")


class TestBoxMath(unittest.TestCase):
    """A percentage width resolves against the parent's content box, so width: 100% plus a
    horizontal margin is a box that overflows by the margin. That is how the tool cards lost
    their right corners: `.work-body` carried `width: 100%` and `margin-left: 16px`, so every
    card inside it sat 16px past the transcript's right edge and was clipped square on one
    side and rounded on the other.
    """

    def test_no_rule_pairs_a_percentage_width_with_a_horizontal_margin(self):
        offenders = []
        for sel, body in RULE.findall(masked()):
            s = " ".join(sel.split())
            if s.startswith("@") or "keyframes" in s:
                continue
            w = re.search(r"(?:^|;)\s*width\s*:\s*([\d.]+)%", body)
            if not w:
                continue
            margin = re.search(r"margin(?:-left|-right)?\s*:\s*([^;]+)", body)
            if not margin:
                continue
            vals = re.findall(r"[-\d.]+(?:px|rem|em)", margin.group(1))
            if any(float(v.rstrip("pxrem e")) > 0 for v in vals):
                offenders.append((s[:44], w.group(0).strip()[:18], margin.group(1).strip()[:24]))
        self.assertEqual(
            offenders, [],
            "rules combining width:100% with a horizontal margin (use min-width: 0, or drop "
            "the width and let the block fill the line):\n"
            + "\n".join(f"  {a}: {b} + {c}" for a, b, c in offenders))

    def test_the_work_fold_still_indents(self):
        """The fix must not flatten the indent that says 'this is under the toggle'."""
        body = re.search(r"\.work-body\s*\{([^}]*)\}", CSS).group(1)
        self.assertIn("margin: var(--sp-5) 0 0 var(--sp-9)", body)
        self.assertIn("min-width: 0", body)


class TestToolRowCannotClip(unittest.TestCase):
    """The right edge of a tool card, pinned from both directions.

    Two independent mechanisms produced the same symptom - a card square-cut on the right
    and rounded on the left:

    1. `.work-body` carried `width: 100%` together with `margin-left: 16px`, so the fold was
       the row's full width *plus* the indent and every card inside it sat 16px past the
       transcript's right edge. Measured before the fix: card right 1456 against a 1440
       viewport, `.msg` scrollWidth 1192 against a clientWidth of 1176.
    2. `.tool-args` is a flex item. A flex item's automatic minimum size is its content
       width, so one long unbreakable token - a path, a base64 slug, a minified line -
       widens the head, the card, and the fold, and the card gets cut again from the
       inside. `min-width: 0` plus the ellipsis is what lets it truncate instead.

    Rendered after both fixes, across all twenty themes at 1440, 768 and 390: no card
    extends past its container's right edge, no card or head reports scrollWidth above
    clientWidth, and document overflow is 0 in every theme at every width.
    """

    def rule(self, sel):
        # Comment-stripped: the rules here explain the bug they prevent, so a naive search
        # finds `width: 100%` inside the sentence that says it must not be there.
        m = re.search(r"(?m)^" + re.escape(sel) + r"\s*\{([^}]*)\}", masked())
        self.assertIsNotNone(m, f"{sel} has no top-level rule")
        return m.group(1)

    def test_the_fold_does_not_add_a_margin_to_a_full_width(self):
        body = self.rule(".work-body")
        self.assertNotIn("width: 100%", body,
                         "the fold went back to width:100% beside its indent margin")
        self.assertRegex(body, r"margin:[^;]*var\(--sp-9\)",
                         "the fold lost the indent this whole bug is about")

    def test_the_argument_can_shrink_below_its_content(self):
        body = self.rule(".tool-args")
        for prop in ("min-width: 0", "overflow: hidden", "text-overflow: ellipsis",
                     "white-space: nowrap"):
            self.assertIn(prop, body, f".tool-args lost {prop}; a long token would push the row")

    def test_the_head_does_not_grow_a_fixed_child_past_the_card(self):
        head = self.rule(".tool-head")
        badge = self.rule(".tool-badge")
        self.assertIn("flex: 0 0 104px", badge,
                      "the badge column changed; the alignment it creates is the point")
        self.assertIn("min-width: 0", badge,
                      "a fixed badge that cannot shrink becomes the new overflow source")
        self.assertNotIn("width: 100%", head, "the head pairs a full width with the row gap")


class TestWeightRatchet(unittest.TestCase):
    def test_the_sheet_stays_inside_its_measured_ceiling(self):
        size = CSS_PATH.stat().st_size
        self.assertLessEqual(
            size, STYLE_CEILING,
            f"style.css is {size:,} B against a {STYLE_CEILING:,} B ceiling. A new theme "
            f"costs about 1.5 KB of tokens: spend it deliberately, re-measure, and move the "
            f"number here with the note that explains what the bytes bought.")

    def test_the_ceiling_is_not_already_spent(self):
        """A budget with no room reads as passing rather than as warning."""
        size = CSS_PATH.stat().st_size
        headroom = STYLE_CEILING - size
        self.assertGreater(
            headroom, 500,
            f"only {headroom} B of headroom; the next theme would trip this on sight")


if __name__ == "__main__":
    unittest.main()
