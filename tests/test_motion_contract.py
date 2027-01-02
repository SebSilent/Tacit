"""Motion is a scale, not a bag of numbers someone typed near a `transition:`.

Phase 1 found twenty-two raw durations and curves scattered through `static/style.css`
while a four-step scale sat unused in `:root`. The scale is not the problem; an author
typing `.12s` because it looked right is. This file keeps the scale as the only vocabulary
and keeps the one choreographed sequence honest.

What it does NOT claim: that every value here is the *right* value. A test can prove a
duration came from the scale; only a person watching a panel arrive can prove the scale is
right. The numbers below are pinned so that changing one is a decision with a diff, not a
typo in a stylesheet.
"""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CSS = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
APP = (ROOT / "static" / "app.js").read_text(encoding="utf-8")

# The blanket at the end of the file is allowed to name times, because its whole job is
# to overwrite them. Everything else in the file has to go through the scale.
REDUCED_BLOCK = re.compile(r"@media \(prefers-reduced-motion: reduce\).*?\n\}", re.S)
# Declarations that carry timing. `animation-duration` and friends are in the blanket only.
TIMING = re.compile(r"^\s*(?:transition|animation)[^:{}]*:\s*([^;{}]+)[;}]?", re.M)
SCALE_REF = re.compile(r"var\(--(?:dur|cad|ease)[\w-]*\)")
RAW_TIME = re.compile(r"(?<![\w-])(?:\d+(?:\.\d+)?m?s|\d+s)(?![\w-])")
RAW_CURVE = re.compile(
    r"cubic-bezier\(|(?<![-\w])(?:ease-in-out|ease-out|ease-in|ease|linear)(?![-\w])")
# A scale step is a name and a value in :root; the value is what the jobs below pin.
DECL = re.compile(r"^\s*(--(?:dur|cad|ease)-[\w-]+)\s*:\s*([^;]+);", re.M)


def sheet():
    """The stylesheet with the reduced-motion blanket and every comment removed.

    Comments are where the prose about motion lives, and a `TIMING` regex that reads
    "transition, so they stay out of" as a declaration is the failure mode this file is
    supposed to catch, not one it should have itself.
    """
    body = REDUCED_BLOCK.sub("", CSS)
    return re.sub(r"/\*.*?\*/", "", body, flags=re.S)


def timed_declarations():
    """[(line, declaration)] for every transition/animation in the sheet, blanket excluded."""
    body = sheet()
    out = []
    for m in TIMING.finditer(body):
        line = body.count("\n", 0, m.start()) + 1
        out.append((line, m.group(1).strip()))
    return out


def declaration_block(selector):
    """The body of the first rule whose selector text contains `selector`."""
    i = CSS.find(selector)
    if i < 0:
        return None
    j = CSS.find("{", i)
    k = CSS.find("}", j)
    return CSS[j + 1:k]


class TestScale(unittest.TestCase):
    def scale(self):
        return {m.group(1): m.group(2).strip() for m in DECL.finditer(CSS)}

    def test_the_scale_has_the_documented_jobs(self):
        """Four durations, four jobs, pinned to the numbers the design page states.

        90ms is a press, 150ms is a colour or border, 220ms is a card changing shape,
        320ms is an overlay arriving. If someone decides the panel beat should be 260ms,
        this test is where that decision gets argued, not in a stylesheet comment.
        """
        s = self.scale()
        for tok, want in (("--dur-1", "90ms"), ("--dur-2", "150ms"),
                          ("--dur-3", "220ms"), ("--dur-4", "320ms")):
            self.assertIn(tok, s, f"{tok} vanished from the scale")
            self.assertEqual(s[tok], want, f"{tok} is {s[tok]}, not the {want} its job says")
        for tok in ("--ease-out", "--ease-soft", "--ease-in-out"):
            self.assertIn(tok, s, f"{tok} vanished from the scale")
        for tok in ("--cad-status", "--cad-brief", "--cad-stagger"):
            self.assertIn(tok, s, f"{tok} vanished: the cadences are part of the scale too")

    def test_no_declaration_names_a_time_the_scale_does_not(self):
        """The rule Phase 1 exists to close: zero raw durations and curves.

        A number in a `transition` is an opinion nobody has to agree to. The blanket is
        excluded because it is the accessibility switch, and its job is to set times.
        """
        offenders = []
        for line, decl in timed_declarations():
            # `0s` is how you write "no delay" in a shorthand; it is not a duration.
            stripped = RAW_TIME.sub(lambda m: "" if m.group(0) in ("0s", "0ms") else m.group(0), decl)
            if RAW_TIME.search(stripped) or RAW_CURVE.search(decl):
                offenders.append((line, decl))
        self.assertEqual(
            offenders, [],
            "transition/animation declarations naming a raw duration or curve:\n"
            + "\n".join(f"  style.css:{l}: {d[:70]}" for l, d in offenders))

    def test_every_timing_reference_is_a_real_token(self):
        """A `var(--dur-5)` that was never declared fails silently, in the browser."""
        declared = set(self.scale())
        used = set()
        for _, decl in timed_declarations():
            used.update(SCALE_REF.findall(decl) if False else
                        re.findall(r"var\((--(?:dur|cad|ease)[\w-]*)\)", decl))
        self.assertTrue(used, "nothing uses the motion scale, which means this test is idle")
        self.assertEqual(
            sorted(used - declared), [],
            "declarations reference motion tokens that :root never defined")


class TestLayoutCost(unittest.TestCase):
    def test_only_a_contained_element_transits_a_box_property(self):
        """Width and height transitions move layout; they survive only where the cost is
        declared as bounded.

        The two shell columns transit `width` because the width IS the interaction, and
        both declare `contain`. That is the exception written down rather than a licence:
        a new width transition without `contain` on the same rule fails here.
        """
        offenders = []
        for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", sheet()):
            decls = re.findall(r"transition\s*:\s*([^;]+);", body)
            if not any(re.search(r"\b(width|height|inline-size|block-size|margin|padding|top|left|right|bottom)\b", d)
                       for d in decls):
                continue
            if "contain" not in body:
                offenders.append(sel.strip().splitlines()[-1].strip()[:60])
        self.assertEqual(
            offenders, [],
            "box-property transitions with no `contain` to bound their frame cost: "
            + ", ".join(offenders))

    def test_the_tool_rail_and_the_meter_are_transforms(self):
        """The two bars a turn moves constantly must not be layout.

        `.tool-rail::after` and `.tok-fill` are the only places a running turn writes a
        size many times a second. Both are scaleX on a unitless custom property.
        """
        rail = declaration_block(".tool-rail::after")
        fill = declaration_block(".tok-fill {")
        self.assertIsNotNone(rail)
        self.assertIsNotNone(fill)
        self.assertIn("transform: scaleX(var(--dur", rail)
        self.assertIn("transform: scaleX(var(--tok", fill)
        for name, body in ((".tool-rail::after", rail), (".tok-fill", fill)):
            self.assertNotIn("width", re.findall(r"transition\s*:\s*[^;]+;", body)[0],
                             f"{name} transits a width again")


class TestAuthoredMoment(unittest.TestCase):
    """The one sequence that belongs to Tacit: work opens, runs, closes under the answer."""

    def test_the_fold_opens_on_a_bounded_grid_track(self):
        body = declaration_block(".work-body {")
        self.assertIsNotNone(body, "the fold's body rule vanished")
        self.assertIn("display: grid", body)
        self.assertIn("grid-template-rows: 0fr", body)
        self.assertIn("var(--dur-3)", body)
        self.assertIn("contain", body)
        open_body = re.search(r"\.work-fold\.open \.work-body\s*\{([^}]*)\}", CSS)
        self.assertIsNotNone(open_body, "the open state of the fold vanished")
        self.assertIn("grid-template-rows: 1fr", open_body.group(1))
        self.assertNotIn("display: none", body,
                         "the fold went back to a display toggle, which cannot be choreographed")

    def test_the_calls_arrive_as_a_staggered_group(self):
        rise = declaration_block(".work-body .tool-card {")
        self.assertIsNotNone(rise)
        self.assertIn("translateY", rise)
        delays = re.findall(r"\.tool-card:nth-child\((\d)\)\s*\{\s*transition-delay:\s*([^;]+);", CSS)
        self.assertTrue(delays, "the stagger vanished")
        self.assertTrue(all("var(--cad-stagger)" in v for _, v in delays),
                        f"stagger delays are raw times: {delays}")
        # Capped on purpose: past the third card the box scrolls, and a stagger that runs
        # to twenty calls is a queue, not a rhythm.
        self.assertLessEqual(max(int(n) for n, _ in delays), 3,
                             "the stagger runs past the fold's visible pile")

    def test_the_answer_lands_after_the_collapse(self):
        """Beat three is a delay, and the delay is a scale step, not a typed number."""
        rule = declaration_block(".report-card.landing {")
        self.assertIsNotNone(rule, "the closing beat vanished")
        self.assertIn("var(--dur-3)", rule)
        self.assertIn("var(--ease-out)", rule)
        self.assertRegex(rule, r"animation:\s*answer-land var\(--dur-3\) var\(--ease-out\) var\(--dur-2\)")

    def test_the_closing_beat_is_applied_by_the_live_path_only(self):
        """Replayed history must not animate: a rebuilt transcript would flicker on load.

        `closeWork` is reached from the two live endings and never from the rebuild, and
        it is the only place the class is added.
        """
        self.assertIn("card.classList.add('landing')", APP)
        self.assertIn("if (fold.dataset.manual !== '1') {", APP,
                      "the closing beat is no longer gated on the automatic collapse")
        close = APP[APP.index("function closeWork("):APP.index("function closeWork(") + 2200]
        self.assertIn("landing", close)
        self.assertIn("prefersReducedMotion()", close,
                      "the one-shot beat ignores the reduced-motion preference")

    def test_the_rise_does_not_fade_text(self):
        """An answer caught mid-opacity is an answer nobody can read.

        The landing keyframe moves position only. The cards inside the fold may fade,
        because they are a pile being skimmed and not the thing being read.
        """
        kf = re.search(r"@keyframes answer-land \{(.*?)\}\n\}", CSS, re.S)
        self.assertIsNotNone(kf, "the landing keyframe vanished")
        self.assertNotIn("opacity", kf.group(1),
                         "the answer's landing animates opacity")
        self.assertIn("transform", kf.group(1))


class TestReducedMotion(unittest.TestCase):
    def test_the_blanket_still_switches_everything_off(self):
        """`.01ms` and `iteration-count: 1`, not `animation: none`.

        Anything waiting on animationend keeps working this way. `none` would strand a
        promise that never resolves. This is the shape the file has defended since the
        2026-08-02 audit and it is worth a test because it is easy to "simplify" wrong.
        """
        m = REDUCED_BLOCK.search(CSS)
        self.assertIsNotNone(m, "the prefers-reduced-motion blanket is gone")
        block = m.group(0)
        self.assertIn("animation-duration: .01ms !important", block)
        self.assertIn("transition-duration: .01ms !important", block)
        self.assertIn("animation-iteration-count: 1 !important", block)
        self.assertNotIn("animation: none", block)

    def test_the_fold_degrades_to_a_state_change(self):
        """The moment disappears; the disclosure does not.

        Under the blanket the grid track still goes 0fr to 1fr, instantly, and the inner
        content is still un-hidden, because `visibility` is not a time property. If the
        open state had been expressed only as a keyframe the fold would be permanently
        empty for someone who set the preference.
        """
        open_body = re.search(r"\.work-fold\.open \.work-body\s*\{([^}]*)\}", CSS).group(1)
        open_inner = re.search(r"\.work-fold\.open \.work-inner\s*\{([^}]*)\}", CSS).group(1)
        self.assertIn("grid-template-rows: 1fr", open_body)
        self.assertIn("visibility: visible", open_inner)
        landing = declaration_block(".report-card.landing {")
        self.assertIn("both", landing,
                      "without `both` the answer sits at its final frame during the delay "
                      "and jumps when the animation starts")


if __name__ == "__main__":
    unittest.main()
