"""The mock on the landing page must not be able to fall behind the app.

`site/demo.html` is the interface with no server behind it, and the claim only holds while
it IS the interface. The first version was a hand-written drawing of it, and it drifted the
moment the app grew a panel: the app gained the Git overlay, 46 ids, and the mock kept
showing a sidebar that no longer matched the thing it advertised.

So the page is generated from `static/index.html` by `scripts/demo_shell.py`, and this file
fences off the three ways that arrangement can rot:

* an anchor in `demo_shell.PATCHES` that no longer matches the app exactly once, which
  would silently drop a patch (it now raises, and the build stops);
* an id in the app that does not reach the mock, which is what a hand-copied shell always
  loses;
* a query in `site/assets/demo.js` for a node that neither the shell nor the driver ever
  creates, which is a null pointer at page load and a blank panel instead of an error;
* `site/assets/app.css`, which is a byte copy of `static/style.css` and is a lie the moment
  the original changes and the build is not run again.
"""

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import demo_shell  # noqa: E402  (the build's own module, imported by path like the site does)

APP_SHELL = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
DEMO_JS = (ROOT / "site" / "assets" / "demo.js").read_text(encoding="utf-8")

ID_ATTR = re.compile(r'id="([\w-]+)"')
JS_QUERY = re.compile(r"\$\('#([\w-]+)'\)")


def ids_of(text):
    return set(ID_ATTR.findall(text))


class PatchAnchors(unittest.TestCase):
    def test_every_anchor_still_matches_the_app_once(self):
        normalised = demo_shell.STRAY_INDENT.sub(
            r"\1", demo_shell.VERSION_QUERY.sub("", APP_SHELL)
        )
        for old, _new in demo_shell.PATCHES:
            self.assertEqual(
                normalised.count(old), 1,
                "patch anchor is stale or ambiguous: %.60r" % old,
            )

    def test_build_shell_runs_on_the_current_app(self):
        page = demo_shell.build_shell(APP_SHELL)
        self.assertGreater(len(page), len(APP_SHELL) // 2)


class ShellCarriesTheApp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = demo_shell.build_shell(APP_SHELL)

    def test_no_app_id_is_lost(self):
        missing = ids_of(APP_SHELL) - ids_of(self.page)
        self.assertEqual(missing, set(), "the mock lost these ids from the app shell")

    def test_nothing_reaches_a_server(self):
        for name in ("transport.js", "app.js", "git.js", "harness.js", "platform.js",
                     "assistant.js", "delegation.js", "/ws", "localhost"):
            self.assertNotIn(name, self.page)

    def test_it_loads_the_mock_instead(self):
        self.assertIn('src="assets/demo.js"', self.page)
        self.assertIn('href="assets/app.css"', self.page)
        self.assertIn("window.TACIT_PROMPTS = @@PROMPTS@@;", self.page)

    def test_the_extra_ids_are_only_the_mock_controls(self):
        extra = ids_of(self.page) - ids_of(APP_SHELL)
        self.assertEqual(extra, {"meta-theme", "panel-prompts", "demoPause",
                                 "demoSpeed", "demoReplay"})

    def test_the_vendored_stylesheet_is_the_real_one(self):
        """`assets/app.css` is a copy, so it is only honest while it is identical."""
        css = (ROOT / "site" / "assets" / "app.css").read_bytes()
        self.assertEqual(css, (ROOT / "static" / "style.css").read_bytes())


class DriverQueriesRealNodes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = demo_shell.build_shell(APP_SHELL)

    def test_every_selector_exists_or_is_made_by_the_driver(self):
        made_by_driver = set(ID_ATTR.findall(DEMO_JS)) | set(
            re.findall(r"\.id = '([\w-]+)'", DEMO_JS)
        )
        # The turn-budget inputs are written as 'lim-' plus the field key, so the id never
        # appears whole in the source. Name the keys rather than teach the test to read
        # string concatenation.
        made_by_driver |= {"lim-" + k for k in re.findall(r"key: '([\w-]+)'", DEMO_JS)}
        unmet = JS_QUERY.findall(DEMO_JS)
        unmet = [i for i in unmet if i not in ids_of(self.page) and i not in made_by_driver]
        self.assertEqual(sorted(set(unmet)), [])

    def test_the_driver_writes_no_class_the_stylesheet_does_not_know(self):
        css = (ROOT / "site" / "assets" / "app.css").read_text(encoding="utf-8")
        demo_css = (ROOT / "site" / "assets" / "demo.css").read_text(encoding="utf-8")
        styled = set(re.findall(r"\.([A-Za-z][\w-]*)", css + demo_css))
        # Classes the driver writes anywhere text reaches the DOM: through classList, and
        # through class="..." inside an innerHTML string. The second family is the one that
        # mattered - `theme-dot sw-<id>` lived only in a template string, so a check scoped
        # to classList watched the Appearance panel ship twenty invisible chips.
        toggled = set(re.findall(r"classList\.(?:add|remove|toggle)\('([\w-]+)'", DEMO_JS))
        # Literal class runs, with comments stripped first: this file documents a removed
        # class by name, and prose is not markup. A run that ends inside a JS expression
        # (`class="card theme-card' + (t.id === cur ? ...`) contributes the words before the
        # quote closes, which is exactly the half that reaches the DOM as a literal.
        src = re.sub(r"/\*.*?\*/", "", DEMO_JS, flags=re.S)
        src = "\n".join(re.sub(r"^\s*//.*$", "", ln) for ln in src.splitlines())
        written = set()
        for m in re.finditer(r'class="([A-Za-z0-9 _-]*)', src):
            written.update(w for w in m.group(1).split() if CLASSWORD.fullmatch(w))
        self.assertGreater(len(toggled), 5, "this check went vacuous")
        self.assertGreater(len(written), 20,
                           f"only {len(written)} classes read from markup strings; the scan broke")
        # Classes the app itself emits are the app's business, not the demo's invention:
        # `.model-add-ctx` and `.model-add-reason` are read by harness.js through
        # querySelector, and are covered by the generic input rules rather than by a class
        # rule of their own. They are listed so the check stays about the demo.
        app_src = "".join(
            f.read_text(encoding="utf-8") for f in (ROOT / "static").glob("*.js")
        )
        mirrors_app = {c for c in written if f'class="{c}' in app_src or f" {c}" in
                       "".join(re.findall(r'class="([^"]*)"', app_src))}
        names = (toggled | written) - mirrors_app
        unknown = sorted(c for c in names if c not in styled)
        self.assertEqual(unknown, [],
                         f"the demo writes classes nothing styles: {unknown}")


# A class attribute written into a JS string can be split by whitespace, by the quote
# characters that close and reopen the literal, or by the + that joins them. All three
# appear in demo.js, and the scan has to see through them.
SPLIT_ON = re.compile("[\\s'\"+]+")
CLASSWORD = re.compile(r"[A-Za-z][\w-]*")


class DocsAreText(unittest.TestCase):
    """The documentation pages are prose. The interface is shown in exactly one place."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "scripts"))
        import build_site

        cls.build = build_site

    def test_no_docs_page_embeds_a_frame(self):
        for path in sorted((ROOT / "site").glob("*.html")):
            if path.name in ("demo.html", "index.html"):
                continue
            html = path.read_text(encoding="utf-8")
            self.assertNotIn("demo-frag", html, "%s embeds a frame" % path.name)
            self.assertNotIn('src="demo.html', html, "%s embeds a frame" % path.name)

    def test_the_builder_keeps_no_fragment_table(self):
        """A view nobody links to is dead code in the driver, so the table goes too."""
        self.assertFalse(hasattr(self.build, "FRAGMENTS"))
        self.assertFalse(hasattr(self.build, "fragment_html"))

    def test_the_landing_page_embeds_the_one_view(self):
        index = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
        self.assertIn('src="demo.html?view=basic"', index)
        views = sorted(set(re.findall(r'demo\.html\?view=([\w-]+)', index)))
        self.assertEqual(views, ["basic"])
        self.assertIn('href="demo.html"', self.build.DEMO)

    def test_the_mock_has_only_that_scene(self):
        # Read the table itself rather than its formatting, so reflowing one entry onto
        # one line is not a test failure.
        table = re.search(r"const SCENES = \{(?P<body>.*?)\n?\};", DEMO_JS, re.S)
        self.assertIsNotNone(table, "the scene table is gone from the driver")
        scenes = set(re.findall(r"(\w+):\s*scene\w+", table.group("body")))
        self.assertEqual(scenes, {"basic"})

    def test_the_frame_page_asks_for_no_chrome(self):
        # The scene name arrives through the query string and becomes an attribute; the
        # stylesheet keys the dropped sidebar and control strip off it.
        self.assertIn("document.documentElement.dataset.view = VIEW", DEMO_JS)
        css = (ROOT / "site" / "assets" / "demo.css").read_text(encoding="utf-8")
        self.assertIn("html[data-view] .sidebar", css)
        self.assertIn("html[data-view] .demo-chrome", css)


class TheLoopStartsMoving(unittest.TestCase):
    """The mock is a thing that happens on a page, so it has to happen soon, and it has
    to happen without dragging panels across the reader's own transcript."""

    def test_the_first_pass_has_no_warm_up_pause(self):
        # The gap belongs between turns. A page that sits still for six seconds after
        # loading reads as a page that never started.
        body = DEMO_JS.split("async function idleLoop", 1)[1].split("while (true) {", 1)[1]
        code = [line.strip() for line in body.split("\n")
                if line.strip() and not line.strip().startswith("//")]
        # The first thing the loop does is decide whether to pause, and it pauses only
        # between turns. A bare leading wait is the six-second blank screen.
        self.assertIn("firstPass", code[0],
                      "the loop warms up before it moves: " + code[0])

    def test_the_boot_starts_it_inside_a_second(self):
        delay = re.search(r"setTimeout\(idleLoop,\s*(\d+)\)", DEMO_JS)
        self.assertIsNotNone(delay, "the loop is not started by the boot")
        self.assertLessEqual(int(delay.group(1)), 1000)

    def test_nothing_but_the_button_opens_settings(self):
        """A turn that answers a question about a panel by opening the panel interrupts
        the reader to make a point the sentence already made."""
        self.assertEqual(re.findall(r"\bopenSettings\(", DEMO_JS),
                         ["openSettings(", "openSettings("],
                         "the definition and the Settings button, and nothing scripted")


if __name__ == "__main__":
    unittest.main()
