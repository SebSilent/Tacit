"""The four surfaces that show whether anyone cared: selection, caret, scrollbars, focus.

These are the parts of an interface a person never sees in a screenshot and touches
constantly. Each one has to come from the theme's tokens, because each one is drawn *on
the theme's ground*: a selection rectangle that is a hover colour, a scrollbar the colour
of nobody's palette, a focus ring the browser picks, and a caret that vanishes on a tinted
background are all the same mistake in four places.

The discipline this file holds is that the styling is declared once, globally, reading
tokens. A per-selector override is how the browser pane ended up selecting with
`--bg-hover` while everything else used the accent.
"""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")

THEME = re.compile(r'\[data-theme="([\w-]+)"\]\s*\{([^}]*)\}')
DECL = re.compile(r"^\s*(--[\w-]+|color-scheme)\s*:\s*(.+?)[ \t]*;[ \t]*$", re.M)
HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")

# The tokens the four surfaces read. A theme that ships without one of these is a theme
# that will render one of the four in the default palette's colours, one property at a
# time, which is the worst possible outcome: it looks intentional.
SURFACE_TOKENS = {
    "::selection": ("--accent", "--on-accent"),
    "caret": ("--accent",),
    "scrollbar": ("--scroll", "--scroll-hover"),
    "select-arrow": ("--select-arrow",),
}

# Rules allowed to state a colour that is not a token, with the reason. Empty on purpose:
# every surface below reads the palette, and a new entry has to arrive with a sentence.
LITERAL_ALLOWLIST = set()

# Selectors that may draw their own selection rectangle. `.br-doc::selection` was in here
# using `--bg-hover`, which is a background token doing a selection's job; Phase 7 deleted
# it, and the list is pinned empty so the next one is a decision rather than a habit.
SELECTION_OVERRIDES = set()


def blocks():
    out = {}
    for m in THEME.finditer(CSS):
        out[m.group(1)] = {d.group(1): d.group(2) for d in DECL.finditer(m.group(2))}
    return out


def rule_bodies(selector):
    """Every rule body whose selector text is (or ends with) `selector`.

    A list rather than one body because `*` legitimately appears twice in this sheet: once
    as the box-sizing reset and once as the Firefox scrollbar declaration. Taking the first
    match would have made that test pass on the wrong rule.
    """
    out = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", CSS):
        head = re.sub(r"/\*.*?\*/", "", m.group(1), flags=re.S).strip()
        if head == selector or head.endswith(selector):
            out.append(m.group(2))
    return out


def rule_body(selector):
    bodies = rule_bodies(selector)
    return bodies[0] if bodies else None


def media_blocks(query):
    """Every `@media` block with this condition, braces counted rather than guessed.

    The sheet carries three blocks at 760px - the drawer, the header and the composer -
    so a test that reads only the first would pass or fail depending on where a rule
    happened to be written, which is not the thing being asserted.
    """
    out = []
    i = CSS.find(query)
    while i >= 0:
        j = CSS.index("{", i)
        depth = 0
        for k in range(j, len(CSS)):
            if CSS[k] == "{":
                depth += 1
            elif CSS[k] == "}":
                depth -= 1
                if depth == 0:
                    out.append(CSS[j + 1:k])
                    break
        i = CSS.find(query, k + 1)
    return "\n".join(out) if out else None
    depth = 0
    for k in range(j, len(CSS)):
        if CSS[k] == "{":
            depth += 1
        elif CSS[k] == "}":
            depth -= 1
            if depth == 0:
                return CSS[j + 1:k]
    return None


def all_rules():
    body = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
    return [(re.sub(r"\s+", " ", s).strip(), b)
            for s, b in re.findall(r"([^{}]+)\{([^{}]*)\}", body)]


class TestSurfacesExist(unittest.TestCase):
    def test_selection_is_the_accent_on_every_theme(self):
        body = rule_body("::selection")
        self.assertIsNotNone(body, "the global ::selection rule is gone")
        self.assertIn("var(--accent)", body)
        self.assertIn("var(--on-accent)", body)
        self.assertFalse(HEX.search(body), "::selection names a literal colour")

    def test_the_caret_is_the_accent_where_text_is_typed(self):
        rules = [b for s, b in all_rules() if "caret-color" in b]
        self.assertTrue(rules, "nothing sets a caret colour; the caret is the browser's")
        for b in rules:
            m = re.search(r"caret-color:\s*([^;]+);", b)
            self.assertIn("var(--accent)", m.group(1),
                          f"caret colour is not theme-driven: {m.group(1)}")

    def test_scrollbars_are_styled_for_both_engines(self):
        """WebKit takes three pseudo-elements; Firefox takes two properties.

        Shipping only the WebKit half is the bug this asserts against: every theme would
        show a system-grey bar in Firefox, and nothing in the stylesheet would look wrong
        to whoever wrote it.
        """
        for sel in ("::-webkit-scrollbar-thumb", "::-webkit-scrollbar-thumb:hover",
                    "::-webkit-scrollbar-track"):
            self.assertIsNotNone(rule_body(sel), f"{sel} vanished")
        thumb = rule_body("::-webkit-scrollbar-thumb")
        hover = rule_body("::-webkit-scrollbar-thumb:hover")
        self.assertIn("var(--scroll)", thumb)
        self.assertIn("var(--scroll-hover)", hover)
        star = "\n".join(rule_bodies("*"))
        self.assertIn("scrollbar-color: var(--scroll)", star,
                      "no unscoped rule; Firefox has nothing to read")
        self.assertIn("scrollbar-width: thin", star)

    def test_the_focus_ring_is_drawn_from_the_palette(self):
        body = None
        for sel, b in all_rules():
            if ":focus-visible" in sel and "outline" in b and "none" not in b:
                body = b
                break
        self.assertIsNotNone(body, "no global focus-visible ring exists")
        self.assertRegex(body, r"outline:\s*\d+px solid var\(--accent\)")

    def test_every_theme_declares_what_the_surfaces_consume(self):
        th = blocks()
        self.assertGreaterEqual(len(th), 20, "the theme set shrank under this test")
        for theme_id, decls in sorted(th.items()):
            for tok in ("--accent", "--on-accent", "--scroll", "--scroll-hover",
                        "--select-arrow"):
                self.assertIn(tok, decls, f"[{theme_id}] has no {tok}: a surface would "
                                          f"fall through to the default palette")


class TestNoPerSelectorDrift(unittest.TestCase):
    def test_selection_has_no_overrides(self):
        found = {s for s, b in all_rules() if s.endswith("::selection") and s != "::selection"}
        self.assertEqual(found - SELECTION_OVERRIDES, set(),
                         f"per-selector ::selection rules appeared: {sorted(found)}")

    def test_no_surface_names_a_colour_that_is_not_a_token(self):
        offenders = []
        for sel, body in all_rules():
            if not re.search(r"::selection|caret-color|scrollbar|::-webkit-scrollbar", body + sel):
                continue
            if sel in LITERAL_ALLOWLIST:
                continue
            for decl in re.findall(r"(?:background|color|caret-color|scrollbar-color|outline)\s*:\s*([^;]+);", body):
                if HEX.search(decl):
                    offenders.append((sel, decl))
        self.assertEqual(offenders, [],
                         "surface styling hard-codes a colour: " + str(offenders))

    def test_an_outline_removal_leaves_an_indicator_behind(self):
        """`outline: none` is only legal where something else says "this is focused".

        Each removal is pinned with the rule that replaces it. The list is short because
        the sheet draws a real ring almost everywhere; a new entry needs a sentence about
        why the container's own indicator is better than an outline.
        """
        PAIRED = {
            ".composer textarea:focus-visible": ".composer:focus-within",
            ".as-input textarea:focus-visible": ".composer:focus-within",
            ".session-search:focus-within input": ".session-search",
            ".session-search input:focus-visible": ".session-search",
        }
        bare = []
        for sel, body in all_rules():
            if "outline: none" in body and ":focus" in sel:
                partner = PAIRED.get(sel)
                if partner is None or not any(
                        s == partner or s.startswith(partner) for s, _ in all_rules()):
                    bare.append(sel)
        self.assertEqual(bare, [],
                         "focus removed with nothing drawn in its place: " + ", ".join(bare))


class TestNumbersAndTargets(unittest.TestCase):
    # Every place a figure changes while the person is looking at it. A mono stack counts
    # as tabular on its own terms: its digits are already fixed-width, which is why
    # `font-variant-numeric` is belt-and-braces there. What this refuses is a proportional
    # font with no tabular claim, which is the jitter itself - removing either one of the
    # two from `.tool-meta` still passes, removing both does not.
    CHANGING = {
        ".tok-meter": "token totals and the context figure, rewritten every chunk",
        ".tok-count": "the running total, which crosses a digit boundary mid-turn",
        ".tool-meta": "a live run counter: seconds, then bytes",
        ".rail-sum": "the turn's aggregate time",
        ".work-count": "notes and calls counted while they arrive",
        ".snap-used": "bytes used, rewritten after a snapshot lands",
        ".snap-time": "a timestamp rendered as figures",
        ".s-count": "a folder's message count, which moves as turns finish",
    }

    # Figures that inherit their treatment from the container rather than restating it.
    # Named, not assumed: `.tok-count` is inside `.tok-meter`, and if the meter ever drops
    # the mono stack the count has to be listed here or the test has to say so.
    INHERITS = {".tok-count": ".tok-meter"}

    def test_figures_that_move_are_tabular(self):
        for sel, why in self.CHANGING.items():
            body = rule_body(sel)
            self.assertIsNotNone(body, f"{sel} has no rule to check")
            if sel in self.INHERITS:
                body = body + (rule_body(self.INHERITS[sel]) or "")
            tabular = "tabular-nums" in body
            mono = "--mono" in body
            self.assertTrue(tabular or mono,
                            f"{sel} shows a number that moves ({why}) with proportional "
                            f"figures and no tabular-nums")

    def test_narrow_layout_targets_are_thumbs_not_pixels(self):
        """44px on the phone layout, and nothing about the desktop rows changes."""
        body = media_blocks("@media (max-width: 760px)")
        self.assertIsNotNone(body, "the narrow layout block moved or closed")
        want = (".work-toggle", ".reason-toggle", ".tool-head", ".qd-act", ".msg-edit",
                "#sendBtn", ".icon-btn", ".session-item")
        # …and the settings row, which at this width puts its description under the name
        # instead of squeezing it into a gutter.
        self.assertIn("flex-wrap: wrap", body, "the narrow settings row never wraps")
        self.assertIn(".tool-row .tool-desc", body, "the description has no narrow-layout rule")
        for sel in want:
            hit = [b for s, b in re.findall(r"([^{}]+)\{([^{}]*)\}", body) if sel in s]
            self.assertTrue(hit, f"{sel} has no touch target on the narrow layout")
            self.assertTrue(
                any(int(px) >= 44 for px in re.findall(r"min-(?:height|width):\s*(\d+)px", " ".join(hit))),
                f"{sel} is still under 44px where a thumb has to hit it")


class TestTheBarFitsItsColumn(unittest.TestCase):
    """The top bar wraps before it spills, and the breakpoint is arithmetic.

    `.main` carries a 540px floor because eight 32px controls, their gaps, the workspace
    glyph and the context bar need it. While the sidebar is still in flow it takes 264px of
    the viewport, so the column can only reach its floor from 804px up. Below that the bar
    has to take a second line: measured at 768px with the wrap keyed to the drawer's old
    760px breakpoint, one icon button sat 40px outside the document.
    """

    def test_the_wrap_breakpoint_covers_the_floor_plus_the_sidebar(self):
        sidebar = int(re.search(r"--sidebar-w:\s*(\d+)px", CSS).group(1))
        floor = int(re.search(r"\.main\s*\{[^}]*min-width:\s*(\d+)px", CSS).group(1))
        m = re.search(r"@media \(max-width: (\d+)px\) \{\s*\.topbar \{\s*flex-wrap: wrap;", CSS)
        self.assertIsNotNone(m, "the top bar no longer wraps at any breakpoint")
        bp = int(m.group(1))
        self.assertGreaterEqual(
            bp, sidebar + floor,
            f"the bar wraps below {bp}px, but the column cannot reach its {floor}px floor "
            f"until {sidebar + floor}px - between those two a control sits outside the page")

    def test_the_floor_drops_with_the_wrap(self):
        """Dropping the floor without the wrap is worse: the controls spill instead of the box."""
        m = re.search(r"@media \(max-width: (\d+)px\) \{\s*\.main \{\s*min-width: 0;", CSS)
        self.assertIsNotNone(m, ".main keeps its 540px floor at every width")
        wrap = re.search(r"@media \(max-width: (\d+)px\) \{\s*\.topbar \{\s*flex-wrap: wrap;", CSS)
        self.assertEqual(m.group(1), wrap.group(1),
                         "the floor drops at one breakpoint and the bar wraps at another")

    def test_the_desktop_floor_is_still_there(self):
        """None of this loosens the measured floor where the panels are beside the column."""
        self.assertRegex(CSS, r"\.main\s*\{[^}]*min-width: 540px")


if __name__ == "__main__":
    unittest.main()
