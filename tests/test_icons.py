"""Icons are drawn, not typed, and they are all the same drawing.

Phase 1 counted nine controls whose entire content was a character - `×` `✕` `▸` `✓` `○`
`✗` `↗` `⎇` `★` - sitting beside 35 inline SVG paths. The mixed language was visible: a
typed glyph renders at the font's weight, shifts a pixel between platforms, and is read out
by a screen reader as "multiplication sign" where the person needs "Remove".

The tests here are of two kinds. The static ones count characters in the shipped files,
which is what stops a regression. The executed one runs the real `icon()` under node,
because a contract that is only described in a comment is a wish: `fill="none"`,
`stroke="currentColor"`, one weight, one grid, `aria-hidden`, and a throw on an unknown
name are all checked against output rather than against the source that produces it.
"""

import json
import pathlib
import re
import textwrap
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
JS = {p.name: p.read_text(encoding="utf-8")
      for p in sorted((ROOT / "static").glob("*.js"))}
HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
APP = JS["app.js"]
# The icon set moved to its own leaf script: app.js is an IIFE, so a helper declared there is
# invisible to the other panels. See tests/test_module_surface.TestBareHelpersResolve.
ICONS = JS["icons.js"]

# The set the plan named. Anything else in ICON_PATHS is here because a call site needed
# it; the list is a floor, not a ceiling, and it fails if a named mark goes missing.
REQUIRED = ("close", "check", "arrow", "chevron", "plus", "trash", "play", "stop",
            "warning", "info")

# Symbols that have no business being markup text. Typographic punctuation (…, —, “ ”) and
# the box-drawing rules in comment banners are not in this set: they are prose, not controls.
GLYPHS = "\u00d7\u2715\u2716\u2717\u2718\u2713\u2714\u25cb\u25cf\u25b8\u25b9\u25be\u25b4" \
         "\u25b2\u25bc\u2192\u2190\u2191\u2193\u2197\u21b0\u2387\u2605\u2606\u25a0\u25aa" \
         "\u26a0\u2726\u2795\u2934\u2935\U0001f5d1"
BUTTON = re.compile(r"<button\b[^>]*>(.*?)</button>", re.S)
CONTENT = re.compile(r"""content:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')""")
STROKE = re.compile(r'stroke-width="([^"]+)"')
GRID = re.compile(r'viewBox="([^"]+)"')


def strip_js_comments(src):
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return "\n".join(re.sub(r"^\s*//.*$", "", ln) for ln in src.splitlines())


def icon_source():
    """The real ICON_* declarations and icon(), sliced out of icons.js.

    The file is an IIFE that touches `window`, so the whole thing cannot be required under
    node; slicing from the anchor to the closing brace of `function icon` keeps the harness
    running the shipped code rather than a copy that can drift.
    """
    start = ICONS.index("const ICON_GRID")
    # The function closes with an indented brace inside icons.js's IIFE. Anchoring on a
    # bare "\n}" would run the slice to the file's last line and hand node a stray `}`.
    fn = ICONS.index("function icon(name, cls)")
    end = ICONS.index("\n  }", fn) + 4
    # icons.js keeps the block indented inside its IIFE; node needs it flush.
    src = textwrap.dedent(ICONS[start:end])
    for needed in ("ICON_PATHS", "stroke=\"currentColor\"", "aria-hidden"):
        assert needed in src, f"sliced block is not the icon set: missing {needed}"
    return src


def run_icons(extra):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not installed; the icon contract cannot be executed")
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "i.js").write_text(icon_source() + "\n" + extra, encoding="utf-8")
    r = subprocess.run([node, str(d / "i.js")], capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise AssertionError(f"icon harness failed: {r.stderr[:400]}")
    return json.loads(r.stdout)


class TestNoTypedGlyphs(unittest.TestCase):
    def test_no_glyph_sits_in_a_button(self):
        offenders = []
        for name, src in list(JS.items()) + [("index.html", HTML)]:
            body = strip_js_comments(src)
            for inner in BUTTON.findall(body):
                # `${...}` interpolations are the icon calls and the labels; the literal
                # text between them is what a glyph would be hiding in.
                literal = re.sub(r"\$\{[^{}]*\}", "", inner).strip()
                # A glyph alone, or a glyph as the whole status of the control, is the
                # failure. `Later (menu → Implement)` is a sentence that happens to contain an
                # arrow, and rewriting prose is not what this rule is for.
                if len(literal) <= 2 and any(g in literal for g in GLYPHS):
                    offenders.append((name, literal[:40]))
        self.assertEqual(offenders, [],
                         "buttons whose content is a typed character: " + str(offenders))

    def test_no_css_draws_a_glyph_as_a_control(self):
        # The sheet's own comment quotes the character it replaced, which is prose about a
        # glyph and not one in a control position.
        body = re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)
        found = [(m.group(1)) for m in CONTENT.finditer(body)
                 if any(g in m.group(1) for g in GLYPHS)]
        self.assertEqual(found, [],
                         f"content: declares a glyph control: {found}")

    def test_no_state_glyph_is_written_into_text(self):
        """`textContent = '✓'` is a button in disguise: it is a status read as a character."""
        hits = []
        for name, src in JS.items():
            for m in re.finditer(r"\.(textContent|innerText)\s*=\s*([^;]+);", src):
                if any(g in m.group(2) for g in GLYPHS):
                    hits.append((name, m.group(2)[:40]))
        self.assertEqual(hits, [], f"statuses assigned as glyphs: {hits}")

    def test_the_set_is_used(self):
        """An icon nobody calls is a second icon font, which is what this phase removed."""
        block = ICONS[ICONS.index("const ICON_PATHS"):ICONS.index("function icon(name, cls)")]
        keys = set(re.findall(r"^  (\w+):", block, re.M))
        used = set(re.findall(r"icon\('(\w+)'", "\n".join(JS.values())))
        dead = sorted(k for k in keys - used if k not in ("stop", "warning", "info", "plus"))
        self.assertEqual(dead, [], f"authored and never drawn: {dead}")


class TestOneDialect(unittest.TestCase):
    def test_one_stroke_weight_across_the_frontend(self):
        weights = set()
        for src in list(JS.values()) + [HTML]:
            weights.update(STROKE.findall(src))
        self.assertEqual(weights, {"2", "${ICON_STROKE}"},
                         f"more than one stroke weight ships: {sorted(weights)}")

    def test_one_grid(self):
        grids = set()
        for src in list(JS.values()) + [HTML]:
            grids.update(GRID.findall(src))
        self.assertEqual(grids, {"0 0 24 24", "0 0 ${ICON_GRID} ${ICON_GRID}"},
                         f"icons on more than one grid: {sorted(grids)}")

    def test_no_icon_carries_a_colour_of_its_own(self):
        """currentColor is the whole trick: the control's text colour is the icon's.

        Checked on the whole element rather than the opening tag, because the marks that
        are legitimately solid (the session menu's three dots, the stop square) carry
        `fill="currentColor"` on a child, and a tag-only scan would have passed a literal
        colour sitting there.
        """
        offenders = []
        for name, src in list(JS.items()) + [("index.html", HTML)]:
            for m in re.finditer(r"<svg\b.*?</svg>", src, re.S):
                el = m.group(0)
                if len(el) > 1200:
                    continue
                for attr in re.findall(r'\b(fill|stroke)="([^"]*)"', el):
                    kind, val = attr
                    if val in ("none", "currentColor"):
                        continue
                    if val.startswith("${"):
                        continue
                    offenders.append((name, f"{kind}={val}", el[:50]))
        self.assertEqual(offenders, [], f"svg markup with its own colour: {offenders}")


class TestExecutedContract(unittest.TestCase):
    HARNESS = """
const out = {names: Object.keys(ICON_PATHS), markup: {}, threw: null};
for (const n of out.names) out.markup[n] = icon(n, 'x');
try { icon('no-such-icon'); } catch (e) { out.threw = String(e.message); }
console.log(JSON.stringify(out));
"""

    def test_every_icon_holds_the_contract(self):
        r = run_icons(self.HARNESS)
        self.assertTrue(r["names"], "the harness sliced no icons")
        for name in REQUIRED:
            self.assertIn(name, r["names"], f"{name} is not in the set")
        for name, markup in r["markup"].items():
            self.assertIn('viewBox="0 0 24 24"', markup, name)
            self.assertIn('stroke-width="2"', markup, name)
            self.assertIn('stroke="currentColor"', markup, name)
            self.assertIn('fill="none"', markup, name)
            self.assertIn('stroke-linecap="round"', markup, name)
            self.assertIn('stroke-linejoin="round"', markup, name)
            self.assertIn('aria-hidden="true"', markup, name)
            self.assertIn('focusable="false"', markup, name)
            self.assertIn('class="x"', markup, name)

    def test_an_unknown_name_is_an_error_not_an_empty_button(self):
        r = run_icons(self.HARNESS)
        self.assertIn("unknown icon", r["threw"] or "",
                      "icon() returned something for a name that does not exist")


class TestLabels(unittest.TestCase):
    def test_every_icon_control_carries_a_name(self):
        """A button whose only content is a path has no accessible name unless it says one.

        Checked on the tag, not the rendered DOM, because the markup is built in strings:
        `title` or `aria-label` has to be in the same `<button>` that draws the icon.
        """
        offenders = []
        for name, src in list(JS.items()) + [("index.html", HTML)]:
            body = strip_js_comments(src)
            for m in re.finditer(r"<button\b([^>]*)>(.*?)</button>", body, re.S):
                attrs, inner = m.group(1), m.group(2)
                if "icon(" not in inner and "<svg" not in inner:
                    continue
                # `${icon(...)}` is the mark; every other `${...}` can produce the name.
                text = re.sub(r"\$\{[^{}]*icon\([^{}]*\)[^{}]*\}", "", inner)
                text = re.sub(r"<[^>]+>", " ", text)
                visible = re.sub(r"\$\{[^{}]*\}", "x", text).strip()
                visible = visible.replace("x", "") if "esc(" not in inner else visible
                if not visible and "aria-label" not in attrs and "title" not in attrs:
                    offenders.append((name, m.group(0)[:70]))
        self.assertEqual(offenders, [],
                         "icon-only controls with no accessible name: " + str(offenders))


class TestNoSymbolAnywhereVisible(unittest.TestCase):
    """The stronger rule: no symbol character in anything static/ shows a person.

    `test_no_glyph_sits_in_a_button` only reads button contents. This reads every string
    literal in the shipped JS and HTML after comments are stripped, because a glyph also
    hides in a placeholder, a toast, a tooltip and a status line, and those are exactly the
    places a character is read aloud as a character.

    Two exceptions are pinned with their reason rather than waved through:
      - `git.js`'s ahead/behind readout, which is git's own vocabulary (the numbers beside
        it carry the meaning, and a path drawn there would be slower to read than the
        two characters), and
      - the fullwidth colon inside app.js's heading regex, which is data being matched,
        not text being shown.
    """

    RANGES = ((0x2190, 0x21FF), (0x2300, 0x23FF), (0x25A0, 0x26FF),
              (0x2700, 0x27BF), (0x1F000, 0x1FAFF))
    ALLOWED = {("git.js", "\u2191"), ("git.js", "\u2193")}

    def test_symbols_are_confined_to_the_two_documented_sites(self):
        found = set()
        for name, src in list(JS.items()) + [("index.html", HTML)]:
            body = strip_js_comments(src)
            for ch in body:
                if any(lo <= ord(ch) <= hi for lo, hi in self.RANGES):
                    found.add((name, ch))
        extra = sorted(found - self.ALLOWED)
        self.assertEqual(
            extra, [],
            "symbol characters in shipped strings: "
            + ", ".join(f"{n}:{c}" for n, c in extra))

    def test_the_allow_list_is_still_needed(self):
        """An exception nobody needs is a hole, not a decision."""
        body = JS.get("git.js", "")
        for _, ch in sorted(self.ALLOWED):
            self.assertIn(ch, body,
                          f"{ch!r} is still allow-listed but no longer shipped")


if __name__ == "__main__":
    unittest.main()
